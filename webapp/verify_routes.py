"""Маршруты проверки скачанных файлов (/api/verify/*)."""

from __future__ import annotations

import logging
import sqlite3

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from organize import replay_moves
from state import State
from unlim_common import requeue_verify_problems
from utils import SET_ASIDE_DIRNAME, files_text
from webapp import config, paths, rescue as rescue_mod, tasks as tasks_mod
from webapp.tasks import SLOT_DISK, SLOT_UNLIM_COLLECT, UNLIM_SLOT_PREFIX, tm

log = logging.getLogger("webui")
router = APIRouter()

# Источник → (слот, скрипт, аргументы, вид задачи). Слот общий со скачиванием этого
# источника: пока проверка читает файлы, скачивание туда не запускается
VERIFY_TASKS = {
    "disk": (SLOT_DISK, "main.py", ["verify"], "disk_verify"),
    "unlim": (SLOT_UNLIM_COLLECT, "unlim_download.py", ["--verify"], "unlim_verify"),
}
VERIFY_BUSY = ("Сейчас идёт проверка скачанных файлов. Дождитесь её конца или остановите её "
               "в «Подробнее» — потом нажмите «Продолжить».")

# «Скачать недостающие» — missing, «Заменить повреждённые» — damaged (размер или MD5 не совпали)
REQUEUE_KINDS = {"all": ("missing", "size", "md5"), "missing": ("missing",), "damaged": ("size", "md5")}


class VerifyPayload(BaseModel):
    source: str = Field(default="disk", pattern="^(disk|unlim)$")


class RequeuePayload(VerifyPayload):
    what: str = Field(default="all", pattern="^(all|missing|damaged)$")


def verify_running(source: str | None = None) -> bool:
    """Идёт проверка скачанного: у источника или, без source, у любого."""
    for name, (slot, _script, _args, kind) in VERIFY_TASKS.items():
        t = tm.get(slot)
        if source in (None, name) and t is not None and t.alive() and getattr(t, "kind", None) == kind:
            return True
    return False


@router.post("/api/verify/start")
def api_verify_start(p: VerifyPayload):
    """«Проверить скачанные файлы»: на месте ли они, совпадают ли размер и MD5 с Яндексом.

    Только когда спасение не идёт: оно само пишет в эту папку, и проверка нашла бы
    «испорченными» файлы, которые как раз докачиваются.
    """
    frozen = tm.frozen()
    if frozen:
        return {"ok": False, "msg": frozen}
    if rescue_mod.rescue.is_running():
        raise HTTPException(409, "Проверить файлы можно, когда скачивание остановлено или закончено: "
                                 "сейчас программа сама записывает файлы в папку")
    if tasks_mod.organize_moving():
        return {"ok": False, "msg": "Сначала дождитесь конца сортировки: она переносит файлы, "
                                    "и проверка не нашла бы их на месте"}
    from webapp import people as people_mod

    if people_mod.people_moving():
        return {"ok": False, "msg": "Сначала дождитесь конца сортировки по людям: она переносит файлы"}
    if verify_running(p.source):
        return {"ok": False, "msg": "Проверка уже идёт"}
    slot, script, args, _kind = VERIFY_TASKS[p.source]
    if p.source == "unlim":
        from webapp.clean_routes import CLEAN_BUSY, clean_running

        if clean_running():
            return {"ok": False, "msg": CLEAN_BUSY}
    if tm.any_alive(SLOT_DISK if p.source == "disk" else UNLIM_SLOT_PREFIX):
        return {"ok": False, "msg": "Сейчас собирается список файлов — проверьте файлы, когда он соберётся"}
    if not (paths.DB_FILE if p.source == "disk" else paths.UNLIM_DB_FILE).exists():
        return {"ok": False, "msg": "Проверять пока нечего: программа ещё ничего не скачала"}
    # Сортировку могли оборвать (погас свет, закрыли программу): без её последних переносов проверка
    # сочла бы файлы пропавшими
    replay_moves(paths.DB_FILE.parent)
    ok, msg = tm.start(slot, script, args)
    return {"ok": ok, "msg": "Проверяю скачанные файлы" if ok else msg}


@router.post("/api/verify/stop")
def api_verify_stop(p: VerifyPayload):
    """«Остановить проверку». Итог не сохраняется — проверку можно запустить заново."""
    if not verify_running(p.source):
        return {"ok": False, "msg": "Проверка сейчас не идёт"}
    ok, _msg = tm.stop(VERIFY_TASKS[p.source][0])
    return {"ok": ok, "msg": "Проверка остановлена" if ok else "Проверка уже закончилась"}


@router.post("/api/verify/requeue")
def api_verify_requeue(p: RequeuePayload):
    """«Скачать недостающие» (what=missing) и «Заменить повреждённые» (damaged): эти файлы из итога
    проверки — снова в очередь. Повреждённые копии не затираются, а уезжают в папку «_заменённые»
    внутри папки скачивания: вдруг это правка самого человека.

    Качать не начинает: это делает следующий запуск — «Скачать сейчас» в карточке проверки
    или кнопка на Главной.
    """
    if frozen := tm.frozen():
        return {"ok": False, "msg": frozen}
    if rescue_mod.rescue.is_running():
        raise HTTPException(409, "Сначала остановите скачивание — потом можно вернуть файлы в очередь")
    if tasks_mod.organize_moving():
        return {"ok": False, "msg": "Сначала дождитесь конца сортировки: она переносит файлы"}
    from webapp import people as people_mod

    if people_mod.people_moving():
        return {"ok": False, "msg": "Сначала дождитесь конца сортировки по людям: она переносит файлы"}
    if verify_running(p.source):
        return {"ok": False, "msg": "Дождитесь конца проверки"}
    if p.source == "unlim":
        from webapp.clean_routes import CLEAN_BUSY, clean_running

        if clean_running():
            return {"ok": False, "msg": CLEAN_BUSY}
    if tm.any_alive(SLOT_DISK if p.source == "disk" else UNLIM_SLOT_PREFIX):
        return {"ok": False, "msg": "Сейчас выполняется операция с этим источником — дождитесь её конца"}
    kinds = REQUEUE_KINDS[p.what]
    folder = config.get_config()["download_dir"]
    try:
        if p.source == "unlim":
            n, moved, kept = requeue_verify_problems(str(paths.UNLIM_DB_FILE), kinds, folder)
        elif paths.DB_FILE.exists():
            with State(str(paths.DB_FILE)) as st:
                n, moved, kept = st.requeue_verify_problems(kinds, folder)
        else:
            n = moved = kept = 0
    except sqlite3.Error as e:
        return {"ok": False, "msg": f"База занята ({e}) — попробуйте ещё раз через минуту"}
    log.info("проверка скачанного (%s, %s): вернул в очередь %d файлов, отложил %d, не отложил %d",
             p.source, p.what, n, moved, kept)
    locked = (f"Не получилось переложить {files_text(kept)}: {'он открыт' if kept == 1 else 'они открыты'} "
              f"в другой программе или нет прав. Закройте программу и нажмите кнопку ещё раз" if kept else "")
    if not n:
        return {"ok": False, "count": 0, "kept": kept,
                "msg": locked or "Возвращать нечего: эти файлы уже в очереди. Если сомневаетесь, "
                                 "проверьте файлы ещё раз"}
    msg = f"{files_text(n)} снова в очереди — нажмите «Скачать сейчас»"
    if moved:
        msg += f". Старые копии лежат в папке «{SET_ASIDE_DIRNAME}» внутри папки скачивания"
    if locked:
        msg += f". {locked}"
    return {"ok": True, "count": n, "moved": moved, "kept": kept, "msg": msg}
