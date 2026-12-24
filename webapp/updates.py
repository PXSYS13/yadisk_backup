"""Новая версия на GitHub: Главная подсказывает, что пора обновиться.

Программу скачивают ZIP-архивом и запускают webui.bat, поэтому о новых версиях люди
узнают только из Telegram, а важные исправления выходят почти каждый день. Раз в 6 часов
программа спрашивает у GitHub номер последнего релиза и, если он новее, показывает
спокойную плашку. Сама проверка ничего не скачивает и не устанавливает: новую версию ставит
кнопка «Обновить программу» на этой плашке (webapp.selfupdate), и только по нажатию.

GitHub спрашиваем в фоновом потоке: /api/status опрашивается раз в 1,5 с, и ждать GitHub
там нельзя. Нет сети, GitHub не ответил или ответил ерундой — молчим и помним последний
удачный ответ.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time

import requests

import utils

log = logging.getLogger("webui")

REPO = "PXSYS13/yadisk_backup"
RELEASES_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
# Запасная ссылка «Что нового», если GitHub прислал странную страницу релиза
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
# Программа одним файлом: release.yml прикладывает его к каждому релизу. По числу скачиваний этого файла
# автор видит, сколько людей пользуется программой, и ей не нужно ничего о себе сообщать
ZIP_NAME = "yadisk_backup-main.zip"
CHECK_EVERY_SEC = 6 * 3600
FETCH_TIMEOUT = (3, 5)
# Обычно ответ — несколько КБ; описание релиза бывает до 125 000 знаков, по-русски это до 250 КБ
MAX_BYTES = 512 * 1024

_SHA256_RE = re.compile(r"sha256:([0-9a-f]{64})")
_VERSION_RE = re.compile(r"v?(\d{1,6})\.(\d{1,6})(?:\.(\d{1,6}))?")

_lock = threading.Lock()
# asked_at — когда последний раз спрашивали GitHub (time.monotonic), latest — последний удачный ответ,
# checked_at — когда завершилась последняя проверка (unix-время для UI), last_ok — ответил ли GitHub
_state: dict = {"asked_at": None, "latest": None, "busy": False, "checked_at": None, "last_ok": None}
_thread: threading.Thread | None = None  # последняя фоновая проверка (тесты ждут её)
_on_found = None  # хук: новая версия найдена в фоне (webapp.selfupdate.maybe_auto_install)


def parse_version(text) -> tuple[int, int, int] | None:
    """«v2.7.10» → (2, 7, 10); не номер версии → None.

    Сравнивать версии строками нельзя: строкой «2.10.0» меньше «2.9.0».
    """
    if not isinstance(text, str):
        return None
    m = _VERSION_RE.fullmatch(text.strip())
    if not m:
        return None
    major, minor, patch = m.groups()
    return int(major), int(minor), int(patch or 0)


def is_newer(latest, current) -> bool:
    """Версия latest новее current (оба — строки вида «2.7.2» или «v2.7.2»)."""
    a, b = parse_version(latest), parse_version(current)
    return a is not None and b is not None and a > b


def _release_zip(assets) -> dict | None:
    """ZIP программы среди файлов релиза: {"url", "sha256"}; None — его нет или GitHub не назвал его хеш."""
    for asset in assets if isinstance(assets, list) else []:
        if not isinstance(asset, dict) or asset.get("name") != ZIP_NAME:
            continue
        url = str(asset.get("browser_download_url"))
        digest = _SHA256_RE.fullmatch(str(asset.get("digest")))
        if digest and url.startswith(f"https://github.com/{REPO}/releases/download/"):
            return {"url": url, "sha256": digest.group(1)}
    return None


def fetch_latest(url: str | None = None) -> dict | None:
    """Последний релиз на GitHub: {"version": "2.8.0", "url": страница релиза} или None.

    Если к релизу приложен ZIP программы, в ответе есть и "zip": {"url", "sha256"}.
    None — нет сети, ответ не 200 (в том числе лимит запросов GitHub), слишком большой,
    не JSON или без номера версии. Проверка необязательная, поэтому ни одна ошибка
    отсюда не выходит.
    """
    url = RELEASES_URL if url is None else url
    if not url:
        return None
    try:
        with requests.get(url, timeout=FETCH_TIMEOUT, stream=True,
                          headers={"Accept": "application/vnd.github+json", "User-Agent": "yadisk_backup"}) as r:
            if r.status_code != 200:
                return None
            body = r.raw.read(MAX_BYTES + 1, decode_content=True)
        if len(body) > MAX_BYTES:
            return None
        data = json.loads(body.decode("utf-8"))
    except Exception as e:  # обрыв посреди ответа приходит исключением urllib3, а не requests
        log.debug("проверка новой версии: %s: %s", type(e).__name__, e)
        return None
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    version = parse_version(data.get("tag_name"))
    if version is None:
        return None
    page = data.get("html_url")
    if not isinstance(page, str) or not page.startswith(f"https://github.com/{REPO}/releases/"):
        page = RELEASES_PAGE
    found = {"version": "%d.%d.%d" % version, "url": page}
    program = _release_zip(data.get("assets"))
    if program:
        found["zip"] = program
    return found


def offered() -> dict | None:
    """Последний релиз (как в fetch_latest), если он новее нашей версии, иначе None. GitHub не спрашивает."""
    with _lock:
        latest = _state["latest"]
    return latest if update_info(latest) else None


def offered_version() -> str | None:
    """Версия последнего релиза, если она новее нашей (из памяти, без запроса к GitHub), иначе None."""
    release = offered()
    return release["version"] if release else None


def update_info(latest: dict | None, current: str | None = None) -> dict | None:
    """{current, latest, url} для /api/status.update, если latest новее current, иначе None."""
    current = utils.APP_VERSION if current is None else current
    if not latest or not is_newer(latest.get("version"), current):
        return None
    return {"current": current, "latest": latest["version"], "url": latest["url"]}


def set_on_found(hook) -> None:
    """Регистрирует обработчик, вызываемый после удачной фоновой проверки новой версии."""
    global _on_found
    _on_found = hook


def meta() -> dict:
    """Служебное состояние проверки обновлений для «Настроек» (без сетевых запросов)."""
    with _lock:
        latest = _state.get("latest")
        return {
            "checked_at": _state.get("checked_at"),
            "last_ok": _state.get("last_ok"),
            "busy": bool(_state.get("busy")),
            "latest": latest.get("version") if isinstance(latest, dict) else None,
            "url": latest.get("url") if isinstance(latest, dict) else RELEASES_PAGE,
        }


def check(*, trigger_auto: bool = True) -> dict | None:
    """Спросить GitHub сейчас. Удачный ответ запоминается, неудача ничего не стирает."""
    found = None
    try:
        found = fetch_latest()
    finally:
        now_wall = time.time()
        with _lock:
            if found is not None:
                _state["latest"] = found
            _state["checked_at"] = now_wall
            _state["last_ok"] = found is not None
            _state["busy"] = False
    if found is None:
        log.info("проверка новой версии: GitHub не ответил, спрошу снова через %d ч", CHECK_EVERY_SEC // 3600)
    elif is_newer(found["version"], utils.APP_VERSION):
        log.info("на GitHub вышла версия %s (у нас %s)", found["version"], utils.APP_VERSION)
        if trigger_auto and _on_found is not None:
            try:
                _on_found(found)
            except Exception as e:
                log.debug("хук автообновления: %s: %s", type(e).__name__, e)
    return found


def check_now() -> dict:
    """Ручная проверка обновлений по кнопке «Проверить сейчас»: сразу спрашивает GitHub."""
    current = utils.APP_VERSION
    if not RELEASES_URL:
        return {
            "ok": False,
            "state": "disabled",
            "current": current,
            "latest": None,
            "url": RELEASES_PAGE,
            "checked_at": None,
            "msg": "Проверка обновлений сейчас отключена",
        }
    wait_thread: threading.Thread | None = None
    with _lock:
        if _state["busy"]:
            wait_thread = _thread
        else:
            _state["asked_at"] = time.monotonic()
            _state["busy"] = True
    if wait_thread is not None:
        wait_thread.join(timeout=10.0)
        with _lock:
            found = _state.get("latest") if _state.get("last_ok") else None
            checked_at = _state.get("checked_at")
    else:
        found = check(trigger_auto=False)
        with _lock:
            checked_at = _state.get("checked_at")
    if found is None:
        with _lock:
            prev = _state.get("latest")
        return {
            "ok": False,
            "state": "offline",
            "current": current,
            "latest": prev["version"] if isinstance(prev, dict) else None,
            "url": prev["url"] if isinstance(prev, dict) else RELEASES_PAGE,
            "checked_at": checked_at,
            "msg": "GitHub сейчас не ответил — проверьте интернет и попробуйте позже",
        }
    if is_newer(found["version"], current):
        return {
            "ok": True,
            "state": "available",
            "current": current,
            "latest": found["version"],
            "url": found["url"],
            "checked_at": checked_at,
            "msg": f"Вышла версия {found['version']} — можно обновиться одной кнопкой",
        }
    return {
        "ok": True,
        "state": "up_to_date",
        "current": current,
        "latest": found["version"],
        "url": found["url"],
        "checked_at": checked_at,
        "msg": f"У вас последняя версия ({current})",
    }


def snapshot(now: float | None = None) -> dict | None:
    """/api/status.update: сразу из памяти, а GitHub — в фоне, не чаще раза в 6 часов.

    Первый ответ GitHub появится в одном из следующих опросов статуса.
    """
    global _thread
    now = time.monotonic() if now is None else now
    with _lock:
        asked = _state["asked_at"]
        start = (bool(RELEASES_URL) and not _state["busy"]
                 and (asked is None or now - asked >= CHECK_EVERY_SEC))
        if start:
            _state.update(asked_at=now, busy=True)
        latest = _state["latest"]
    if start:
        try:
            _thread = threading.Thread(target=check, name="update-check", daemon=True)
            _thread.start()
        except RuntimeError:  # поток не запустился — спросим в следующий раз
            with _lock:
                _state.update(asked_at=asked, busy=False)
    return update_info(latest)


def demo(current: str | None = None) -> dict:
    """Демо-состояние update: «вышла» следующая версия."""
    current = utils.APP_VERSION if current is None else current
    major, minor, _patch = parse_version(current) or (0, 0, 0)
    return {"current": current, "latest": f"{major}.{minor + 1}.0", "url": RELEASES_PAGE}
