"""/api/status — всё, что интерфейс опрашивает раз в 1,5 секунды.

Ключи ответа — API для фронтенда: переименовывать их нельзя.
"""

from __future__ import annotations

import os
import time

from fastapi import APIRouter

import utils
from utils import (
    DONATION_URL,
    LINKS_DIRNAME,
    TELEGRAM_CHANNEL,
    TELEGRAM_HANDLE,
    YOUTUBE_VIDEO_URL,
)
from webapp import (
    access,
    autocheck,
    config,
    diagnostics,
    paths,
    phone,
    rescue as rescue_mod,
    selfupdate,
    updates,
)
from webapp.demo import DEMO_STATES, demo_on, demo_rescue
from webapp.folders import FOLDERS_SUMMARY_SEC, disk_folders_summary
from webapp.links import demo_links, links_status
from webapp.local_disk import free_space, local_size
from webapp.queue_db import SLOW_COUNT_SEC, status_db_stats
from webapp.rescue_view import (
    build_rescue_status,
    db_checked_done,
    progress_meter,
    source_live,
)
from webapp.tasks import tm

router = APIRouter()

# Сводка папок с прошлых опросов: база → (когда посчитана, сколько считалась, сводка)
_folders_seen: dict[str, tuple[float, float, dict | None]] = {}


def _folders_summary(disk_db: dict, working: bool) -> dict | None:
    """Сколько папок Диска скачано целиком — для Главной.

    У disk_folders_summary свой кэш на минуту, но он сбрасывается, когда растёт файл базы, а при скачивании
    тот растёт каждые несколько секунд: большой Диск пересчитывался бы по секунде раз за разом. Поэтому,
    пока файлы скачиваются, долгую сводку держим здесь. Базу держит другая программа (busy) — не ждём её.
    """
    key = str(paths.DB_FILE)
    if not disk_db.get("total"):
        _folders_seen.pop(key, None)
        return None
    at, took, data = _folders_seen.get(key, (float("-inf"), 0.0, None))
    start = time.monotonic()
    if disk_db.get("busy") or (working and took > SLOW_COUNT_SEC and start - at < FOLDERS_SUMMARY_SEC):
        return data
    data = disk_folders_summary(paths.DB_FILE)
    _folders_seen[key] = (start, max(took, time.monotonic() - start), data)
    return data


@router.get("/api/status")
def api_status(demo: str | None = None):
    cfg = config.get_config()
    safe_config = {
        "download_dir": cfg.get("download_dir", ""),
        "download_dir_set": cfg.get("download_dir_set", False),
        "max_workers": cfg.get("max_workers", 4),
        "token_masked": config.mask_token(cfg.get("token", "")),
    }
    settings = config.get_settings()
    # Спасение и задачи — раньше баз: иначе «готово» могло бы встретиться с цифрами, снятыми до конца скачивания
    pipe_st = rescue_mod.rescue.status()
    tasks = tm.status()
    working = {name: bool(source_live(name, tasks, None, None)["tasks_running"]) for name in ("disk", "unlim")}
    demo_data = demo_rescue(demo, cfg) if demo in DEMO_STATES and demo_on(demo) else None
    if demo_data:
        token, cookies = demo_data["token"], demo_data["cookies"]
        disk_db, unlim_db = demo_data["disk_db"], demo_data["unlim_db"]
        free = demo_data["free_space"]
        settings["autocheck_hours"] = autocheck.demo_view(demo)["hours"]
    else:
        token = access.token_snapshot(cfg["token"])
        cookies = access.check_cookies()
        disk_db = status_db_stats("disk", working["disk"])
        unlim_db = status_db_stats("unlim", working["unlim"])
        free = free_space(cfg["download_dir"])
    diag = diagnostics.diagnose_tasks()
    unlim_local = local_size(os.path.join(cfg["download_dir"], "_unlim"), sync=False)
    disk_local_base = local_size(cfg["download_dir"], exclude_names=("_unlim",), sync=False)
    if "skipped" in disk_local_base:
        disk_local = disk_local_base
    else:
        disk_local = {
            "files": int(disk_local_base.get("files", 0)) + int(unlim_local.get("files", 0)),
            "bytes": int(disk_local_base.get("bytes", 0)) + int(unlim_local.get("bytes", 0)),
            "partial": bool(disk_local_base.get("partial") or unlim_local.get("partial")),
        }
    live = None
    folders = None
    if not demo_data:
        live = {}
        branches = pipe_st.get("branches") or {}
        for name, db in (("disk", disk_db), ("unlim", unlim_db)):
            checked, done = db_checked_done(db)
            rate = progress_meter.sample(name, checked, done)
            live[name] = source_live(name, tasks, (branches.get(name) or {}).get("state"), rate)
        folders = _folders_summary(disk_db, working["disk"])
    return {
        "app_version": utils.APP_VERSION,
        "donation_url": DONATION_URL,
        "telegram_url": TELEGRAM_CHANNEL,
        "telegram_handle": TELEGRAM_HANDLE,
        "youtube_url": YOUTUBE_VIDEO_URL,
        "config": safe_config,
        "token": token,
        "cookies": cookies,
        "onboarding": access.onboarding_state(cfg, token, cookies, disk_db, unlim_db),
        "disk": {
            "db": disk_db,
            "local": disk_local,
        },
        "unlim": {
            "db": unlim_db,
            "local": unlim_local,
        },
        "tasks": tasks,
        "pipeline": pipe_st,
        "rescue": demo_data["rescue"] if demo_data else build_rescue_status(
            pipe_st, disk_db, unlim_db, token, cookies, cfg, diag, free, disk_local, unlim_local,
            live=live, disk_folders=folders, disk_selected="disk" in settings["sources"],
            unlim_selected="unlim" in settings["sources"]),
        "settings": settings,
        # Автоматическая проверка новых файлов: период, когда следующая и чего она ждёт
        "autocheck": autocheck.demo_view(demo) if demo_data else autocheck.auto.view(settings["autocheck_hours"]),
        # Страница для телефона: включена ли и когда её открывали (сама ссылка — только в /api/phone)
        "phone": phone.page.brief(),
        "links": demo_links(time.time(), os.path.join(cfg["download_dir"], LINKS_DIRNAME), fresh=demo == "setup")
        if demo_data else links_status(cfg, tasks),
        "demo": demo if demo_data else None,
        "diagnostics": diag,
        "yandex_health": diagnostics.health_snapshot(),
        "free_space": free,
        "news": diagnostics.NEWS_LINKS,
        "exit_codes": {str(code): text for code, text in diagnostics.EXIT_EXPLAIN.items()},
        # Вышла новая версия: {current, latest, url, install}, иначе None. GitHub спрашивается в фоне
        "update": _update_block(demo if demo_data else None, cfg),
        # Служебная сводка проверки обновлений для «Настроек» (когда проверяли, ответил ли GitHub)
        "update_meta": {"checked_at": time.time() - 600, "last_ok": True, "busy": False,
                        "latest": utils.APP_VERSION, "url": updates.RELEASES_PAGE} if demo_data
        else updates.meta(),
        # Кнопка «Обновить программу»: как идёт обновление (webapp.selfupdate), иначе None
        "update_job": selfupdate.demo_job(demo) if demo_data else selfupdate.job_status(),
        # Эту версию только что поставило обновление: {from, to, at, backup} — первые 10 минут
        "updated": (selfupdate.demo_updated() if demo == "updated" else None) if demo_data
        else selfupdate.updated_info(),
    }


def _update_block(demo: str | None, cfg: dict) -> dict | None:
    """Новая версия на GitHub и можно ли поставить её кнопкой (install — webapp.selfupdate)."""
    if demo is not None:
        if demo not in ("update", "update_running", "update_manual", "update_failed"):
            return None
        return dict(updates.demo(), install=selfupdate.demo_install())
    u = updates.snapshot()
    return dict(u, install=selfupdate.install_info(cfg)) if u else None
