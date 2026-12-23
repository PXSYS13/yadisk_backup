"""Нативный роутер офлайн-сортировки фото и видео по людям (/api/people/*).

Подключается к единому FastAPI-приложению `yadisk_backup` и использует его защиту localhost/CSRF/CSP.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
import threading
from contextlib import suppress
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from utils import replace_with_retry
from webapp import (
    control as control_mod,
    db_predicates,
    rescue as rescue_mod,
    tasks as tasks_mod,
)
from webapp.tasks import check_not_frozen

log = logging.getLogger("webui.people")


class _PeopleRoute(APIRoute):
    """Повреждённая база — понятная фраза на любом адресе вместо ошибки 500."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request):
            try:
                return await handler(request)
            except sqlite3.DatabaseError as exc:
                if not is_damaged_db(exc):
                    raise
                raise HTTPException(status_code=503, detail=DB_DAMAGED_TEXT) from exc

        return guarded


router = APIRouter(prefix="/api/people", tags=["people"], route_class=_PeopleRoute)

PEOPLE_AVAILABLE: bool = True
PEOPLE_UNAVAILABLE_REASON: str = ""

try:
    import sorter.webapp.config as cfg_mod
    import sorter.webapp.manager as mgr_mod
    from sorter import paths
    from sorter.clustering import (
        ignore_person_action,
        list_person_faces_outlier_first,
        merge_persons_action,
        reject_age_pair_action,
        reject_face_action,
        rename_person_action,
        split_faces_action,
        undo_last_action,
        year_from_ts,
    )
    from sorter.clustering.studio import _UNSET as _STUDIO_UNSET
    from sorter.organizer import SortOptions, build_sort_plan
    from sorter.organizer.planner import confirm_hardlinks
    from sorter.state import SorterState
    from sorter.utils import (
        DB_DAMAGED_TEXT,
        is_damaged_db,
        is_path_inside,
        is_symlink_or_junction,
        path_key,
        to_long_path,
        validate_dir_safe,
    )

    manager: Any = mgr_mod.manager
except ImportError as _imp_exc:
    PEOPLE_AVAILABLE = False
    _missing = getattr(_imp_exc, "name", "") or str(_imp_exc)
    PEOPLE_UNAVAILABLE_REASON = (
        "Сортировка по людям недоступна на этой системе: не установлены дополнительные "
        f"библиотеки распознавания ({_missing}). Для этой вкладки нужна 64-битная ОС "
        "с поддержкой ONNX Runtime (Windows x64/ARM64, macOS 14+ на Apple Silicon, "
        "macOS 13+ на Intel, Linux glibc 2.28+). Бэкап Яндекс.Диска, Безлимит, "
        "публичные ссылки и загрузка работают полностью."
    )
    log.warning("Модуль сортировки по людям отключён (нет зависимости %s)", _missing)
    paths = None  # type: ignore[assignment]
    cfg_mod = None  # type: ignore[assignment]
    mgr_mod = None  # type: ignore[assignment]
    manager = None

_studio_lock = threading.RLock()


def _mgr() -> Any:
    """Текущий менеджер задач сортировки по людям (учитывает подмену webapp.people.manager в тестах)."""
    return manager if manager is not None else (mgr_mod.manager if mgr_mod is not None else None)


def _require_people() -> None:
    if not PEOPLE_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail=PEOPLE_UNAVAILABLE_REASON
            or "Сортировка по людям недоступна на этой системе (нет библиотек распознавания).",
        )


def _check_move_safe() -> None:
    """Перенос файлов несовместим с активным скачиванием, проверкой, чисткой или другой сортировкой."""
    if rescue_mod.rescue.is_running():
        raise HTTPException(
            status_code=409,
            detail="Сначала остановите скачивание: перенос файлов во время загрузки перепутает их",
        )
    if tasks_mod.organize_moving():
        raise HTTPException(
            status_code=409,
            detail="Сначала дождитесь конца сортировки по типам: она сейчас переносит файлы",
        )
    if control_mod.verify_running():
        raise HTTPException(
            status_code=409,
            detail="Сейчас идёт проверка скачанных файлов: дождитесь её конца перед переносом",
        )
    if control_mod.clean_running():
        raise HTTPException(
            status_code=409,
            detail="Сейчас идёт чистка Безлимита: дождитесь её конца перед переносом",
        )
    if any(
        tasks_mod.tm.any_alive(p)
        for p in (tasks_mod.SLOT_DISK, tasks_mod.UNLIM_SLOT_PREFIX, tasks_mod.SLOT_LINKS)
    ):
        raise HTTPException(
            status_code=409,
            detail="Сейчас выполняется скачивание или проверка: дождитесь их конца перед переносом",
        )


def people_moving() -> bool:
    """True, если сейчас идёт сортировка по людям (перенос/копирование) или откат сортировки."""
    if not PEOPLE_AVAILABLE:
        return False
    mgr = _mgr()
    if mgr is None:
        return False
    try:
        with mgr._lock:
            return bool(
                mgr._running
                and (mgr._task in ("sort", "rollback") or mgr._phase in ("sorting", "rollback"))
            )
    except AttributeError:
        st = mgr.status_dict()
        return bool(
            st.get("running")
            and (st.get("task") in ("sort", "rollback") or st.get("phase") in ("sorting", "rollback"))
        )


def _validate_person_name(raw_name: str | None) -> str:
    """Проверяет имя профиля до записи/слияния: без управляющих символов и сверхдлинных строк."""
    text = raw_name or ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise HTTPException(status_code=400, detail="Имя профиля содержит недопустимые символы")
    clean = text.strip()
    if len(clean) > 200:
        raise HTTPException(status_code=400, detail="Имя профиля слишком длинное (максимум 200 символов)")
    return clean


def _unavailable_status_dict() -> dict[str, Any]:
    return {
        "available": False,
        "unavailable_reason": PEOPLE_UNAVAILABLE_REASON
        or "Сортировка по людям недоступна на этой системе.",
        "running": False,
        "task": None,
        "phase": "idle",
        "message": "Сортировка по людям недоступна на этой системе",
        "error": None,
        "progress": {"done": 0, "total": 0, "percent": 0.0, "current_file": ""},
        "stats": {},
        "config": {},
        "model": {"ready": False, "providers": []},
        "events": [],
        "last_undo": None,
        "age_bridge_count": 0,
    }


class SettingsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_dir: str | None = None
    target_dir: str | None = None
    model_pack: str | None = None
    prefer_gpu: bool | None = None
    mode: str | None = None
    tree_layout: str | None = None
    include_child_age: bool | None = None
    group_policy: str | None = None
    no_faces_policy: str | None = None
    unnamed_policy: str | None = None
    skip_ignored: bool | None = None
    preserve_dates: bool | None = None


class FolderPickPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: Literal["source_dir", "target_dir"] = "source_dir"


class ScanStartPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_dir: str | None = None
    recluster: bool = True
    model_pack: str | None = None
    prefer_gpu: bool | None = None


class PersonPatchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    birth_year: int | None = None
    is_ignored: bool | None = None
    priority: int | None = None


class MergePersonsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_person_id: int
    source_person_id: int
    force: bool = False


class SplitFacesPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    face_ids: list[int] = Field(..., min_length=1)
    new_name: str = ""


class RejectFacePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rejected: bool = True


class AgeBridgeDecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_a_id: int
    person_b_id: int
    decision: Literal["merge", "reject"]
    merged_name: str | None = None
    birth_year: int | None = None


class PlanPreviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_dir: str | None = None
    target_dir: str | None = None
    mode: str | None = None
    tree_layout: str | None = None
    include_child_age: bool | None = None
    group_policy: str | None = None
    no_faces_policy: str | None = None
    unnamed_policy: str | None = None
    skip_ignored: bool | None = None
    preserve_dates: bool | None = None
    video_min_frames: int | None = None
    video_single_sharp_conf: float | None = None


class SortStartPayload(PlanPreviewPayload):
    model_config = ConfigDict(extra="forbid")

    allow_move: bool = False


class ResumeRunPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allow_move: bool = False


def _serialize_prototypes(raw_protos: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    by_pid: dict[int, list[dict[str, Any]]] = {}
    for pr in raw_protos:
        pid = int(pr["person_id"])
        by_pid.setdefault(pid, []).append(
            {
                "year_bucket": int(pr["year_bucket"]),
                "face_count": int(pr["face_count"]),
                "mean_est_age": pr.get("mean_est_age"),
            }
        )
    return by_pid


def _format_person_row(
    row: dict[str, Any], prototypes: list[dict[str, Any]]
) -> dict[str, Any]:
    out = dict(row)
    out["id"] = int(out["id"])
    out["is_named"] = bool(int(out.get("is_named", 0)))
    out["is_ignored"] = bool(int(out.get("is_ignored", 0)))
    out["priority"] = int(out.get("priority", 100))
    out["prototypes"] = list(prototypes)
    return out


def _get_formatted_person(state: SorterState, person_id: int) -> dict[str, Any] | None:
    if hasattr(state, "get_person_with_stats"):
        p = state.get_person_with_stats(person_id)
    else:
        p = next((row for row in state.list_persons(include_ignored=True) if int(row["id"]) == int(person_id)), None)
    if p is None:
        return None
    protos = _serialize_prototypes(state.list_prototypes(person_id=person_id)).get(
        int(person_id), []
    )
    return _format_person_row(p, protos)


def _serialize_face_row(face: dict[str, Any]) -> dict[str, Any]:
    out = dict(face)
    out.pop("embedding", None)
    out.pop("local_path", None)
    out["id"] = int(out["id"])
    out["media_id"] = int(out["media_id"])
    out["is_rejected"] = bool(int(out.get("is_rejected", 0)))
    yr = year_from_ts(out.get("shot_ts"))
    out["year"] = yr if yr > 0 else None
    return out


def _safe_cache_file(root_dir: Path, rel_path: str) -> Path | None:
    """Проверяет, что файл кеша — обычный не-симлинк/не-junction строго внутри root_dir."""
    rel = (rel_path or "").strip()
    if not rel or "\x00" in rel or os.path.isabs(rel):
        return None
    norm = rel.replace("\\", "/")
    if norm.startswith("/") or ":" in norm:
        return None
    parts = [part for part in norm.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None

    try:
        root_resolved = root_dir.resolve()
        if not root_resolved.is_dir():
            return None
        cur = root_resolved
        for seg in parts:
            cur = cur / seg
            st = os.lstat(to_long_path(str(cur)))
            if is_symlink_or_junction(cur, st):
                return None
        resolved = cur.resolve()
        if not is_path_inside(str(resolved), str(root_resolved)):
            return None
        if path_key(str(resolved)) == path_key(str(root_resolved)):
            return None
        final_st = os.lstat(to_long_path(str(resolved)))
        if is_symlink_or_junction(resolved, final_st) or not stat.S_ISREG(final_st.st_mode):
            return None
        return resolved
    except OSError:
        return None


def _clear_cache_dir_files(root_dir: Path) -> None:
    """Безопасно удаляет обычные файлы внутри каталога кеша без перехода по симлинкам/junction."""
    if not root_dir.is_dir():
        return
    root_resolved = root_dir.resolve()
    try:
        entries = list(os.scandir(root_resolved))
    except OSError as exc:
        log.warning("Не удалось прочитать каталог кеша %s: %s", root_resolved, exc)
        return
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
            if is_symlink_or_junction(entry.path, st):
                continue
            resolved = Path(entry.path).resolve()
            if not is_path_inside(str(resolved), str(root_resolved)):
                continue
            os.unlink(to_long_path(str(resolved)))
        except OSError as exc:
            log.debug("Не удалось удалить файл кеша %s: %s", entry.name, exc)


def _build_sort_options_from_payload(payload: PlanPreviewPayload) -> SortOptions:
    cfg = cfg_mod.get_config()
    merged: dict[str, Any] = dict(cfg)
    for key, val in payload.model_dump(exclude_none=True).items():
        merged[key] = val
    return SortOptions.from_dict(merged)


def _ensure_not_running_for_studio() -> None:
    _require_people()
    if _mgr().is_running():
        raise HTTPException(status_code=409, detail="Сначала остановите текущую операцию")


@router.get("/status")
def api_people_status():
    if not PEOPLE_AVAILABLE:
        return _unavailable_status_dict()
    return {"available": True, **_mgr().status_dict()}


@router.post("/settings")
def api_people_settings(payload: SettingsPayload):
    _require_people()
    updates = payload.model_dump(exclude_none=True)
    for field_name, label in (
        ("source_dir", "исходная папка"),
        ("target_dir", "целевая папка"),
    ):
        if field_name in updates:
            raw_dir = str(updates[field_name]).strip()
            if raw_dir:
                try:
                    clean_dir = validate_dir_safe(raw_dir, label=label)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                if os.path.isfile(to_long_path(clean_dir)):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Указанный путь является файлом, а не папкой: {clean_dir}",
                    )
                updates[field_name] = clean_dir
            else:
                updates[field_name] = ""
    try:
        saved = cfg_mod.save_config(updates)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "config": saved}


@router.post("/folder/pick")
def api_people_pick_folder(payload: FolderPickPayload | None = None):
    _require_people()
    if _mgr().is_running():
        raise HTTPException(status_code=409, detail="Сначала остановите текущую операцию")
    field = payload.field if payload is not None else "source_dir"
    label = "исходная папка" if field == "source_dir" else "целевая папка"
    cur = str(cfg_mod.get_config().get(field, "")).strip()
    safe_init = ""
    if cur:
        try:
            safe_init = validate_dir_safe(cur, label=label)
        except ValueError:
            safe_init = ""

    raw_pick = mgr_mod.pick_folder_dialog(safe_init)
    if isinstance(raw_pick, tuple):
        chosen, pick_err = raw_pick
    else:
        chosen, pick_err = raw_pick, None

    if pick_err:
        raise HTTPException(status_code=500, detail=str(pick_err))
    if not chosen:
        return {"picked": False, "path": cur}
    try:
        clean = validate_dir_safe(chosen, label=label)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    cfg_mod.save_config({field: clean})
    return {"picked": True, "path": clean}


@router.post("/scan/start")
def api_people_scan_start(payload: ScanStartPayload | None = None):
    _require_people()
    req = payload if payload is not None else ScanStartPayload()
    with _studio_lock:
        check_not_frozen()
        src = (req.source_dir or "").strip() or str(cfg_mod.get_config().get("source_dir", ""))
        try:
            _mgr().start_scan(
                src,
                recluster=req.recluster,
                model_pack=req.model_pack,
                prefer_gpu=req.prefer_gpu,
            )
        except mgr_mod.TaskBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/cluster/run")
def api_people_cluster_run():
    _require_people()
    with _studio_lock:
        check_not_frozen()
        try:
            _mgr().start_cluster()
        except mgr_mod.TaskBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/task/stop")
def api_people_task_stop():
    _require_people()
    return {"ok": True, "stopping": _mgr().stop()}


def _set_broken_db_aside() -> None:
    """Повреждённую базу не удаляем, а откладываем под свободным именем: в ней журнал сортировок."""
    db = Path(paths.DB_FILE)
    parts = ("-wal", "-shm", "")  # чужой -wal рядом с новой базой испортил бы и её, поэтому он первый
    n = 1
    while True:
        aside = db.with_name(f"{db.stem}.broken{n if n > 1 else ''}{db.suffix}")
        if not any(os.path.lexists(f"{aside}{part}") for part in parts):
            break
        n += 1
    renamed: list[str] = []
    try:
        for part in parts:
            if os.path.lexists(f"{db}{part}"):
                replace_with_retry(f"{db}{part}", f"{aside}{part}")
                renamed.append(part)
    except OSError:
        for part in renamed:  # базу держит другая программа: возвращаем её журнал на место
            with suppress(OSError):
                os.replace(f"{aside}{part}", f"{db}{part}")
        raise
    log.warning("Повреждённая база сортировки по людям отложена: %s", aside)


@router.post("/reset")
def api_people_reset():
    with _studio_lock:
        _ensure_not_running_for_studio()
        try:
            with SorterState(paths.DB_FILE) as state:
                state.clear_all()
        except sqlite3.DatabaseError as exc:
            if not is_damaged_db(exc):
                raise
            try:
                _set_broken_db_aside()
            except OSError as move_exc:
                raise HTTPException(
                    status_code=503,
                    detail="Повреждённую базу держит другая программа: закройте её и нажмите ещё раз",
                ) from move_exc
            with SorterState(paths.DB_FILE):
                pass
        _clear_cache_dir_files(paths.CROPS_DIR)
        _clear_cache_dir_files(paths.THUMBS_DIR)
        _mgr().forget_result()
        _mgr().add_event("info", "База индекса и кеш кропов очищены (исходные фото не затронуты)")
    return {"ok": True}


@router.get("/persons")
def api_people_list_persons(include_ignored: Annotated[bool, Query()] = True):
    if not PEOPLE_AVAILABLE or not paths.DB_FILE.exists():
        return {"items": []}
    with SorterState(paths.DB_FILE) as state:
        persons = state.list_persons(include_ignored=include_ignored)
        protos_by_pid = _serialize_prototypes(state.list_prototypes())
    items = [
        _format_person_row(p, protos_by_pid.get(int(p["id"]), []))
        for p in persons
    ]
    return {"items": items}


@router.get("/persons/{person_id}/faces")
def api_people_person_faces(person_id: int):
    _require_people()
    with SorterState(paths.DB_FILE) as state:
        person = _get_formatted_person(state, person_id)
        if person is None:
            raise HTTPException(status_code=404, detail=f"Профиль #{person_id} не найден")
        faces = list_person_faces_outlier_first(state, person_id)
    return {
        "person": person,
        "items": [_serialize_face_row(f) for f in faces],
    }


@router.patch("/persons/{person_id}")
def api_people_patch_person(person_id: int, payload: PersonPatchPayload):
    _ensure_not_running_for_studio()
    fields_set = payload.model_fields_set
    if "birth_year" in fields_set and payload.birth_year is not None:
        if payload.birth_year < 1850 or payload.birth_year > 2100:
            raise HTTPException(
                status_code=400,
                detail=f"Некорректный год рождения: {payload.birth_year}",
            )

    with _studio_lock:
        _ensure_not_running_for_studio()
        with SorterState(paths.DB_FILE) as state:
            person = state.get_person(person_id)
            if person is None:
                raise HTTPException(status_code=404, detail=f"Профиль #{person_id} не найден")

            merged_into: int | None = None
            active_pid = person_id

            if "name" in fields_set:
                clean_name = _validate_person_name(payload.name)
                existing_match: dict[str, Any] | None = None
                if clean_name:
                    target_key = clean_name.casefold()
                    for cand in state.list_persons(include_ignored=False):
                        if int(cand["id"]) == person_id:
                            continue
                        if int(cand.get("is_named", 0)) and (
                            str(cand.get("name") or "").strip().casefold() == target_key
                        ):
                            existing_match = cand
                            break

                if existing_match is not None:
                    existing_id = int(existing_match["id"])
                    try:
                        merge_persons_action(state, existing_id, person_id, force=False)
                    except ValueError as exc:
                        if "cannot_link" in str(exc).lower():
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    f"Нельзя автоматически объединить с профилем «{clean_name}»: "
                                    "профили встречались на одном фото или были разделены пользователем. "
                                    "Если это точно один человек, объедините их вручную с подтверждением."
                                ),
                            ) from exc
                        raise HTTPException(status_code=400, detail=str(exc)) from exc
                    merged_into = existing_id
                    active_pid = existing_id
                    if "birth_year" in fields_set and payload.birth_year is not None:
                        target_after = state.get_person(existing_id)
                        if target_after is not None and target_after.get("birth_year") is None:
                            rename_person_action(
                                state,
                                existing_id,
                                str(target_after.get("name") or clean_name),
                                birth_year=payload.birth_year,
                            )
                else:
                    try:
                        rename_person_action(
                            state,
                            person_id,
                            clean_name,
                            birth_year=(
                                payload.birth_year
                                if "birth_year" in fields_set
                                else _STUDIO_UNSET
                            ),
                        )
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail=str(exc)) from exc
            elif "birth_year" in fields_set:
                try:
                    rename_person_action(
                        state,
                        person_id,
                        str(person.get("name") or ""),
                        birth_year=payload.birth_year,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

            if "is_ignored" in fields_set and payload.is_ignored is not None:
                try:
                    ignore_person_action(state, active_pid, ignored=bool(payload.is_ignored))
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

            if "priority" in fields_set and payload.priority is not None:
                state.update_person(active_pid, priority=int(payload.priority))

            updated = _get_formatted_person(state, active_pid)
        _mgr().invalidate_age_bridge_cache()
    return {"ok": True, "person": updated, "merged_into": merged_into}


@router.post("/persons/merge")
def api_people_merge_persons(payload: MergePersonsPayload):
    _ensure_not_running_for_studio()
    if payload.target_person_id == payload.source_person_id:
        raise HTTPException(status_code=400, detail="Нельзя объединить профиль с самим собой")
    with _studio_lock:
        _ensure_not_running_for_studio()
        with SorterState(paths.DB_FILE) as state:
            if (
                state.get_person(payload.target_person_id) is None
                or state.get_person(payload.source_person_id) is None
            ):
                raise HTTPException(status_code=404, detail="Один из выбранных профилей не найден")
            try:
                res = merge_persons_action(
                    state,
                    payload.target_person_id,
                    payload.source_person_id,
                    force=payload.force,
                )
            except ValueError as exc:
                if "cannot_link" in str(exc).lower():
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            person = _get_formatted_person(state, payload.target_person_id)
        _mgr().invalidate_age_bridge_cache()
    return {
        "ok": True,
        "person": person,
        "reassigned": int(res["reassigned_faces"]),
    }


@router.post("/persons/split")
def api_people_split_persons(payload: SplitFacesPayload):
    _ensure_not_running_for_studio()
    clean_name = _validate_person_name(payload.new_name)
    with _studio_lock:
        _ensure_not_running_for_studio()
        with SorterState(paths.DB_FILE) as state:
            try:
                res = split_faces_action(state, payload.face_ids, new_name=clean_name)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            new_pid = int(res["person"]["id"])
            new_person = _get_formatted_person(state, new_pid)
        _mgr().invalidate_age_bridge_cache()
    return {"ok": True, "new_person": new_person}


@router.post("/faces/{face_id}/reject")
def api_people_reject_face(face_id: int, payload: RejectFacePayload | None = None):
    _ensure_not_running_for_studio()
    rejected = payload.rejected if payload is not None else True
    with _studio_lock:
        _ensure_not_running_for_studio()
        with SorterState(paths.DB_FILE) as state:
            if state.get_face(face_id) is None:
                raise HTTPException(status_code=404, detail=f"Лицо #{face_id} не найдено")
            try:
                reject_face_action(state, face_id, rejected=rejected)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        _mgr().invalidate_age_bridge_cache()
    return {"ok": True}


@router.get("/age-bridges")
def api_people_age_bridges(top_k: Annotated[int, Query(ge=1, le=200)] = 25):
    if not PEOPLE_AVAILABLE or not paths.DB_FILE.exists():
        return {"items": []}
    with SorterState(paths.DB_FILE) as state:
        candidates = _mgr().age_bridges(state)[:top_k]
    return {"items": [c.to_dict() for c in candidates]}


@router.post("/age-bridges/decision")
def api_people_age_bridge_decision(payload: AgeBridgeDecisionPayload):
    _ensure_not_running_for_studio()
    if payload.person_a_id == payload.person_b_id:
        raise HTTPException(status_code=400, detail="Указан один и тот же профиль")

    fields_set = payload.model_fields_set
    # Валидируем birth_year и merged_name ДО merge_persons_action, чтобы некорректный ввод не оставил частичный merge
    if "birth_year" in fields_set and payload.birth_year is not None:
        if not (1850 <= payload.birth_year <= 2100):
            raise HTTPException(
                status_code=400,
                detail=f"Некорректный год рождения: {payload.birth_year} (допустимо 1850–2100)",
            )
    merged_name = (
        _validate_person_name(payload.merged_name)
        if "merged_name" in fields_set and payload.merged_name is not None
        else ""
    )

    with _studio_lock:
        _ensure_not_running_for_studio()
        with SorterState(paths.DB_FILE) as state:
            persons_map = {int(p["id"]): p for p in state.list_persons(include_ignored=True)}
            p_a = persons_map.get(payload.person_a_id)
            p_b = persons_map.get(payload.person_b_id)
            if p_a is None or p_b is None:
                raise HTTPException(status_code=404, detail="Один из выбранных профилей не найден")

            if payload.decision == "reject":
                try:
                    reject_age_pair_action(state, payload.person_a_id, payload.person_b_id)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                _mgr().invalidate_age_bridge_cache()
                return {"ok": True, "decision": "reject"}

            a_named = bool(int(p_a.get("is_named", 0))) and bool(str(p_a.get("name") or "").strip())
            b_named = bool(int(p_b.get("is_named", 0))) and bool(str(p_b.get("name") or "").strip())
            if b_named and not a_named:
                target_id, source_id = payload.person_b_id, payload.person_a_id
            elif a_named and not b_named:
                target_id, source_id = payload.person_a_id, payload.person_b_id
            elif int(p_b.get("face_count", 0)) > int(p_a.get("face_count", 0)):
                target_id, source_id = payload.person_b_id, payload.person_a_id
            else:
                target_id, source_id = payload.person_a_id, payload.person_b_id

            has_birth_year = "birth_year" in fields_set
            try:
                res = merge_persons_action(
                    state,
                    target_id,
                    source_id,
                    force=False,
                    merged_name=merged_name if merged_name else _STUDIO_UNSET,
                    merged_birth_year=payload.birth_year if has_birth_year else _STUDIO_UNSET,
                )
            except ValueError as exc:
                if "cannot_link" in str(exc).lower():
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            final_person = _get_formatted_person(state, target_id)
        _mgr().invalidate_age_bridge_cache()
    return {
        "ok": True,
        "decision": "merge",
        "person": final_person,
        "reassigned": int(res["reassigned_faces"]),
    }


@router.post("/studio/undo")
def api_people_studio_undo():
    _ensure_not_running_for_studio()
    with _studio_lock:
        _ensure_not_running_for_studio()
        with SorterState(paths.DB_FILE) as state:
            undone = undo_last_action(state)
        _mgr().invalidate_age_bridge_cache()
    return {"ok": True, "undone": undone}


def _read_people_rel_path(sql: str, row_id: int) -> str | None:
    """Читает относительный путь кеш-файла из БД людей в read-only режиме без лишней инициализации."""
    if not paths.DB_FILE.exists():
        return None
    conn = None
    try:
        conn = db_predicates.connect_ro(paths.DB_FILE, timeout=5)
        row = conn.execute(sql, (row_id,)).fetchone()
        return str(row[0] or "") if row is not None else None
    except sqlite3.Error as exc:
        if is_damaged_db(exc):
            raise
        raise HTTPException(status_code=503, detail="База сортировки по людям временно занята") from exc
    finally:
        if conn is not None:
            conn.close()


@router.get("/faces/{face_id}/crop")
def api_people_face_crop(face_id: int):
    _require_people()
    rel_path = _read_people_rel_path("SELECT crop_rel_path FROM faces WHERE id = ?", face_id)
    if rel_path is None:
        raise HTTPException(status_code=404, detail="Кроп лица не найден")
    resolved = _safe_cache_file(paths.CROPS_DIR, rel_path)
    if resolved is None:
        raise HTTPException(status_code=404, detail="Файл кропа недоступен")
    return FileResponse(
        to_long_path(os.fspath(resolved)),
        media_type="image/jpeg",
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/media/{media_id}/thumb")
def api_people_media_thumb(media_id: int):
    _require_people()
    rel_path = _read_people_rel_path("SELECT thumb_rel_path FROM media_files WHERE id = ?", media_id)
    if rel_path is None:
        raise HTTPException(status_code=404, detail="Превью медиафайла не найдено")
    resolved = _safe_cache_file(paths.THUMBS_DIR, rel_path)
    if resolved is None:
        raise HTTPException(status_code=404, detail="Файл превью недоступен")
    return FileResponse(
        to_long_path(os.fspath(resolved)),
        media_type="image/jpeg",
        headers={"Cache-Control": "private, no-cache"},
    )


@router.post("/plan/preview")
def api_people_plan_preview(payload: PlanPreviewPayload | None = None):
    _require_people()
    req = payload if payload is not None else PlanPreviewPayload()
    try:
        options = _build_sort_options_from_payload(req)
        with SorterState(paths.DB_FILE) as state:
            plan = build_sort_plan(state, options)
        confirm_hardlinks(plan)  # место на диске в предпросмотре — такое, какое понадобится на деле
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    summary = plan.to_summary_dict()
    summary["sample_ops"] = [op.to_dict() for op in plan.ops[:80]]
    return summary


@router.post("/sort/start")
def api_people_sort_start(payload: SortStartPayload | None = None):
    _require_people()
    req = payload if payload is not None else SortStartPayload()
    with _studio_lock:
        check_not_frozen()
        if req.allow_move:
            _check_move_safe()
        try:
            options = _build_sort_options_from_payload(req)
            _mgr().start_sort(
                options,
                allow_move=req.allow_move,
                before_start=_check_move_safe if req.allow_move else None,
            )
        except mgr_mod.TaskBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/runs")
def api_people_list_runs():
    if not PEOPLE_AVAILABLE or not paths.DB_FILE.exists():
        return {"items": []}
    with SorterState(paths.DB_FILE) as state:
        _mgr().reconcile_stale_runs(state)
        items = state.list_sort_runs(limit=30)
    return {"items": items}


@router.post("/runs/{run_id}/resume")
def api_people_resume_run(run_id: int, payload: ResumeRunPayload | None = None):
    _require_people()
    req = payload if payload is not None else ResumeRunPayload()
    with _studio_lock:
        check_not_frozen()
        if req.allow_move:
            _check_move_safe()
        try:
            _mgr().start_resume(
                run_id,
                allow_move=req.allow_move,
                before_start=_check_move_safe if req.allow_move else None,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except mgr_mod.TaskBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/runs/{run_id}/rollback")
def api_people_rollback_run(run_id: int):
    _require_people()
    with _studio_lock:
        check_not_frozen()
        _check_move_safe()
        try:
            _mgr().start_rollback(run_id, before_start=_check_move_safe)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except mgr_mod.TaskBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}
