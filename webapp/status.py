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
    config,
    diagnostics,
    paths,
    rescue as rescue_mod,
    selfupdate,
    updates,
)
from webapp.demo import DEMO_STATES, demo_on, demo_rescue
from webapp.folders import disk_folders_summary
from webapp.links import demo_links, links_status
from webapp.local_disk import free_space, local_size
from webapp.queue_db import disk_db_stats, unlim_db_stats
from webapp.rescue_view import (
    build_rescue_status,
    db_checked_done,
    progress_meter,
    source_live,
)
from webapp.tasks import tm

router = APIRouter()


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
    demo_data = demo_rescue(demo, cfg) if demo in DEMO_STATES and demo_on(demo) else None
    if demo_data:
        token, cookies = demo_data["token"], demo_data["cookies"]
        disk_db, unlim_db = demo_data["disk_db"], demo_data["unlim_db"]
        free = demo_data["free_space"]
    else:
        token = access.token_snapshot(cfg["token"])
        cookies = access.check_cookies()
        disk_db = disk_db_stats()
        unlim_db = unlim_db_stats()
        free = free_space(cfg["download_dir"])
    pipe_st = rescue_mod.rescue.status()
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
    tasks = tm.status()
    live = None
    folders = None
    if not demo_data:
        live = {}
        branches = pipe_st.get("branches") or {}
        for name, db in (("disk", disk_db), ("unlim", unlim_db)):
            checked, done = db_checked_done(db)
            rate = progress_meter.sample(name, checked, done)
            live[name] = source_live(name, tasks, (branches.get(name) or {}).get("state"), rate)
        folders = disk_folders_summary(paths.DB_FILE) if disk_db.get("total") else None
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
            live=live, disk_folders=folders, disk_selected="disk" in settings["sources"]),
        "settings": settings,
        "links": demo_links(time.time(), os.path.join(cfg["download_dir"], LINKS_DIRNAME)) if demo_data
        else links_status(cfg, tasks),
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
