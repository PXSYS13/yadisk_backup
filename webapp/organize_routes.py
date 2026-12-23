"""Маршруты сортировки скачанных файлов по типам (/api/organize/*) и проверка безопасного пути."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel

from organize import replay_moves
from utils import is_safe_dir
from webapp import paths, rescue as rescue_mod
from webapp.tasks import SLOT_DISK, SLOT_LINKS, SLOT_ORGANIZE, UNLIM_SLOT_PREFIX, tm
from webapp.verify_routes import verify_running

router = APIRouter()

ORGANIZE_BUSY = "Сначала дождитесь конца сортировки: она переносит файлы, и скачивание их перепутает"


def _resp(t: tuple[bool, str]) -> dict:
    return {"ok": t[0], "msg": t[1]}


def _inside_program(path: str) -> bool:
    """Сама папка программы, её предки или любая подпапка, кроме PROJECT/downloads."""
    try:
        p = Path(path).resolve()
        project = paths.PROJECT.resolve()
        allowed_dl = (project / "downloads").resolve()
    except OSError:
        return True
    if p == project or p in project.parents:
        return True
    if project in p.parents:
        return not (p == allowed_dl or allowed_dl in p.parents)
    return False


class OrganizePayload(BaseModel):
    input: str
    action: str = "report-only"  # report-only | move


def is_safe_organize_path(path: str) -> tuple[bool, str]:
    """Сортировать можно только существующую НЕ системную папку и не папку самого инструмента."""
    ok, msg = is_safe_dir(path, must_exist=True)
    if not ok:
        return ok, msg
    if _inside_program(path):
        return False, "Нельзя сортировать папку самого инструмента: уедут state.db, .env и скрипты"
    return True, "OK"


@router.post("/api/organize")
def organize(payload: OrganizePayload):
    ok, msg = is_safe_organize_path(payload.input)
    if not ok:
        return {"ok": False, "msg": msg}
    if payload.action not in ("report-only", "move"):
        return {"ok": False, "msg": "Неизвестное действие"}
    if payload.action == "move" and verify_running():
        return {"ok": False, "msg": "Сейчас идёт проверка скачанных файлов: дождитесь её конца или "
                                    "остановите её в «Подробнее» — потом раскладывайте"}
    if payload.action == "move":
        from webapp.clean_routes import CLEAN_BUSY, clean_running

        if clean_running():
            return {"ok": False, "msg": CLEAN_BUSY}
    # И во время ожидания раунда: следующий раунд скачал бы разложенные файлы заново
    if payload.action == "move" and (rescue_mod.rescue.is_running() or tm.any_alive(SLOT_DISK)
                                     or tm.any_alive(UNLIM_SLOT_PREFIX) or tm.any_alive(SLOT_LINKS)):
        return {"ok": False, "msg": "Сначала остановите скачивание: сортировка во время загрузки перепутает файлы"}
    if payload.action == "move":
        from webapp import people as people_mod

        if people_mod.people_moving():
            return {
                "ok": False,
                "msg": "Сейчас идёт сортировка или откат по людям: дождитесь её конца "
                       "перед сортировкой по типам",
            }
    return _resp(tm.start(SLOT_ORGANIZE, "organize.py",
                          ["--input", payload.input,
                           "--action", payload.action]))


@router.post("/api/organize/stop")
def organize_stop():
    ok, msg = tm.stop(SLOT_ORGANIZE)
    if ok:
        replay_moves(paths.DB_FILE.parent)  # процесс оборван посреди пачки: её новые пути — в базу
    return _resp((ok, msg))
