"""«Запускать вместе с компьютером»: ярлык в «Автозагрузке» Windows или .desktop в ~/.config/autostart Linux.

Программа открывается без браузера (лаунчер с --no-browser), в Windows — в свёрнутом окне, и продолжает
начатое. Отдельной настройки нет: включено это или нет, говорит сам ярлык, ведь его можно убрать
и без программы. На macOS окно Терминала при входе не свернуть, поэтому там переключателя нет.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from utils import IS_WINDOWS
from webapp import paths, shortcut

log = logging.getLogger("webui")
router = APIRouter()

_FOLDERID_STARTUP_STR = "B97D20BB-F46A-4C97-BA10-5E3608430854"
_APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder"
NO_BROWSER_ARG = "--no-browser"


def folder() -> Path | None:
    """Папка, из которой система запускает программы при входе; None — такой нет или она не нашлась."""
    if IS_WINDOWS:
        return shortcut.windows_known_folder(_FOLDERID_STARTUP_STR)
    if sys.platform.startswith("linux"):
        config = os.environ.get("XDG_CONFIG_HOME")
        return (Path(config) if config else Path.home() / ".config") / "autostart"
    return None


def _suffix() -> str:
    return ".lnk" if IS_WINDOWS else ".desktop"


def _launcher(proj: Path) -> Path:
    return proj / ("webui.bat" if IS_WINDOWS else "webui.sh")


def _mine(where: Path, proj: Path) -> Path | None:
    """Ярлык именно этой копии программы: у второй копии (второй аккаунт) свой."""
    try:
        found = sorted(where.glob(f"{shortcut.SHORTCUT_TITLE}*{_suffix()}"))
    except OSError:
        return None
    for link in found:
        target = shortcut.shortcut_folder(link)
        if target is not None and shortcut.same_folder(target, proj):
            return link
    return None


def _switched_off_by_windows(link: Path) -> bool:
    """Ярлык на месте, но в Диспетчере задач автозагрузка этой программы выключена."""
    if not IS_WINDOWS:
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _APPROVED_KEY) as key:
            value, _ = winreg.QueryValueEx(key, link.name)
    except OSError:
        return False  # записи нет — Windows запускает ярлык
    return isinstance(value, bytes) and bool(value) and bool(value[0] & 1)


def _switched_off_by_linux(link: Path) -> bool:
    """Автозапуск выключили в настройках рабочего стола: они дописывают это в сам файл."""
    if IS_WINDOWS:
        return False
    try:
        lines = [x.strip().lower() for x in link.read_text(encoding="utf-8").splitlines()]
    except (OSError, ValueError):
        return False
    return "hidden=true" in lines or "x-gnome-autostart-enabled=false" in lines


def state() -> dict:
    """blocked — ярлык есть, но Windows его не запускает: включить может только сам человек."""
    proj = paths.PROJECT.resolve()
    where = folder()
    if where is None or not _launcher(proj).is_file():
        return {"supported": False, "enabled": False, "blocked": False}
    link = _mine(where, proj)
    on = link is not None and not _switched_off_by_linux(link)
    return {"supported": True, "enabled": on, "blocked": on and _switched_off_by_windows(link)}


def enable() -> None:
    proj = paths.PROJECT.resolve()
    where = folder()
    if where is None or not _launcher(proj).is_file():
        raise OSError("на этой системе программа так не умеет")
    where.mkdir(parents=True, exist_ok=True)
    link = _mine(where, proj) or shortcut.own_shortcut(where, _suffix(), proj)
    static = proj / "webui_assets" / "static"
    if IS_WINDOWS:
        shortcut.create_windows_lnk(link, _launcher(proj), proj, shortcut.SHORTCUT_DESC, static / "app.ico",
                                    arguments=NO_BROWSER_ARG, minimized=True)
    else:
        shortcut.create_linux_desktop(link, proj, static / "app.svg", args=f"{NO_BROWSER_ARG} --keep-open")
    log.info("программа будет запускаться вместе с компьютером: %s", link)


def disable() -> None:
    where = folder()
    link = _mine(where, paths.PROJECT.resolve()) if where else None
    if link is not None:
        link.unlink(missing_ok=True)
        log.info("программа больше не запускается вместе с компьютером")


class AutostartPayload(BaseModel):
    enabled: bool


@router.get("/api/autostart")
def api_autostart():
    return state()


@router.post("/api/autostart")
def api_autostart_set(payload: AutostartPayload):
    if os.environ.get("YADISK_DEMO") == "1":
        raise HTTPException(409, "Это демо: автозагрузка компьютера не меняется")
    try:
        if payload.enabled:
            enable()
        else:
            disable()
    except OSError as e:
        log.warning("автозагрузка: %s", e)
        raise HTTPException(500, f"Не получилось изменить автозагрузку: {e}") from e
    return state()
