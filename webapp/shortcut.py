"""Ярлык на рабочем столе: один клик, чтобы запускать программу без поиска webui.bat в папке.

Windows — настоящий .lnk через системный Win32 COM (IShellLinkW + IPersistFile, без PowerShell
и сторонних утилит), папка Рабочего стола берётся через SHGetKnownFolderPath (учитывает OneDrive).
macOS — исполняемый .command-файл; Linux — стандартный .desktop-файл (учитывает XDG_DESKTOP_DIR).
"""

from __future__ import annotations

import ctypes
import logging
import os
import shlex
import stat
import sys
import uuid
from pathlib import Path

from fastapi import APIRouter

from utils import IS_WINDOWS
from webapp import paths

log = logging.getLogger("webui")
router = APIRouter()

SHORTCUT_TITLE = "Бэкап Яндекс.Диска"
SHORTCUT_DESC = "Запуск программы «Бэкап Яндекс.Диска»"

# ── Win32 COM (IShellLinkW + IPersistFile) и FOLDERID_Desktop ──

_CLSID_SHELL_LINK_STR = "00021401-0000-0000-C000-000000000046"
_IID_ISHELL_LINK_W_STR = "000214F9-0000-0000-C000-000000000046"
_IID_IPERSIST_FILE_STR = "0000010B-0000-0000-C000-000000000046"
_FOLDERID_DESKTOP_STR = "B4BFCC3A-DB2C-424C-B029-7FE99A87C641"
_CLSCTX_INPROC_SERVER = 0x1
_COINIT_APARTMENTTHREADED = 0x2
_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106 в знаковом int32


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid(text: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


def _vtable_fn(obj: ctypes.c_void_p, slot: int, restype, *argtypes):
    vtable_ptr = ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(vtable_ptr, ctypes.POINTER(ctypes.c_void_p))[slot]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def _com_release(obj: ctypes.c_void_p) -> None:
    if obj and obj.value:
        _vtable_fn(obj, 2, ctypes.c_ulong)(obj)


def _win_check_hr(hr: int, op: str) -> None:
    if hr < 0:
        raise OSError(f"{op}: HRESULT 0x{hr & 0xFFFFFFFF:08X}")


def _windows_desktop_dir() -> Path | None:
    """Путь к рабочему столу Windows через SHGetKnownFolderPath (работает и с OneDrive)."""
    try:
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None

        fid = _guid(_FOLDERID_DESKTOP_STR)
        pwsz = ctypes.c_void_p()
        hr = shell32.SHGetKnownFolderPath(ctypes.byref(fid), 0, None, ctypes.byref(pwsz))
        try:
            if hr == 0 and pwsz.value:
                raw = ctypes.wstring_at(pwsz.value)
                if raw:
                    return Path(raw)
        finally:
            if pwsz.value:
                ole32.CoTaskMemFree(pwsz)
    except Exception as e:  # noqa: BLE001 — запасной путь ниже
        log.debug("SHGetKnownFolderPath fallback: %s", e)
    fallback = Path.home() / "Desktop"
    return fallback if fallback.is_dir() else None


def _create_windows_lnk(
    lnk_path: Path,
    target: Path,
    working_dir: Path,
    description: str,
    icon_path: Path | None = None,
) -> None:
    """Создаёт или обновляет .lnk через нативный Win32 COM IShellLinkW + IPersistFile."""
    ole32 = ctypes.windll.ole32
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long

    hr_init = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    need_uninit = hr_init in (0, 1)
    if hr_init < 0 and hr_init != _RPC_E_CHANGED_MODE:
        _win_check_hr(hr_init, "CoInitializeEx")

    shell_link = ctypes.c_void_p()
    persist_file = ctypes.c_void_p()
    try:
        clsid = _guid(_CLSID_SHELL_LINK_STR)
        iid_link = _guid(_IID_ISHELL_LINK_W_STR)
        iid_persist = _guid(_IID_IPERSIST_FILE_STR)
        _win_check_hr(
            ole32.CoCreateInstance(
                ctypes.byref(clsid), None, _CLSCTX_INPROC_SERVER,
                ctypes.byref(iid_link), ctypes.byref(shell_link),
            ),
            "CoCreateInstance(ShellLink)",
        )
        # IShellLinkW: [20] SetPath, [9] SetWorkingDirectory, [7] SetDescription, [17] SetIconLocation
        _win_check_hr(_vtable_fn(shell_link, 20, ctypes.c_long, ctypes.c_wchar_p)(shell_link, str(target)), "SetPath")
        _win_check_hr(
            _vtable_fn(shell_link, 9, ctypes.c_long, ctypes.c_wchar_p)(shell_link, str(working_dir)),
            "SetWorkingDirectory",
        )
        _win_check_hr(
            _vtable_fn(shell_link, 7, ctypes.c_long, ctypes.c_wchar_p)(shell_link, description),
            "SetDescription",
        )
        if icon_path is not None and icon_path.is_file():
            _win_check_hr(
                _vtable_fn(shell_link, 17, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_int)(
                    shell_link, str(icon_path), 0,
                ),
                "SetIconLocation",
            )
        # IUnknown::QueryInterface([0]) -> IPersistFile
        _win_check_hr(
            _vtable_fn(shell_link, 0, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(
                shell_link, ctypes.byref(iid_persist), ctypes.byref(persist_file),
            ),
            "QueryInterface(IPersistFile)",
        )
        # IPersistFile::Save([6])
        _win_check_hr(
            _vtable_fn(persist_file, 6, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_int)(
                persist_file, str(lnk_path), 1,
            ),
            "IPersistFile.Save",
        )
    finally:
        _com_release(persist_file)
        _com_release(shell_link)
        if need_uninit:
            ole32.CoUninitialize()


# ── Linux / macOS ──


def _parse_xdg_desktop(text: str, home: Path) -> Path | None:
    """Достаёт XDG_DESKTOP_DIR из ~/.config/user-dirs.dirs (чистая функция для тестов)."""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or not line.startswith("XDG_DESKTOP_DIR="):
            continue
        val = line.split("=", 1)[1].strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        val = val.replace("$HOME", str(home)).replace("${HOME}", str(home))
        if val:
            return Path(val)
    return None


def _linux_desktop_dir(home: Path | None = None) -> Path | None:
    home_dir = home or Path.home()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    cfg_dir = Path(xdg) if xdg else (home_dir / ".config")
    user_dirs = cfg_dir / "user-dirs.dirs"
    if user_dirs.is_file():
        try:
            parsed = _parse_xdg_desktop(user_dirs.read_text(encoding="utf-8", errors="replace"), home_dir)
            if parsed and parsed.is_dir():
                return parsed
        except OSError:
            pass
    for name in ("Desktop", "Рабочий стол"):
        cand = home_dir / name
        if cand.is_dir():
            return cand
    return None


def desktop_dir() -> Path | None:
    """Путь к рабочему столу текущего пользователя или None, если его не удалось найти."""
    if IS_WINDOWS:
        return _windows_desktop_dir()
    if sys.platform == "darwin":
        d = Path.home() / "Desktop"
        return d if d.is_dir() else None
    return _linux_desktop_dir()


def _chmod_exec(path: Path) -> None:
    mode = path.stat().st_mode
    path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _create_macos_shortcut(shortcut_path: Path, project_dir: Path) -> None:
    quoted = shlex.quote(str(project_dir))
    script = (
        "#!/bin/bash\n"
        f"cd {quoted} || exit 1\n"
        "bash ./webui.sh\n"
        "status=$?\n"
        "echo\n"
        'echo "Программа остановлена. Это окно можно закрыть."\n'
        "exit $status\n"
    )
    shortcut_path.write_text(script, encoding="utf-8", newline="\n")
    _chmod_exec(shortcut_path)


def _desktop_exec_quote(arg: str) -> str:
    """Экранирование аргумента для Exec= в файле .desktop (FreeDesktop Desktop Entry Spec)."""
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{escaped}"'


def _create_linux_desktop(shortcut_path: Path, project_dir: Path, icon_path: Path | None = None) -> None:
    launcher = project_dir / "webui.sh"
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.0",
        f"Name={SHORTCUT_TITLE}",
        f"Comment={SHORTCUT_DESC}",
        f"Path={project_dir}",
        f"Exec=/bin/bash {_desktop_exec_quote(str(launcher))}",
        "Terminal=true",
        "Categories=Utility;Archiving;",
    ]
    if icon_path is not None and icon_path.is_file():
        lines.append(f"Icon={icon_path}")
    shortcut_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    _chmod_exec(shortcut_path)


# ── Публичный API ──


def create_desktop_shortcut(
    project_dir: Path | None = None,
    target_dir: Path | None = None,
) -> dict:
    """Создаёт ярлык запуска программы на рабочем столе (или в target_dir).

    Никогда не бросает на файловых ошибках — возвращает {ok, msg, path?, name?}.
    """
    proj = (project_dir or paths.PROJECT).resolve()
    desk = target_dir if target_dir is not None else desktop_dir()
    if desk is None or not desk.is_dir():
        return {"ok": False, "msg": "Не удалось найти папку рабочего стола на этом компьютере"}

    static_dir = proj / "webui_assets" / "static"
    if IS_WINDOWS:
        launcher = proj / "webui.bat"
        if not launcher.is_file():
            return {"ok": False, "msg": f"Не найден файл запуска {launcher.name} в папке программы"}
        shortcut_path = desk / f"{SHORTCUT_TITLE}.lnk"
        existed = shortcut_path.exists()
        icon = static_dir / "app.ico"
        try:
            _create_windows_lnk(shortcut_path, launcher, proj, SHORTCUT_DESC, icon if icon.is_file() else None)
        except OSError as e:
            log.warning("ярлык на рабочем столе: %s", e)
            return {"ok": False, "msg": f"Не получилось создать ярлык на рабочем столе: {e}"}
    elif sys.platform == "darwin":
        launcher = proj / "webui.sh"
        if not launcher.is_file():
            return {"ok": False, "msg": f"Не найден файл запуска {launcher.name} в папке программы"}
        shortcut_path = desk / f"{SHORTCUT_TITLE}.command"
        existed = shortcut_path.exists()
        try:
            _create_macos_shortcut(shortcut_path, proj)
        except OSError as e:
            log.warning("ярлык на рабочем столе: %s", e)
            return {"ok": False, "msg": f"Не получилось создать ярлык на рабочем столе: {e}"}
    else:
        launcher = proj / "webui.sh"
        if not launcher.is_file():
            return {"ok": False, "msg": f"Не найден файл запуска {launcher.name} в папке программы"}
        shortcut_path = desk / f"{SHORTCUT_TITLE}.desktop"
        existed = shortcut_path.exists()
        icon = static_dir / "app.svg"
        try:
            _create_linux_desktop(shortcut_path, proj, icon if icon.is_file() else None)
        except OSError as e:
            log.warning("ярлык на рабочем столе: %s", e)
            return {"ok": False, "msg": f"Не получилось создать ярлык на рабочем столе: {e}"}

    log.info("ярлык на рабочем столе %s: %s", "обновлён" if existed else "создан", shortcut_path)
    msg = (
        f"Ярлык «{SHORTCUT_TITLE}» на рабочем столе обновлён"
        if existed
        else f"Ярлык «{SHORTCUT_TITLE}» создан на рабочем столе"
    )
    return {"ok": True, "path": str(shortcut_path), "name": shortcut_path.name, "updated": existed, "msg": msg}


@router.post("/api/shortcut/desktop")
def api_create_desktop_shortcut():
    """Создаёт на рабочем столе ярлык «Бэкап Яндекс.Диска» для запуска программы одним кликом."""
    return create_desktop_shortcut()
