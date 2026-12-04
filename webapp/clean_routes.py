"""Маршруты чистки Безлимита: перенос уже скачанных файлов в Корзину Яндекса (/api/unlim/clean/*)."""

from __future__ import annotations

import json
import logging
import sqlite3

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from utils import files_text
from webapp import paths
from webapp import rescue as rescue_mod
from webapp import tasks as tasks_mod
from webapp.db_predicates import connect_ro
from webapp.demo import demo_on
from webapp.organize_routes import ORGANIZE_BUSY
from webapp.tasks import SLOT_UNLIM_COLLECT, UNLIM_SLOT_PREFIX, tm
from webapp.verify_routes import VERIFY_BUSY, verify_running

log = logging.getLogger("webui")
router = APIRouter()

CLEAN_KIND = "unlim_clean"
CLEAN_BUSY = ("Сейчас скачанные файлы убираются в Корзину Яндекса. Дождитесь конца или остановите "
              "чистку в «Подробнее» о Безлимите.")
CLEAN_MAX_IDS = 500_000  # больше файлов в Безлимите не бывает; защищает сервер от огромного запроса
CLEAN_IDS_FILE = "unlim_clean_ids.json"


def clean_running() -> bool:
    t = tm.get(SLOT_UNLIM_COLLECT)
    return t is not None and t.alive() and getattr(t, "kind", None) == CLEAN_KIND


class CleanPayload(BaseModel):
    all: bool = False
    ids: list[str] = Field(default_factory=list, max_length=CLEAN_MAX_IDS)


def _unlim_id(fid: str) -> bool:
    return len(fid) <= 4096 and (fid.startswith("/photounlim/") or fid.startswith("photounlim:/"))


@router.get("/api/unlim/clean")
def api_unlim_clean_counts(demo: str | None = None):
    """Сколько скачанного можно убрать в Корзину и сколько уже убрано (для кнопки «всё скачанное»)."""
    empty = {"ok": True, "ready": 0, "ready_bytes": 0, "trashed": 0, "trashed_bytes": 0}
    if demo_on(demo):
        return empty
    if not paths.UNLIM_DB_FILE.exists():
        return empty
    c = None
    try:
        c = connect_ro(paths.UNLIM_DB_FILE)
        cols = {r[1] for r in c.execute("PRAGMA table_info(unlim_files)")}
        if "trashed_at" not in cols:  # база старой версии: чистку ещё не запускали
            return empty
        has_problems = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                 "AND name='unlim_verify_problems'").fetchone()
        skip = " AND file_id NOT IN (SELECT file_id FROM unlim_verify_problems)" if has_problems else ""
        ready = c.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM unlim_files WHERE status='downloaded' "
                          f"AND trashed_at IS NULL{skip}").fetchone()
        gone = c.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM unlim_files "
                         "WHERE trashed_at IS NOT NULL").fetchone()
    except sqlite3.Error as e:
        return {**empty, "ok": False, "msg": f"База занята: {e}"}
    finally:
        if c is not None:
            c.close()
    return {"ok": True, "ready": ready[0], "ready_bytes": ready[1], "trashed": gone[0], "trashed_bytes": gone[1]}


@router.post("/api/unlim/clean/start")
def api_unlim_clean_start(p: CleanPayload):
    """«Убрать в Корзину»: выбранные (ids) или всё скачанное (all) — только то, что уже на компьютере.

    Только когда ничего не качается и не проверяется: чистка сверяет файлы в папке, а скачивание
    и сортировка как раз их пишут и переносят.
    """
    if not p.all and not p.ids:
        return {"ok": False, "msg": "Отметьте файлы, которые нужно убрать в Корзину"}
    if not all(_unlim_id(x) for x in p.ids):
        raise HTTPException(422, "В списке есть файлы не из Безлимита")
    frozen = tm.frozen()
    if frozen:
        return {"ok": False, "msg": frozen}
    if rescue_mod.rescue.is_running():
        return {"ok": False, "msg": "Убрать файлы в Корзину можно, когда скачивание остановлено или закончено"}
    if tasks_mod.organize_moving():
        return {"ok": False, "msg": ORGANIZE_BUSY}
    from webapp import people as people_mod

    if people_mod.people_moving():
        return {"ok": False, "msg": "Сейчас идёт сортировка или откат по людям: дождитесь конца перед чисткой"}
    if clean_running():
        return {"ok": False, "msg": "Чистка уже идёт"}
    if verify_running():
        return {"ok": False, "msg": VERIFY_BUSY}
    if tm.any_alive(UNLIM_SLOT_PREFIX):
        return {"ok": False, "msg": "Сейчас собирается список Безлимита — уберите файлы, когда он соберётся"}
    if not paths.UNLIM_DB_FILE.exists():
        return {"ok": False, "msg": "Убирать нечего: программа ещё ничего не скачала из Безлимита"}
    if p.all:
        args = ["--all"]
    else:
        ids_file = paths.LOG_DIR / CLEAN_IDS_FILE
        try:
            ids_file.parent.mkdir(parents=True, exist_ok=True)
            ids_file.write_text(json.dumps(p.ids, ensure_ascii=False), encoding="utf-8")
        except OSError as e:
            return {"ok": False, "msg": f"Не получилось записать список выбранных файлов: {e}"}
        args = ["--ids", str(ids_file)]
    ok, msg = tm.start(SLOT_UNLIM_COLLECT, "unlim_clean.py", args)
    log.info("чистка Безлимита: %s (%s)", "всё скачанное" if p.all else files_text(len(p.ids)), msg)
    return {"ok": ok, "msg": "Убираю файлы в Корзину Яндекса" if ok else msg}


@router.post("/api/unlim/clean/stop")
def api_unlim_clean_stop():
    """«Остановить чистку». Уже убранное останется в Корзине и отмечено в списке."""
    if not clean_running():
        return {"ok": False, "msg": "Чистка сейчас не идёт"}
    ok, _msg = tm.stop(SLOT_UNLIM_COLLECT)
    return {"ok": ok, "msg": "Чистка остановлена" if ok else "Чистка уже закончилась"}
