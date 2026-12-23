"""Кнопки интерфейса: запуск и остановка, повторы, настройки, папки, «Забыть список».

Маршруты проверки скачанного, чистки Безлимита и сортировки вынесены в отдельные модули
(verify_routes, clean_routes, organize_routes) и реэкспортированы здесь для обратной совместимости.
"""

from __future__ import annotations

import logging
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from core.fs_helpers import pick_folder_dialog
from unlim_common import reset_failed_files
from utils import (
    CATEGORY_LABELS,
    DEFAULT_UNLIM_BATCH,
    IS_WINDOWS,
    LINKS_DIRNAME,
    PREVIEW_DIRNAME,
    encode_disk_folders,
    files_text,
    is_safe_download_dir,
    normalize_disk_folders,
    remote_parts,
    resolve_download_dir,
    to_disk_path,
    to_long_path,
)
from webapp import (
    access,
    autocheck,
    config,
    folders,
    paths,
    people as people_mod,
    rescue as rescue_mod,
)
from webapp.clean_routes import (  # noqa: F401 — реэкспорт для обратной совместимости
    CLEAN_BUSY,
    CLEAN_IDS_FILE,
    CLEAN_KIND,
    CLEAN_MAX_IDS,
    CleanPayload,
    api_unlim_clean_counts,
    api_unlim_clean_start,
    api_unlim_clean_stop,
    clean_running,
)
from webapp.db_predicates import connect_ro
from webapp.demo import demo_on
from webapp.local_disk import free_space
from webapp.organize_routes import (  # noqa: F401 — реэкспорт для обратной совместимости
    ORGANIZE_BUSY,
    OrganizePayload,
    _inside_program,
    is_safe_organize_path,
    organize,
    organize_stop,
)
from webapp.queue_db import (
    ignore_files,
    invalidate_db_stats_cache,
    list_problem_files,
    preview_db,
    reset_failed_disk_files,
    unignore_files,
)
from webapp.tasks import (
    SLOT_DISK,
    SLOT_LINKS,
    UNLIM_SLOT_PREFIX,
    organize_moving,
    stop_and_wait,
    tm,
)
from webapp.verify_routes import (  # noqa: F401 — реэкспорт для обратной совместимости
    REQUEUE_KINDS,
    VERIFY_BUSY,
    VERIFY_TASKS,
    RequeuePayload,
    VerifyPayload,
    api_verify_requeue,
    api_verify_start,
    api_verify_stop,
    verify_running,
)

log = logging.getLogger("webui")
router = APIRouter()

# Сколько ждать сеть, когда программа запустилась вместе с компьютером
NETWORK_WAIT_SEC = 180
NETWORK_STEP_SEC = 3

# Совместимость с тестами, подменяющими как webapp.rescue.rescue, так и webapp.control.rescue
_default_rescue = rescue_mod.rescue
rescue = _default_rescue


def _rescue():
    return rescue if rescue is not _default_rescue else rescue_mod.rescue


def _resp(t: tuple[bool, str]) -> dict:
    return {"ok": t[0], "msg": t[1]}


def busy_msg() -> str:
    """Почему сейчас нельзя качать: идёт проверка, чистка Безлимита или сортировка по людям."""
    if verify_running():
        return VERIFY_BUSY
    if clean_running():
        return CLEAN_BUSY
    if people_mod.people_moving():
        return "Сейчас идёт сортировка по людям (перенос файлов) — дождитесь её конца"
    return ""


def _start_blocked() -> str:
    """Почему сейчас нельзя начать скачивание («» — можно)."""
    return tm.frozen() or (ORGANIZE_BUSY if organize_moving() else busy_msg())


# ── Настройки: что и как качать ──


class SettingsPayload(BaseModel):
    sources: list[str] | None = None
    categories: list[str] | None = None
    all_categories: bool = False
    disk_folders: list[str] | None = None
    all_folders: bool = False
    gentle: bool | None = None
    previews: bool | None = None
    resume: bool | None = None
    auto_update: bool | None = None
    autocheck_hours: int | None = None
    portable: bool | None = None


@router.get("/api/settings")
def api_get_settings():
    return config.get_settings()


@router.post("/api/settings")
def api_set_settings(p: SettingsPayload):
    changes_what = (p.sources is not None or p.categories is not None or p.all_categories
                    or p.disk_folders is not None or p.all_folders)
    if changes_what and _rescue().is_running():
        raise HTTPException(409, "Сначала остановите скачивание — потом можно изменить, что качать")
    gentle_was = config.get_settings()["gentle"] if p.gentle is not None else None
    updates: dict[str, str] = {}
    folders_note = ""
    if p.all_folders:
        updates["BACKUP_DISK_FOLDERS"] = ""
        folders_note = "весь Диск"
    elif p.disk_folders is not None:
        try:
            selected_folders = normalize_disk_folders(p.disk_folders)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        if not selected_folders:
            raise HTTPException(400, "Отметьте хотя бы одну папку или выберите «Весь Диск»")
        updates["BACKUP_DISK_FOLDERS"] = encode_disk_folders(selected_folders)
        folders_note = f"{len(selected_folders)} папок"
    if p.sources is not None:
        sources = [s for s in config.SOURCES if s in p.sources]
        if not sources:
            raise HTTPException(400, "Выберите хотя бы одно: Диск или Безлимит")
        updates["BACKUP_SOURCES"] = ",".join(sources)
    if p.all_categories:
        updates["BACKUP_CATEGORIES"] = ""
    elif p.categories is not None:
        cats = [c for c in p.categories if c in CATEGORY_LABELS]
        if not cats:
            raise HTTPException(400, "Выберите хотя бы один тип файлов")
        updates["BACKUP_CATEGORIES"] = "" if set(cats) == set(CATEGORY_LABELS) else ",".join(cats)
    if p.gentle is not None:
        updates["GENTLE_MODE"] = "1" if p.gentle else "0"
    if p.previews is not None:
        updates["YADISK_PREVIEWS"] = "1" if p.previews else "0"
    if p.resume is not None:
        updates["BACKUP_RESUME_ON_START"] = "1" if p.resume else "0"
    if p.auto_update is not None:
        updates["BACKUP_AUTO_UPDATE"] = "1" if p.auto_update else "0"
    if p.autocheck_hours is not None:
        if p.autocheck_hours not in config.AUTOCHECK_HOURS:
            raise HTTPException(400, "Проверять новые файлы можно раз в 6, 12 или 24 часа")
        updates["BACKUP_AUTOCHECK_HOURS"] = str(p.autocheck_hours)
    portable_toggled = p.portable is not None
    if portable_toggled:
        config.set_portable(p.portable)
    config.ensure_env_file()
    if updates:
        config.env_set_many_verified(updates)
    # Имена папок в журнал не пишем: журнал уходит в отчёт для поддержки
    shown = [f"{k}={folders_note if k == 'BACKUP_DISK_FOLDERS' else v}" for k, v in updates.items()]
    log.info("настройки сохранены: %s", ", ".join(shown) or "без изменений")
    out = {"ok": True, "settings": config.get_settings()}
    if changes_what:
        _rescue().selection_changed(out["settings"])
    if p.autocheck_hours is not None:
        autocheck.auto.switched()
    # Число одновременных скачиваний задаётся при запуске: идущее скачивание
    # переключатель не меняет, и человек ждал бы, что интернет освободится сразу
    msgs: list[str] = []
    if p.gentle is not None and p.gentle != gentle_was and _rescue().is_running():
        msgs.append(f"{'Бережный' if p.gentle else 'Обычный'} режим заработает после перезапуска: "
                    f"нажмите на Главной «Остановить», а потом «Продолжить». Скачанное сохранится.")
    if portable_toggled:
        msgs.append(f"Портативный режим {'включён' if p.portable else 'выключен'}. "
                    f"Он заработает после перезапуска программы.")
    if msgs:
        out["msg"] = " ".join(msgs)
    return out


class DownloadDirPayload(BaseModel):
    download_dir: str


def _dir_locked() -> str:
    """Почему сейчас нельзя сменить папку (пусто — можно)."""
    if _rescue().is_running():
        # Раунды спасения качают в одну папку; смена посреди них расколола бы бэкап
        return "Сначала остановите скачивание — потом можно сменить папку"
    if tm.any_alive(SLOT_LINKS):
        return "Сначала остановите скачивание по ссылкам — потом можно сменить папку"
    if organize_moving():
        return ORGANIZE_BUSY
    if busy := busy_msg():
        return busy
    if tm.any_alive(SLOT_DISK) or tm.any_alive(UNLIM_SLOT_PREFIX):
        return "Сначала дождитесь конца текущей операции — потом можно сменить папку"
    return ""


# Окно выбора папки одно на всю программу: второе спряталось бы за первым
_pick_lock = threading.Lock()
# Выбрали диск целиком (E:\) — складывать файлы в его корень нельзя, заводим на нём папку
DRIVE_FOLDER_NAME = "Яндекс Диск"


@router.post("/api/config/pick_dir")
def api_pick_dir():
    """«Выбрать папку»: системное окно выбора на этом компьютере.

    Здесь ничего не сохраняется: путь возвращается в форму, и её кнопка проверяет его так же,
    как набранный руками (api_set_dir).
    """
    if locked := _dir_locked():
        raise HTTPException(409, locked)
    if not _pick_lock.acquire(blocking=False):
        raise HTTPException(409, "Окно выбора папки уже открыто — посмотрите, не спряталось ли оно за браузером")
    try:
        cfg = config.get_config()
        start = cfg["download_dir"] if cfg.get("download_dir_set") else ""
        res = pick_folder_dialog(start, "Папка для файлов с Яндекс.Диска")
    finally:
        _pick_lock.release()
    if not res.get("ok"):
        log.warning("окно выбора папки не открылось: %s", res.get("error"))
        raise HTTPException(503, "Не получилось открыть окно выбора папки — впишите путь в поле вручную")
    if not res.get("picked"):
        return {"ok": True, "picked": False}
    path = os.path.normpath(str(res["path"]))
    whole_drive = os.path.dirname(path) == path
    return {"ok": True, "picked": True, "whole_drive": whole_drive,
            "path": os.path.join(path, DRIVE_FOLDER_NAME) if whole_drive else path}


@router.post("/api/config/download_dir")
def api_set_dir(payload: DownloadDirPayload):
    d = (payload.download_dir or "").strip()
    if not d:
        raise HTTPException(400, "Пустой путь")
    if locked := _dir_locked():
        raise HTTPException(409, locked)
    resolved = resolve_download_dir(d, paths.PROJECT)
    ok, msg = is_safe_download_dir(resolved)
    if ok and _inside_program(resolved):
        ok, msg = False, "Это папка самой программы: файлы с Диска легли бы поверх её файлов. Выберите другую"
    if not ok:
        log.warning("папка отклонена: %r — %s", d, msg)
        raise HTTPException(400, msg)
    # Если папка находится внутри папки программы (например, downloads), сохраняем относительный путь,
    # чтобы при переносе папки на другой компьютер или внешний диск не фиксировалась буква диска.
    save_val = resolved
    try:
        resolved_p = Path(resolved).resolve()
        project_p = paths.PROJECT.resolve()
        if resolved_p == project_p / "downloads" or (project_p in resolved_p.parents and not _inside_program(resolved)):
            save_val = os.path.relpath(resolved, paths.PROJECT).replace("\\", "/")
    except (ValueError, OSError):
        save_val = resolved
    config.env_set_verified("DOWNLOAD_DIR", save_val)
    log.info("папка скачивания сохранена: %s (записано: %s)", resolved, save_val)
    return {"ok": True, "download_dir": resolved, "free_space": free_space(resolved, fresh=True)}


# ── «Режим спасения»: запуск, повторы, остановка ──


def rescue_workers(settings: dict) -> tuple[int, int]:
    """Бережный режим — вдвое меньше одновременных скачиваний."""
    return (2, DEFAULT_UNLIM_BATCH) if settings.get("gentle") else (4, DEFAULT_UNLIM_BATCH)


# Подписку оплатили, а Яндекс ещё не пустил программу (или не оплатили вовсе)
STILL_FULL = ("Диск всё ещё переполнен — Яндекс пока не пускает к нему программу. Если подписку "
              "только что продлили, подождите пару минут и нажмите снова.")


def _continue_after_subscription() -> dict:
    """Ветка Диска ждала подписки: ключ снова работает — Диск качается дальше."""
    access.invalidate_token_cache()
    tok = access.check_token(config.get_config()["token"])
    if not tok.get("ok"):
        if tok.get("overdraft"):
            return {"ok": False, "msg": STILL_FULL}
        return {"ok": False, "msg": tok.get("msg") or STILL_FULL}
    r = _rescue()
    if r.resume_access("disk"):
        return {"ok": True, "msg": "Яндекс снова пускает программу к Диску — продолжаю"}
    r.wait_finished(3)
    return api_rescue_start()


@router.post("/api/rescue/start")
def api_rescue_start():
    """Главная кнопка «Сохранить мои файлы»: всё по сохранённым настройкам."""
    st = config.get_settings()
    do_disk, do_unlim = "disk" in st["sources"], "unlim" in st["sources"]
    r = _rescue()
    if r.is_running():
        if r.waits_for("disk", "overdraft"):
            # Безлимит качается, Диск ждал подписки: «Я продлил подписку — продолжить»
            return _continue_after_subscription()
        return _resp(r.start())  # идёт — значит «попробовать отложенные сейчас»
    if blocked := _start_blocked():
        return {"ok": False, "msg": blocked}
    cfg = config.get_config()
    if do_disk and (r.waits_for("disk", "overdraft") or access.token_snapshot(cfg["token"]).get("overdraft")):
        access.invalidate_token_cache()
    src = access.preflight_sources(do_disk, do_unlim)
    if src["error"]:
        return {"ok": False, "msg": src["error"]}
    tok = src.get("token") if "token" in src else (
        access.check_token(cfg["token"]) if do_disk and not src.get("run_unlim") else {}
    )
    if do_disk and not src.get("run_unlim") and (tok or {}).get("overdraft"):
        # Качать нечего: Диск переполнен, а Безлимит не выбран или не подключён. Запуск только
        # собрал бы список и снова остановился на «переполнен»
        return {"ok": False, "msg": STILL_FULL}
    # Яндекс мог отвечать на проверку ключа полминуты. За это время в соседней вкладке успевали начать
    # сортировку, проверку файлов или чистку, и они портили друг другу файлы — смотрим ещё раз
    if blocked := _start_blocked():
        return {"ok": False, "msg": blocked}
    workers, batch = rescue_workers(st)
    ok, msg = r.start(workers=workers, batch=batch, do_disk=do_disk, do_unlim=do_unlim,
                      disk_categories=st["categories"], unlim_categories=st["categories"],
                      disk_folders=st["disk_folders"])
    if ok:
        config.set_resume_pending(True)
    return {"ok": ok, "msg": msg, "notes": src["notes"] if ok else []}


def wait_for_network() -> None:
    """Программа запустилась вместе с компьютером (лаунчер с --no-browser), а Wi-Fi ещё подключается:
    без ожидания первая же попытка не удалась бы и следующая была бы только через полчаса."""
    if os.environ.get("YADISK_NO_BROWSER") != "1":
        return
    deadline = time.monotonic() + NETWORK_WAIT_SEC
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("cloud-api.yandex.net", 443), timeout=5).close()
            return
        except OSError:
            time.sleep(NETWORK_STEP_SEC)


def _wants_resume(r) -> bool:
    return (os.environ.get("YADISK_DEMO") != "1" and not r.is_running()
            and config.resume_pending() and bool(config.get_settings()["resume"]))


def resume_after_restart() -> bool:
    """Программу закрыли посреди скачивания (окно, перезагрузка, пропал свет) — продолжаем сами,
    как просили в сообществе. Только если человек не нажимал «Остановить» и не выключил это
    в «Настройках». True — скачивание запущено."""
    r = _rescue()
    try:
        if not _wants_resume(r):
            return False
        wait_for_network()
        if not _wants_resume(r):  # пока ждали сеть, человек мог сам продолжить или передумать
            return False
        res = api_rescue_start()
        if res.get("ok"):
            log.info("продолжаю скачивание после перезапуска программы")
            print("  Скачивание шло, когда программу закрыли, — продолжаю его сам.")
            r.note("run", "Программу закрыли посреди скачивания — продолжаю с того же места")
            return True
        log.info("после перезапуска скачивание не продолжил: %s", res.get("msg"))
        r.note("warn", f"Не получилось продолжить скачивание после перезапуска: {res.get('msg')}")
        return False
    except Exception as e:  # noqa: BLE001 — фоновый поток запуска не должен падать молча
        log.exception("resume_after_restart")
        r.note("warn", f"Не получилось продолжить скачивание после перезапуска: {e}")
        return False


class RetryFailedPayload(BaseModel):
    source: str = Field(default="all", pattern="^(disk|unlim|all)$")


@router.post("/api/rescue/retry_failed")
def api_rescue_retry_failed(p: RetryFailedPayload):
    """«Повторить для N файлов»: упавшие — снова в очередь, и сразу качать."""
    frozen = tm.frozen()
    if frozen:
        return {"ok": False, "msg": frozen}
    if organize_moving():
        return {"ok": False, "msg": ORGANIZE_BUSY}
    if busy := busy_msg():
        return {"ok": False, "msg": busy}
    n = 0
    if p.source in ("disk", "all"):
        try:
            n += reset_failed_disk_files()
        except sqlite3.Error as e:
            return {"ok": False, "msg": f"База Диска занята: {e}"}
    if p.source in ("unlim", "all") and paths.UNLIM_DB_FILE.exists():
        try:
            n += reset_failed_files(str(paths.UNLIM_DB_FILE))
            invalidate_db_stats_cache(paths.UNLIM_DB_FILE)
        except sqlite3.Error as e:
            return {"ok": False, "msg": f"База Безлимита занята: {e}"}
    r = _rescue()
    if r.is_running():
        ok, msg = r.requeue_now(p.source)
        if ok is not None:
            return {"ok": ok, "msg": f"Вернул в очередь {files_text(n)}: {msg}" if ok else msg, "count": n}
        # Спасение уже заканчивало — даём ему закрыться и запускаем заново
        r.wait_finished(3)
    res = api_rescue_start()
    res["count"] = n
    if res.get("ok"):
        res["msg"] = f"Вернул в очередь {files_text(n)} и запустил скачивание"
    return res


@router.post("/api/rescue/retry_now")
def api_rescue_retry_now():
    """«Попробовать сейчас»: не ждать раунда, повторить отложенные файлы немедленно."""
    return _resp(_rescue().retry_now())


class RelistPayload(BaseModel):
    source: str = Field(default="all", pattern="^(disk|unlim|all)$")


@router.post("/api/rescue/relist")
def api_rescue_relist(p: RelistPayload):
    """«Обновить список» и «Проверить новые файлы» (all): собрать список заново, не дожидаясь
    шести часов — когда на Диск только что добавили файлы.

    Идёт спасение — пересобирает ветки этих источников; не идёт — запускает его по настройкам.
    """
    frozen = tm.frozen()
    if frozen:
        return {"ok": False, "msg": frozen}
    if organize_moving():
        return {"ok": False, "msg": ORGANIZE_BUSY}
    enabled = config.get_settings()["sources"]
    sources = [s for s in ("disk", "unlim") if s in enabled] if p.source == "all" else [p.source]
    if not sources or not set(sources) <= set(enabled):
        return {"ok": False, "msg": "Этот источник выключен в «Настройках» → «Что скачивать»"}
    if busy := busy_msg():
        return {"ok": False, "msg": busy}
    r = _rescue()
    results = [r.relist(s) for s in sources]
    if any(ok is None for ok, _ in results):
        r.wait_finished(3)
        return api_rescue_start()
    done = [msg for ok, msg in results if ok]
    return {"ok": bool(done), "msg": done[0] if done else results[0][1]}


@router.post("/api/start/stop")
def api_start_stop():
    # «Остановить» — воля человека: после перезапуска программа сама не продолжит
    config.set_resume_pending(False)
    return _resp(_rescue().stop())


# ── Что не скачалось, где лежат файлы ──


@router.get("/api/{source}/failed")
def api_problem_files(source: str, limit: int = 200, demo: str | None = None):
    if source not in ("disk", "unlim"):
        raise HTTPException(404, "Нет такого источника")
    if demo_on(demo):
        return {"items": [], "reasons": {}, "total": 0, "failed": 0, "gone": 0}
    limit = max(1, min(limit, 2000))
    if source == "disk":
        return list_problem_files(paths.DB_FILE, "files", "remote_path", limit)
    return list_problem_files(paths.UNLIM_DB_FILE, "unlim_files", "file_id", limit)


class IgnoreFilesPayload(BaseModel):
    paths: list[str] = Field(default_factory=list, max_length=500)
    mode: str = Field(default="paths", pattern="^(paths|gone|all_failed)$")


class UnignoreFilesPayload(BaseModel):
    paths: list[str] = Field(default_factory=list, max_length=500)
    all: bool = False


def _source_db_spec(source: str) -> tuple[Path, str, str]:
    if source == "disk":
        return paths.DB_FILE, "files", "remote_path"
    if source == "unlim":
        return paths.UNLIM_DB_FILE, "unlim_files", "file_id"
    raise HTTPException(404, "Нет такого источника")


@router.post("/api/{source}/ignore")
def api_ignore_files(source: str, p: IgnoreFilesPayload):
    """«Забыть файл»: помечает упавшие (или отложенные вне активного скачивания) файлы
    как забытые, чтобы программа перестала их качать и прогресс дошёл до 100%."""
    db_file, table, id_col = _source_db_spec(source)
    frozen = tm.frozen()
    if frozen:
        return {"ok": False, "msg": frozen}
    if busy := busy_msg():
        return {"ok": False, "msg": busy}
    if p.mode == "paths" and not p.paths:
        raise HTTPException(400, "Не выбран файл")
    r = _rescue()
    source_alive = tm.any_alive(SLOT_DISK) if source == "disk" else tm.any_alive(UNLIM_SLOT_PREFIX)
    # Отложенные файлы (pending) трогаем только вне запущенного скачивания, а failed — всегда
    allow_deferred = not r.is_running() and not source_alive
    try:
        n, blocked_def = ignore_files(
            db_file, table, id_col,
            file_paths=p.paths, mode=p.mode, allow_deferred=allow_deferred,
        )
    except sqlite3.Error as e:
        return {"ok": False, "msg": f"База данных занята: {e}"}
    if source == "disk" and n:
        folders.invalidate_folders_summary_cache()
    if not n and blocked_def:
        return {"ok": False, "msg": "Чтобы забыть файл, который ждёт Яндекса, сначала остановите скачивание"}
    if not n:
        return {"ok": True, "count": 0, "msg": "Нечего забывать — этот файл уже не в списке ошибок"}
    log.info("забыто файлов (%s, %s): %d", source, p.mode, n)
    if n == 1:
        msg = "Файл забыт — программа больше не будет его скачивать. Вернуть его можно во вкладке «Не выбраны»."
    else:
        msg = f"Забыто: {files_text(n)}. Программа больше не будет их скачивать; вернуть можно во вкладке «Не выбраны»."
    return {"ok": True, "count": n, "msg": msg}


@router.post("/api/{source}/unignore")
def api_unignore_files(source: str, p: UnignoreFilesPayload):
    """«Вернуть в очередь»: снимает пометку «забыт пользователем» и возвращает файл в очередь."""
    db_file, table, id_col = _source_db_spec(source)
    frozen = tm.frozen()
    if frozen:
        return {"ok": False, "msg": frozen}
    if busy := busy_msg():
        return {"ok": False, "msg": busy}
    if not p.all and not p.paths:
        raise HTTPException(400, "Не выбран файл")
    try:
        n = unignore_files(db_file, table, id_col, file_paths=p.paths, all_ignored=p.all)
    except sqlite3.Error as e:
        return {"ok": False, "msg": f"База данных занята: {e}"}
    if source == "disk" and n:
        folders.invalidate_folders_summary_cache()
    if not n:
        return {"ok": True, "count": 0, "msg": "Нечего возвращать — файл уже в очереди"}
    log.info("возвращено из забытых (%s): %d", source, n)
    r = _rescue()
    if r.is_running():
        ok, msg = r.requeue_now(source)
        if ok:
            return {"ok": True, "count": n, "msg": f"Вернул в очередь {files_text(n)}: {msg}"}
    if n == 1:
        msg = "Файл снова в очереди — скачается при следующем запуске."
    else:
        msg = f"Снова в очереди: {files_text(n)} — скачаются при следующем запуске."
    return {"ok": True, "count": n, "msg": msg}


@router.get("/api/disk/preview")
def disk_preview():
    return preview_db(paths.DB_FILE, "files", "remote_path")


@router.get("/api/unlim/preview")
def unlim_preview():
    return preview_db(paths.UNLIM_DB_FILE, "unlim_files", "file_id")


class OpenFolderPayload(BaseModel):
    which: str = "download"  # download | unlim | previews | links | disk_folder
    link_id: int | None = Field(None, ge=1, le=2 ** 63 - 1)  # для links: папка одной ссылки
    path: str | None = None  # для disk_folder: папка Диска, например disk:/Фото/2023


def _link_folder(base: Path, link_id: int) -> Path | None:
    """Папка ссылки — только из базы и только внутри папки скачивания."""
    if not paths.LINKS_DB_FILE.exists():
        return None
    c = None
    try:
        c = connect_ro(paths.LINKS_DB_FILE, timeout=5)
        row = c.execute("SELECT local_dir, kind FROM links WHERE id=?", (link_id,)).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        if c is not None:
            c.close()
    if not row or not row[0]:
        return None
    path = base.joinpath(*row[0].split("/"))
    if row[1] == "file":
        path = path.parent  # ссылка на один файл — открываем папку, где он лежит
    try:
        path.resolve().relative_to(base.resolve())
    except ValueError:
        return None
    return path


def _disk_folder_local(base: Path, remote: str) -> Path | None:
    """Папка Диска внутри папки скачивания — с теми же очищенными именами, что при скачивании."""
    parts = remote_parts(to_disk_path(remote.strip()))[1]
    if not parts:
        return None
    path = base.joinpath(*parts)
    try:
        path.resolve().relative_to(base.resolve())
    except ValueError:
        return None
    return path


@router.post("/api/open_folder")
def api_open_folder(p: OpenFolderPayload):
    """Открывает папку скачивания в проводнике. Только настроенную — никаких чужих путей."""
    base = Path(config.get_config()["download_dir"])
    sub = {"download": "", "unlim": "_unlim", "previews": PREVIEW_DIRNAME, "links": LINKS_DIRNAME,
           "disk_folder": ""}.get(p.which)
    if sub is None:
        raise HTTPException(400, "Неизвестная папка")
    path = base / sub if sub else base
    if p.which == "links" and p.link_id is not None:
        path = _link_folder(base, p.link_id) or path
    if p.which == "disk_folder":
        path = _disk_folder_local(base, p.path or "")
        if path is None:
            raise HTTPException(400, "Неизвестная папка")
        if not os.path.isdir(to_long_path(str(path))):
            return {"ok": False, "msg": "Этой папки нет в папке скачивания — возможно, её перенесли или удалили"}
    if not os.path.isdir(to_long_path(str(path))):
        return {"ok": False, "msg": "Папки пока нет — в ней ещё ничего не скачано"}
    try:
        if IS_WINDOWS:
            os.startfile(str(path))  # noqa: S606 — только папка из настроек
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "msg": f"Не получилось открыть папку: {e}. Путь: {path}"}
    return {"ok": True, "msg": "Открыл папку", "path": str(path)}


# ── Список файлов: забыть (собрать заново — /api/rescue/relist) ──


def safe_remove_db_files(base_file: Path) -> tuple[bool, str]:
    """Удаляет файл SQLite и связанные wal/shm файлы с ожиданием и обработкой блокировок."""
    deadline = time.monotonic() + 3.0
    while True:
        errors = []
        # Сначала журналы: оставшийся -wal без базы SQLite применил бы к новой пустой базе
        for suffix in ("-wal", "-shm", ""):
            f = Path(str(base_file) + suffix)
            if f.exists():
                try:
                    f.unlink()
                except OSError as e:
                    errors.append((f.name, e))
        if not errors:
            return True, "БД успешно очищена"
        if time.monotonic() >= deadline:
            err_details = "; ".join(f"{name}: {err}" for name, err in errors)
            return False, f"База данных заблокирована другим процессом ({err_details}). Попробуйте позже."
        time.sleep(0.3)


def _forget_list(db_file: Path, slots: str, whose: str) -> dict:
    """«Забыть список файлов»: останавливает всё, что пишет в базу источника, и удаляет её.

    Спасение у обоих источников одно, поэтому останавливается и второй — и об этом говорим прямо
    (stopped). Сами его не перезапускаем: вместе с ним сразу собрался бы и только что забытый список.
    """
    if frozen := tm.frozen():
        return {"ok": False, "msg": frozen}
    if busy := busy_msg():
        return {"ok": False, "msg": busy}
    config.set_resume_pending(False)
    r = _rescue()
    stopped = r.is_running()
    if stopped:
        r.stop()
    r.forget()
    stop_and_wait(tm.stop_matching(slots))
    ok, msg = safe_remove_db_files(db_file)
    invalidate_db_stats_cache(db_file)
    if ok:
        msg = (f"Список файлов {whose} забыт" + (", скачивание остановлено" if stopped else "")
               + ". Программа соберёт его заново, когда вы нажмёте на Главной «Сохранить мои файлы»")
    elif stopped:
        msg += " Скачивание остановлено — продолжить можно кнопкой на Главной."
    return {"ok": ok, "msg": msg, "stopped": stopped}


@router.post("/api/disk/clear")
def disk_clear():
    """«Забыть список файлов» Диска."""
    res = _forget_list(paths.DB_FILE, SLOT_DISK, "Диска")
    folders.invalidate_folders_summary_cache()
    return res


@router.post("/api/unlim/clear")
def unlim_clear():
    """«Забыть список файлов» Безлимита."""
    return _forget_list(paths.UNLIM_DB_FILE, UNLIM_SLOT_PREFIX, "Безлимита")
