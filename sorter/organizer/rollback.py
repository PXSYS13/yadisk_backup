"""Безопасный откат запуска сортировки с проверкой inode/SHA-256 и очисткой пустых папок."""

from __future__ import annotations

import errno
import logging
import os
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sorter.organizer.executor import (
    MovedCallback,
    MovedPairs,
    _atomic_copy_and_hash,
    copied_before_crash,
    moved_before_crash,
    remove_stale_parts,
)
from sorter.state import SorterState
from sorter.utils import (
    CancelledError,
    compute_sha256,
    is_fatal_storage_error,
    is_path_inside,
    is_symlink_or_junction,
    path_key,
    same_content,
    same_inode,
    to_long_path,
    validate_dir_safe,
)
from utils import replace_with_retry

log = logging.getLogger("photo_sorter.organizer.rollback")


@dataclass
class RollbackResult:
    """Подробный отчёт об откате запуска сортировки."""

    run_id: int
    status: str  # 'rolled_back' | 'partial'
    reverted: int = 0
    skipped_modified: int = 0
    already_missing: int = 0
    failed: int = 0
    removed_dirs: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "reverted": self.reverted,
            "skipped_modified": self.skipped_modified,
            "already_missing": self.already_missing,
            "failed": self.failed,
            "removed_dirs": self.removed_dirs,
            "warnings": list(self.warnings),
        }


class FolderGoneError(RuntimeError):
    """Папка пропала посреди отката: отсутствие файлов в ней ничего не значит."""


def _require_dir(folder: str) -> None:
    if not os.path.isdir(to_long_path(folder)):
        raise FolderGoneError(f"Папка недоступна (диск отключён?): {folder}")


def _restore_moved_file(
    dst_path: str,
    src_path: str,
    expected_sha256: str,
    *,
    stop_event: threading.Event | None = None,
) -> None:
    """Атомарно возвращает перемещённый файл из dst_path обратно в src_path."""
    src_parent = os.path.dirname(src_path)
    os.makedirs(to_long_path(src_parent), exist_ok=True)

    dst_lp = to_long_path(dst_path)
    src_lp = to_long_path(src_path)

    dst_dir_st = os.stat(to_long_path(os.path.dirname(dst_path)))
    src_dir_st = os.stat(to_long_path(src_parent))
    if dst_dir_st.st_dev == src_dir_st.st_dev:
        try:
            replace_with_retry(dst_lp, src_lp)
            return
        except OSError as exc:
            winerr = getattr(exc, "winerror", None)
            if exc.errno != errno.EXDEV and winerr != 17:
                raise

    # Межтомовое восстановление: копия через .part со сверкой SHA-256, затем удаление из целевой папки
    _atomic_copy_and_hash(dst_path, src_path, expected_sha256=expected_sha256, stop_event=stop_event)
    try:
        os.unlink(dst_lp)
    except FileNotFoundError:
        return
    except BaseException:
        if os.path.lexists(dst_lp):
            try:
                os.unlink(src_lp)
            except OSError as cleanup_exc:
                log.warning(
                    "Не удалось удалить восстановленную копию %s после сбоя удаления %s: %s",
                    src_path,
                    dst_path,
                    cleanup_exc,
                )
        raise


def _restore_mtime(state: SorterState, op: dict[str, Any], src_path: str) -> None:
    """Возвращает файлу дату изменения, которая была до переноса."""
    mtime_ns = int(op.get("src_mtime_ns") or 0)
    if not mtime_ns:  # запуск прошлой версии: дату помнит только прошлое сканирование
        media = state.get_media_by_path_key(path_key(src_path))
        if media is not None and int(media["size"]) == int(op.get("src_size") or 0):
            mtime_ns = int(media["mtime_ns"])
    if not mtime_ns:
        return
    try:
        os.utime(to_long_path(src_path), ns=(mtime_ns, mtime_ns))
    except (OSError, OverflowError, ValueError) as exc:
        log.debug("Не удалось вернуть дату %s: %s", src_path, exc)


def _interrupted_op(op: dict[str, Any]) -> dict[str, Any] | None:
    """Операция, на которой программа закрылась: файл уже в целевой папке, а в журнале она не выполнена."""
    if op["op_type"] == "hardlink":
        try:
            src_st = os.lstat(to_long_path(str(op["src_path"])))
            if same_inode(src_st, os.lstat(to_long_path(str(op["dst_path"])))):
                return op
        except OSError:
            return None
    sha = copied_before_crash(op)
    return {**op, "op_type": "copy", "src_sha256": sha} if sha else None


def _collect_parent_dirs(dst_path: str, target_dir: str, out_dirs: dict[str, str]) -> None:
    target_key = path_key(target_dir)
    cur = os.path.dirname(dst_path)
    while cur:
        cur_key = path_key(cur)
        if cur_key == target_key:
            break
        if not is_path_inside(cur, target_dir):
            break
        out_dirs.setdefault(cur_key, cur)
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        cur = parent


def _prune_empty_dirs(candidate_dirs: dict[str, str], target_dir: str) -> int:
    """Удаляет пустые подпапки снизу вверх строго внутри target_dir (без симлинков/junction)."""
    target_key = path_key(target_dir)
    ordered = sorted(
        candidate_dirs.values(),
        key=lambda p: (len(Path(p).parts), len(p)),
        reverse=True,
    )
    removed = 0
    for folder in ordered:
        if path_key(folder) == target_key or not is_path_inside(folder, target_dir):
            continue
        lp = to_long_path(folder)
        try:
            st = os.lstat(lp)
            if is_symlink_or_junction(folder, st) or not stat.S_ISDIR(st.st_mode):
                continue
            os.rmdir(lp)
            removed += 1
        except OSError:
            continue
    return removed


def rollback_sort_run(
    state: SorterState,
    run_id: int,
    *,
    stop_event: threading.Event | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    moved_cb: MovedCallback | None = None,
) -> RollbackResult:
    """Безопасно откатывает выполненные операции запуска в обратном порядке (id DESC).

    moved_cb получает порции пар (путь в целевой папке, прежний путь) возвращённых файлов.
    """
    run = state.get_sort_run(run_id)
    if run is None:
        raise ValueError(f"Запуск сортировки #{run_id} не найден")

    source_dir = validate_dir_safe(str(run["source_dir"]), label="исходная папка")
    target_dir = validate_dir_safe(str(run["target_dir"]), label="целевая папка")

    all_ops = state.list_run_operations(run_id)
    done_ops = [
        op
        for op in all_ops
        if op["status"] == "done"
        or (op["status"] in ("pending", "failed") and op["op_type"] == "move" and moved_before_crash(op))
    ]
    done_ops.reverse()  # Строго обратный порядок (id DESC)
    # Операции выполнялись по порядку, значит сбой застал первую из оставшихся
    first_pending = next((op for op in all_ops if op["status"] == "pending"), None)
    interrupted = _interrupted_op(first_pending) if first_pending is not None else None
    if interrupted is not None:
        done_ops.insert(0, interrupted)

    has_move_ops = str(run.get("effective_mode") or "") == "move" or any(
        str(op.get("op_type") or "") == "move" for op in done_ops
    )
    if not os.path.isdir(to_long_path(target_dir)):
        raise RuntimeError(f"Папка недоступна (диск отключён?): {target_dir}")
    if has_move_ops and not os.path.isdir(to_long_path(source_dir)):
        raise RuntimeError(f"Папка недоступна (диск отключён?): {source_dir}")

    reverted = 0
    skipped_modified = 0
    already_missing = 0
    failed = 0
    warnings: list[str] = []
    candidate_dirs: dict[str, str] = {}
    cancelled = False
    finalized = False

    total = len(done_ops)

    if first_pending is not None:
        remove_stale_parts(str(first_pending["dst_path"]), target_dir)
        _collect_parent_dirs(str(first_pending["dst_path"]), target_dir, candidate_dirs)
    last_move = next((op for op in done_ops if op["op_type"] == "move"), None)
    if last_move is not None:  # прошлый откат мог прерваться, возвращая этот файл
        remove_stale_parts(str(last_move["src_path"]), source_dir)

    moved = MovedPairs(moved_cb)
    if moved_cb is not None:
        # Прерванный откат мог не успеть сообщить о последних возвращённых файлах: повторяем
        for op in all_ops:
            if op["status"] == "rolled_back" and op["op_type"] == "move":
                if os.path.lexists(to_long_path(str(op["src_path"]))):
                    moved.add(str(op["dst_path"]), str(op["src_path"]))

    def _emit_progress(idx: int, dst_path: str) -> None:
        if progress_cb is None:
            return
        progress_cb(
            {
                "run_id": run_id,
                "processed": idx,
                "total": total,
                "done_ops": reverted,
                "skipped_ops": skipped_modified + already_missing,
                "failed_ops": failed,
                "reverted": reverted,
                "skipped_modified": skipped_modified,
                "failed": failed,
                "dst_path": dst_path,
            }
        )

    try:
        for idx, op in enumerate(done_ops, start=1):
            if stop_event is not None and stop_event.is_set():
                cancelled = True
                warnings.append("Откат остановлен пользователем до завершения")
                break

            op_id = int(op["id"])
            raw_op_type = str(op["op_type"])
            src_path = str(op["src_path"])
            dst_path = str(op["dst_path"])
            expected_sha = str(op.get("src_sha256") or "")
            expected_inode = str(op.get("dst_inode") or "")
            op_note = str(op.get("error") or "")

            # Обязательная проверка: не удаляем ничего вне целевой папки
            if not is_path_inside(dst_path, target_dir) or path_key(dst_path) == path_key(
                target_dir
            ):
                failed += 1
                warnings.append(f"Отказано в удалении файла вне целевой папки: {dst_path}")
                _emit_progress(idx, dst_path)
                continue

            _collect_parent_dirs(dst_path, target_dir, candidate_dirs)

            effective_type = (
                "copy"
                if raw_op_type == "hardlink" and op_note.startswith("fallback:copy")
                else raw_op_type
            )

            dst_lp = to_long_path(dst_path)
            src_lp = to_long_path(src_path)

            try:
                if effective_type == "hardlink":
                    try:
                        dst_st = os.lstat(dst_lp)
                    except FileNotFoundError:
                        _require_dir(target_dir)
                        already_missing += 1
                        state.update_operation_status(op_id, "rolled_back")
                        _emit_progress(idx, dst_path)
                        continue

                    if is_symlink_or_junction(dst_path, dst_st) or not stat.S_ISREG(dst_st.st_mode):
                        skipped_modified += 1
                        warnings.append(f"Пропущено при откате (не обычный файл): {dst_path}")
                        _emit_progress(idx, dst_path)
                        continue

                    if not is_path_inside(src_path, source_dir) or path_key(src_path) == path_key(
                        source_dir
                    ):
                        skipped_modified += 1
                        warnings.append(
                            f"Исходный путь вне исходной папки, жёсткая ссылка сохранена: {dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    try:
                        src_st = os.lstat(src_lp)
                    except FileNotFoundError:
                        skipped_modified += 1
                        warnings.append(
                            f"Исходный файл отсутствует, жёсткая ссылка сохранена для защиты данных: "
                            f"{dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    if is_symlink_or_junction(src_path, src_st) or not stat.S_ISREG(src_st.st_mode):
                        skipped_modified += 1
                        warnings.append(
                            f"Исходный путь не является обычным файлом, ссылка сохранена: {dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    if path_key(os.path.realpath(src_lp)) == path_key(os.path.realpath(dst_lp)):
                        skipped_modified += 1
                        warnings.append(
                            f"Исходный и целевой пути совпадают, удаление отменено для защиты данных: "
                            f"{dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    actual_dst_inode = f"{dst_st.st_dev}:{dst_st.st_ino}"
                    actual_src_inode = f"{src_st.st_dev}:{src_st.st_ino}"

                    if actual_dst_inode == actual_src_inode and (
                        src_st.st_nlink < 2 or dst_st.st_nlink < 2
                    ):
                        skipped_modified += 1
                        warnings.append(
                            f"Обнаружена единственная ссылка на файл (nlink < 2) — удаление отменено: "
                            f"{dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    inode_ok = (bool(expected_inode) and actual_dst_inode == expected_inode) or (
                        actual_dst_inode == actual_src_inode
                    )
                    if not inode_ok:
                        skipped_modified += 1
                        warnings.append(
                            f"Файл изменён или заменён пользователем после сортировки, сохранён: "
                            f"{dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    same_hardlink = (
                        actual_dst_inode == actual_src_inode
                        and src_st.st_nlink >= 2
                        and dst_st.st_nlink >= 2
                    )
                    # Связь разорвана (исходник пересохранили): удаляем, только если содержимое то же самое
                    if not same_hardlink and not same_content(src_path, dst_path, stop_event=stop_event):
                        skipped_modified += 1
                        warnings.append(
                            f"Файл или исходник изменён после сортировки, сохранён: {dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    os.unlink(dst_lp)
                    state.update_operation_status(op_id, "rolled_back")
                    reverted += 1

                elif effective_type == "copy":
                    try:
                        dst_st = os.lstat(dst_lp)
                    except FileNotFoundError:
                        _require_dir(target_dir)
                        already_missing += 1
                        state.update_operation_status(op_id, "rolled_back")
                        _emit_progress(idx, dst_path)
                        continue

                    if is_symlink_or_junction(dst_path, dst_st) or not stat.S_ISREG(dst_st.st_mode):
                        skipped_modified += 1
                        warnings.append(f"Пропущено при откате (не обычный файл): {dst_path}")
                        _emit_progress(idx, dst_path)
                        continue

                    if not expected_sha:
                        skipped_modified += 1
                        warnings.append(
                            f"Отсутствует эталонный SHA-256, копия сохранена для безопасности: "
                            f"{dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    # Проверяем, что оригинал в source_dir цел и совпадает по SHA-256 до удаления копии
                    if not is_path_inside(src_path, source_dir) or path_key(src_path) == path_key(
                        source_dir
                    ):
                        skipped_modified += 1
                        warnings.append(
                            f"Исходный путь вне исходной папки, копия сохранена для защиты данных: "
                            f"{dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    try:
                        src_st = os.lstat(src_lp)
                    except FileNotFoundError:
                        skipped_modified += 1
                        warnings.append(
                            f"Исходный файл отсутствует, единственная копия сохранена: {dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    if is_symlink_or_junction(src_path, src_st) or not stat.S_ISREG(src_st.st_mode):
                        skipped_modified += 1
                        warnings.append(
                            f"Исходный путь не является обычным файлом, копия сохранена: {dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    if path_key(os.path.realpath(src_lp)) == path_key(os.path.realpath(dst_lp)) or (
                        src_st.st_dev == dst_st.st_dev and src_st.st_ino == dst_st.st_ino
                    ):
                        skipped_modified += 1
                        warnings.append(
                            f"Исходник и копия указывают на один файл, удаление отменено: {dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    actual_sha = compute_sha256(dst_path, stop_event=stop_event)
                    if actual_sha != expected_sha:
                        skipped_modified += 1
                        warnings.append(
                            f"Скопированный файл изменён пользователем после сортировки и сохранён: "
                            f"{dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    src_actual_sha = compute_sha256(src_path, stop_event=stop_event)
                    if src_actual_sha != expected_sha:
                        skipped_modified += 1
                        warnings.append(
                            f"Исходный файл был изменён после сортировки, копия сохранена: {dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    os.unlink(dst_lp)
                    state.update_operation_status(op_id, "rolled_back")
                    reverted += 1

                elif effective_type == "move":
                    if not is_path_inside(src_path, source_dir) or path_key(src_path) == path_key(
                        source_dir
                    ):
                        failed += 1
                        warnings.append(
                            f"Отказано в возврате файла за пределы исходной папки: {src_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    try:
                        dst_st = os.lstat(dst_lp)
                    except FileNotFoundError:
                        _require_dir(target_dir)
                        if not os.path.lexists(src_lp):
                            failed += 1
                            warnings.append(
                                f"Перемещённый файл отсутствует в целевой папке и не найден в исходной: "
                                f"{dst_path}"
                            )
                        else:
                            already_missing += 1
                            state.update_operation_status(op_id, "rolled_back")
                            moved.add(dst_path, src_path)
                        _emit_progress(idx, dst_path)
                        continue

                    if is_symlink_or_junction(dst_path, dst_st) or not stat.S_ISREG(dst_st.st_mode):
                        skipped_modified += 1
                        warnings.append(f"Пропущено при откате (не обычный файл): {dst_path}")
                        _emit_progress(idx, dst_path)
                        continue

                    if not expected_sha:
                        skipped_modified += 1
                        warnings.append(
                            f"Отсутствует эталонный SHA-256, перемещённый файл оставлен на месте: "
                            f"{dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    actual_sha = compute_sha256(dst_path, stop_event=stop_event)
                    if actual_sha != expected_sha:
                        skipped_modified += 1
                        warnings.append(
                            f"Перемещённый файл изменён пользователем после сортировки, оставлен на месте: "
                            f"{dst_path}"
                        )
                        _emit_progress(idx, dst_path)
                        continue

                    if os.path.lexists(src_lp):
                        if not copied_before_crash(op):
                            skipped_modified += 1
                            warnings.append(
                                f"По исходному пути уже существует файл, возврат пропущен: {src_path}"
                            )
                            _emit_progress(idx, dst_path)
                            continue
                        os.unlink(dst_lp)  # прошлый откат уже вернул файл и прервался, осталась лишняя копия
                    else:
                        _restore_moved_file(dst_path, src_path, expected_sha, stop_event=stop_event)
                    _restore_mtime(state, op, src_path)
                    state.update_operation_status(op_id, "rolled_back")
                    moved.add(dst_path, src_path)
                    reverted += 1

                else:
                    failed += 1
                    warnings.append(f"Неизвестный тип операции при откате: {effective_type!r}")

            except CancelledError:
                cancelled = True
                warnings.append("Откат остановлен пользователем во время проверки файла")
                break
            except Exception as exc:  # noqa: BLE001
                if is_fatal_storage_error(exc) or isinstance(exc, FolderGoneError):
                    raise
                failed += 1
                msg = f"Ошибка отката {dst_path}: {exc}"
                log.warning(msg)
                warnings.append(msg)

            _emit_progress(idx, dst_path)

        lost_places = moved.flush()
        if lost_places:
            warnings.append(lost_places)
        removed_dirs = _prune_empty_dirs(candidate_dirs, target_dir)

        final_status = (
            "rolled_back"
            if (not cancelled and failed == 0 and skipped_modified == 0)
            else "partial"
        )
        state.refresh_sort_run_counts(run_id, status=final_status, finished=True)
        finalized = True

        return RollbackResult(
            run_id=run_id,
            status=final_status,
            reverted=reverted,
            skipped_modified=skipped_modified,
            already_missing=already_missing,
            failed=failed,
            removed_dirs=removed_dirs,
            warnings=warnings,
        )
    finally:
        if not finalized:
            moved.flush()
            try:
                state.refresh_sort_run_counts(run_id, status="partial", finished=True)
            except Exception as fin_exc:  # noqa: BLE001
                log.error(
                    "Не удалось перевести sort_run #%d в статус 'partial' после фатального сбоя отката: %s",
                    run_id,
                    fin_exc,
                )
