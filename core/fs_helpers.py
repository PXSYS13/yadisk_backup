"""Общие ОС-примитивы: безопасные ссылки/junction, атомарная запись, ротация логов, выбор папки."""

from __future__ import annotations

import codecs
import errno
import json
import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

if sys.platform.startswith("win"):
    import msvcrt
else:
    import fcntl

_IS_WINDOWS = sys.platform.startswith("win")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_IO_REPARSE_TAG_SYMLINK = 0xA000000C
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
_REPARSE_TAG_NAME_SURROGATE = 0x20000000
_WIN_SHARING_ERRORS = frozenset({5, 32, 33})  # ACCESS_DENIED, SHARING_VIOLATION, LOCK_VIOLATION


def _long(path: str | os.PathLike) -> str:
    p = str(path)
    if not _IS_WINDOWS:
        return p
    abs_path = os.path.abspath(p)
    if len(abs_path) < 240 or abs_path.startswith("\\\\?\\"):
        return abs_path
    if abs_path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + abs_path[2:]
    return "\\\\?\\" + abs_path


def is_symlink_or_junction(path: str | os.PathLike, *, st: os.stat_result | None = None) -> bool:
    """True для symlink и Windows junction/name-surrogate reparse point.

    НЕ срабатывает на облачных файлах/папках Windows (OneDrive, iCloud, Яндекс.Диск,
    Google Drive), у которых стоит FILE_ATTRIBUTE_REPARSE_POINT без бита name-surrogate.
    """
    lp = _long(path)
    if st is None:
        try:
            st = os.lstat(lp)
        except OSError:
            return False
    if stat.S_ISLNK(st.st_mode):
        return True
    if _IS_WINDOWS:
        attrs = getattr(st, "st_file_attributes", 0) or 0
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            tag = getattr(st, "st_reparse_tag", 0) or 0
            if tag:
                return bool(
                    (tag & _REPARSE_TAG_NAME_SURROGATE)
                    or tag in (_IO_REPARSE_TAG_SYMLINK, _IO_REPARSE_TAG_MOUNT_POINT)
                )
            # Если Python/ФС не вернул st_reparse_tag, проверяем реальный путь через isjunction (3.12+)
            is_junc = getattr(os.path, "isjunction", None)
            if callable(is_junc):
                try:
                    return bool(is_junc(lp))
                except OSError:
                    return False
            return False
    return False


def replace_with_retry(
    src: str | os.PathLike,
    dst: str | os.PathLike,
    *,
    attempts: int = 8,
    delay: float = 0.05,
) -> None:
    """os.replace с короткими повторами при кратковременной блокировке файла на Windows (AV/индексатор)."""
    src_p = _long(src)
    dst_p = _long(dst)
    last_exc: OSError | None = None
    for i in range(max(1, attempts)):
        try:
            os.replace(src_p, dst_p)
            return
        except PermissionError as exc:
            last_exc = exc
            if not _IS_WINDOWS or i + 1 >= attempts:
                raise
            time.sleep(delay * (i + 1))
        except OSError as exc:
            last_exc = exc
            if not _IS_WINDOWS or getattr(exc, "winerror", None) not in _WIN_SHARING_ERRORS or i + 1 >= attempts:
                raise
            time.sleep(delay * (i + 1))
    if last_exc is not None:
        raise last_exc


def atomic_write_bytes(
    path: str | os.PathLike,
    data: bytes,
    *,
    mode: int | None = None,
) -> None:
    """Атомарно записывает bytes во временный файл в той же папке (flush+fsync) и заменяет цель."""
    target = Path(path)
    parent = target.parent
    os.makedirs(_long(parent), exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name[:40]}.", suffix=".tmp", dir=_long(parent))
    try:
        with os.fdopen(fd, "wb") as f:
            fd = -1
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        if mode is not None and not _IS_WINDOWS:
            try:
                os.chmod(_long(tmp_name), mode)
            except OSError:
                pass
        replace_with_retry(tmp_name, target)
        if mode is not None and not _IS_WINDOWS:
            try:
                os.chmod(_long(target), mode)
            except OSError:
                pass
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(_long(tmp_name))
        except OSError:
            pass
        raise


def atomic_write_text(
    path: str | os.PathLike,
    content: str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
) -> None:
    """Атомарная запись текста в UTF-8 с fsync и повтором replace на Windows."""
    atomic_write_bytes(path, content.encode(encoding), mode=mode)


def atomic_write_json(
    path: str | os.PathLike,
    payload: object,
    *,
    indent: int = 2,
    mode: int | None = None,
) -> None:
    """Атомарная запись JSON в UTF-8."""
    raw = json.dumps(payload, ensure_ascii=False, indent=indent) + "\n"
    atomic_write_text(path, raw, encoding="utf-8", mode=mode)


# ── .env, сохранённый не в UTF-8 ──

_ENV_KEY = re.compile(r"(?m)^[ \t]*(?:export[ \t]+)?[A-Za-z_]\w*[ \t]*=")
_RUSSIAN_WORD = re.compile("[А-Яа-яЁё]{3}")


def _decoded(raw: bytes, encoding: str = "utf-8") -> str | None:
    try:
        return raw.decode(encoding)
    except (UnicodeDecodeError, LookupError):  # LookupError — такой кодировки нет в этой системе
        return None


def _env_text(raw: bytes) -> str | None:
    """Текст .env, который Блокнот сохранил как «Юникод», «UTF-8 с BOM» или «ANSI». None — не прочитать."""
    if raw.startswith(codecs.BOM_UTF8):
        return _decoded(raw, "utf-8-sig")
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return _decoded(raw, "utf-16")
    # Строки в UTF-8 оставляем как есть: в «ANSI» бывает и одна, дописанная из командной строки
    lines = raw.split(b"\n")
    odd = b"\n".join(line for line in lines if _decoded(line) is None)
    # «ANSI» зависит от языка Windows. Русские слова в cp1251 узнаём на любой: файл могли принести с другого
    # компьютера. Иначе — кодировка этой Windows (mbcs; в Linux и macOS такой нет)
    if _RUSSIAN_WORD.search(_decoded(odd, "cp1251") or "") or _decoded(odd, "mbcs") is None:
        ansi = "cp1251"
    else:
        ansi = "mbcs"
    parts = [_decoded(line) if _decoded(line) is not None else _decoded(line, ansi) for line in lines]
    if None in parts:
        return None
    text = "\n".join(parts)
    return text if "\0" not in text and _ENV_KEY.search(text) else None


def repair_env_file(path: str | os.PathLike) -> None:
    """Переводит .env в UTF-8, если его сохранили в другой кодировке. Зовите перед load_dotenv.

    Из-за одной русской буквы в «ANSI» программа не запускалась, а с меткой BOM терялась первая строка,
    обычно ключ. Прежний файл остаётся рядом (.env.backup-…). Не прочитать его совсем — он только
    переименовывается, и программа начинает без настроек. Не бросает.
    """
    env = Path(path)
    try:
        raw = env.read_bytes()
    except OSError:
        return
    has_bom = raw.startswith(codecs.BOM_UTF8)
    if not has_bom and _decoded(raw) is not None:
        return
    text = _env_text(raw)
    backup = _free_name(env, f"{env.name}.backup-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        if text is None:
            os.replace(env, backup)
            _say("  Файл настроек .env повреждён, прочитать его не получилось. Он лежит рядом под именем\n"
                 f"  {backup.name}, а программа запускается без настроек: ключ и папку укажите заново.")
            return
        if not has_bom:  # метка BOM — единственная разница: копия с ключом внутри ни к чему
            atomic_write_bytes(backup, raw, mode=0o600)
        atomic_write_bytes(env, text.encode("utf-8"), mode=0o600)
        if not has_bom:
            _say("  Файл настроек .env был сохранён в другой кодировке (так бывает в Блокноте) — исправил,\n"
                 f"  настройки на месте. Прежний файл лежит рядом: {backup.name}")
    except OSError as e:
        if text is not None:  # .env остался как был: иначе копии с ключом копились бы с каждым запуском
            try:
                os.unlink(backup)
            except OSError:
                pass
        _say(f"  Файл настроек .env сохранён в другой кодировке, а исправить его не получилось ({e.strerror}).\n"
             "  Запустите программу ещё раз. Не поможет — откройте этот файл в Блокноте:\n"
             "  «Файл» → «Сохранить как» → «Кодировка»: UTF-8.")


def _free_name(near: Path, name: str) -> Path:
    cand, n = near.with_name(name), 2
    while cand.exists():
        cand, n = near.with_name(f"{name}-{n}"), n + 1
    return cand


def _say(text: str) -> None:
    """Строка в окно программы. .env читается раньше, чем настроены журналы и кодировка вывода."""
    try:
        print(text, flush=True)
    except (OSError, ValueError):
        pass


# Так система отвечает, когда замок держит другой процесс
_LOCK_BUSY_ERRNOS = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}


def _try_lock(fd: int) -> None:
    if sys.platform.startswith("win"):
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def file_lock(path: str | os.PathLike) -> Iterator[bool]:
    """Замок между процессами на файле path. True — он наш, False — его держит другой процесс.

    Замок держит сама система и снимает вместе с процессом, даже если тот убили: забытым он не бывает.
    Сам файл не удаляем: пока он лежит, все берут замок на одном и том же файле. Где замков нет
    (часть сетевых папок) или файл не создать, тоже True: работаем без защиты, как раньше.
    """
    try:
        fd = os.open(_long(path), os.O_RDWR | os.O_CREAT, 0o666)
    except OSError:
        yield True
        return
    try:
        try:
            _try_lock(fd)
            ours = True
        except OSError as e:
            ours = e.errno not in _LOCK_BUSY_ERRNOS
        yield ours
    finally:
        os.close(fd)


class WindowsSafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler, устойчивый к WinError 32/5 при ротации лога под Windows.

    Не вызывает logging внутри doRollover (исключает рекурсивный захват lock).
    """

    def __init__(self, *args, **kwargs):
        self._in_rollover = False
        super().__init__(*args, **kwargs)

    def doRollover(self) -> None:
        if self._in_rollover:
            return
        self._in_rollover = True
        try:
            super().doRollover()
        except PermissionError:
            if not _IS_WINDOWS:
                raise
            # Файл занят антивирусом/просмотром лога — переоткрываем текущий и продолжаем писать
            try:
                if self.stream is None or self.stream.closed:
                    self.stream = self._open()
            except OSError:
                pass
        except OSError as exc:
            if not _IS_WINDOWS or getattr(exc, "winerror", None) not in _WIN_SHARING_ERRORS:
                raise
            try:
                if self.stream is None or self.stream.closed:
                    self.stream = self._open()
            except OSError:
                pass
        finally:
            self._in_rollover = False


def close_logger_handlers(logger: logging.Logger) -> None:
    """Безопасно закрывает и отцепляет все обработчики логгера без утечки файловых дескрипторов."""
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.flush()
        except Exception:  # noqa: BLE001
            pass
        try:
            h.close()
        except Exception:  # noqa: BLE001
            pass


def pick_folder_dialog(initial_dir: str = "", title: str = "Выберите папку") -> dict:
    """Открывает нативный диалог выбора папки (Windows PowerShell / macOS osascript / tkinter).

    Начальный путь передаётся строго через переменную окружения YADISK_PICK_INIT.
    """
    init = str(initial_dir or "").strip()
    env = os.environ.copy()
    if init:
        env["YADISK_PICK_INIT"] = init
    else:
        env.pop("YADISK_PICK_INIT", None)
    env["YADISK_PICK_TITLE"] = str(title or "Выберите папку")

    if _IS_WINDOWS:
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$dlg.Description = $env:YADISK_PICK_TITLE; "
            "$dlg.ShowNewFolderButton = $true; "
            "if ($env:YADISK_PICK_INIT -and (Test-Path -LiteralPath $env:YADISK_PICK_INIT)) { "
            "  $dlg.SelectedPath = $env:YADISK_PICK_INIT "
            "}; "
            # Без владельца «поверх всех» окно открывалось позади браузера: казалось, что кнопка не работает
            "$top = New-Object System.Windows.Forms.Form -Property @{TopMost = $true; ShowInTaskbar = $false}; "
            "if ($dlg.ShowDialog($top) -eq [System.Windows.Forms.DialogResult]::OK) { "
            "  [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "  Write-Output $dlg.SelectedPath "
            "}"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                env=env,
            )
            picked = (res.stdout or "").strip()
            return {"ok": True, "picked": bool(picked), "path": picked}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "picked": False, "path": "", "error": f"Не удалось открыть диалог выбора папки: {exc}"}

    if sys.platform == "darwin":
        script = (
            'set dlgTitle to system attribute "YADISK_PICK_TITLE"\n'
            'set initDir to system attribute "YADISK_PICK_INIT"\n'
            'try\n'
            '  if initDir is not "" then\n'
            '    set p to choose folder with prompt dlgTitle default location (POSIX file initDir)\n'
            '  else\n'
            '    set p to choose folder with prompt dlgTitle\n'
            '  end if\n'
            '  return POSIX path of p\n'
            'on error number -128\n'
            '  return ""\n'
            'end try\n'
        )
        try:
            res = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                env=env,
            )
            picked = (res.stdout or "").strip()
            return {"ok": True, "picked": bool(picked), "path": picked}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "picked": False, "path": "", "error": f"Не удалось открыть диалог выбора папки: {exc}"}

    # Linux / прочие: tkinter fallback
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:  # noqa: BLE001
            pass
        try:
            picked = filedialog.askdirectory(
                title=str(title or "Выберите папку"),
                initialdir=init if init and os.path.isdir(init) else None,
            ) or ""
        finally:
            root.destroy()
        return {"ok": True, "picked": bool(picked), "path": str(picked)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "picked": False, "path": "", "error": f"Не удалось открыть диалог выбора папки: {exc}"}
