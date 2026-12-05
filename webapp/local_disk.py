"""Локальный диск: свободное место, файловая система, размер папки скачивания.

Всё здесь дёргается из /api/status раз в 1,5 с, поэтому дорогое кешируется.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path

import utils

# Сохраняем атрибут для тестов, подменяющих webapp.local_disk.filesystem_type напрямую
_default_filesystem_type = utils.filesystem_type
filesystem_type = _default_filesystem_type

# Меньше этого свободного места — «закончилось место», больше — значит, папка недоступна
LOW_FREE_BYTES = 1024 ** 3

_FREE_SPACE_TTL = 3.0
_free_space_cache: dict[str, tuple[float, dict]] = {}
_free_space_lock = threading.Lock()


def free_space(path: str, *, fresh: bool = False) -> dict | None:
    """Свободное место на диске папки скачивания (или ближайшего существующего предка).

    fs — файловая система тома; fat — на него не записать файл больше 4 ГБ.
    """
    now = time.monotonic()
    if not fresh:
        with _free_space_lock:
            hit = _free_space_cache.get(path)
        if hit and now - hit[0] < _FREE_SPACE_TTL:
            return dict(hit[1])
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        usage = shutil.disk_usage(p)
    except OSError:
        with _free_space_lock:
            _free_space_cache.pop(path, None)
        return None
    fs = _fs_type_cached(str(p))
    out = {"free": usage.free, "total": usage.total, "path": str(p), "fs": fs, "fat": utils.is_fat_filesystem(fs)}
    with _free_space_lock:
        _free_space_cache[path] = (time.monotonic(), out)
    return dict(out)


# Файловую систему спрашиваем не на каждый опрос статуса: она меняется, только если сменили папку
_FS_CACHE_SEC = 300
_fs_cache: dict[str, tuple[float, str | None]] = {}
_fs_cache_lock = threading.Lock()


def _fs_type_cached(path: str) -> str | None:
    now = time.monotonic()
    with _fs_cache_lock:
        hit = _fs_cache.get(path)
    if hit and now - hit[0] < _FS_CACHE_SEC:
        return hit[1]
    fs_fn = filesystem_type if filesystem_type is not _default_filesystem_type else utils.filesystem_type
    fs = fs_fn(path)
    with _fs_cache_lock:
        _fs_cache[path] = (now, fs)
    return fs


# Кэш для тяжёлых операций (polling /api/status каждые 1.5 сек)
_local_size_cache: dict[object, dict] = {}
_local_size_refreshing: set[object] = set()
_local_size_inflight: dict[object, threading.Event] = {}
_local_size_lock = threading.Lock()


def clear_size_cache() -> None:
    """Сбрасывает кеши размера папки, свободного места и типа ФС."""
    with _local_size_lock:
        _local_size_cache.clear()
        _local_size_refreshing.clear()
    with _free_space_lock:
        _free_space_cache.clear()
    with _fs_cache_lock:
        _fs_cache.clear()
# 60 сек, а не 10: обход папки — это диск, а по нему в это же время идёт
# скачивание. /api/status опрашивается каждые 1.5 сек, так что дёшево тут важно.
_LOCAL_SIZE_TTL = 60  # секунд
_LOCAL_SIZE_MAX_PATHS = 8
_LOCAL_SIZE_WALK_BUDGET = 2.0  # макс секунд на обход
# В _unlim десятки тысяч фото лежат в одной папке — время проверяем и внутри неё
_WALK_CLOCK_EVERY = 2000  # записей папки


def _walk_size(
    path: str,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
    exclude_names: tuple[str, ...] = (),
) -> tuple[int, int, bool]:
    """(файлов, байт, не успели до deadline по clock) — обход через os.scandir.

    DirEntry.stat() на Windows берёт размер из самого листинга папки, без отдельного
    обращения к диску за каждым файлом, как было с os.walk + os.path.getsize. Ссылки
    на папки не разворачиваем: так обход не уйдёт за пределы папки и не зациклится.
    """
    files = size = seen = 0
    exclude = set(exclude_names) if exclude_names else None
    stack: list[tuple[str, bool]] = [(path, True)]
    while stack:
        if clock() > deadline:
            return files, size, True
        cur, is_root = stack.pop()
        try:
            with os.scandir(utils.to_long_path(cur)) as entries:
                for entry in entries:
                    seen += 1
                    if not seen % _WALK_CLOCK_EVERY and clock() > deadline:
                        return files, size, True
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if utils.is_symlink_or_junction(entry.path, st=st):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if is_root and exclude and entry.name in exclude:
                                continue
                            stack.append((entry.path, False))
                        elif entry.is_file(follow_symlinks=False):
                            size += st.st_size
                            files += 1
                    except OSError:
                        pass  # файл удалили или переименовали прямо во время обхода
        except OSError:
            pass  # папку не открыть (нет прав) — считаем остальное
    return files, size, False


def _run_walk_size(path: str, exclude_names: tuple[str, ...]) -> dict:
    deadline = time.monotonic() + _LOCAL_SIZE_WALK_BUDGET
    if exclude_names:
        try:
            n, b, partial = _walk_size(path, deadline, exclude_names=exclude_names)
        except TypeError:
            n, b, partial = _walk_size(path, deadline)
    else:
        n, b, partial = _walk_size(path, deadline)
    return {"files": n, "bytes": b, "partial": partial}


def _store_local_size(cache_key: object, data: dict) -> None:
    now = time.monotonic()
    with _local_size_lock:
        if len(_local_size_cache) >= _LOCAL_SIZE_MAX_PATHS and cache_key not in _local_size_cache:
            oldest = min(_local_size_cache.items(), key=lambda x: x[1]["at"])[0]
            _local_size_cache.pop(oldest, None)
        _local_size_cache[cache_key] = {"at": now, "data": data}


def local_size(path: str, *, exclude_names: tuple[str, ...] = (), sync: bool = True) -> dict:
    r"""Размер папки с TTL-кэшем, лимитом времени обхода и фоновым обновлением (sync=False).

    partial=True — за _LOCAL_SIZE_WALK_BUDGET обход не успел (большая папка, медленный
    диск): в папке больше, чем files/bytes, и интерфейс пишет «больше X».
    Защита от корня диска (C:\) — не обходим, иначе зависнет на десятках ГБ.
    """
    if not os.path.isdir(utils.to_long_path(path)):
        return {"files": 0, "bytes": 0, "partial": False}

    abs_path = os.path.abspath(utils._strip_long_prefix(path))
    if abs_path == "/" or (len(abs_path) <= 3 and abs_path.endswith(":\\")):
        return {"files": 0, "bytes": 0, "partial": False, "skipped": "корень диска"}

    cache_key: object = (path, tuple(exclude_names)) if exclude_names else path
    while True:
        now = time.monotonic()
        start_bg = False
        wait_evt: threading.Event | None = None
        own_evt: threading.Event | None = None
        stale_data: dict | None = None
        with _local_size_lock:
            cached = _local_size_cache.get(cache_key)
            if cached and (now - cached["at"] < _LOCAL_SIZE_TTL):
                return cached["data"]
            if cached and not sync:
                if cache_key not in _local_size_refreshing:
                    _local_size_refreshing.add(cache_key)
                    start_bg = True
                stale_data = cached["data"]
            else:
                wait_evt = _local_size_inflight.get(cache_key)
                if wait_evt is None:
                    own_evt = threading.Event()
                    _local_size_inflight[cache_key] = own_evt

        if stale_data is not None:
            if start_bg:
                def _bg_refresh() -> None:
                    try:
                        if os.path.isdir(utils.to_long_path(path)):
                            _store_local_size(cache_key, _run_walk_size(path, exclude_names))
                    finally:
                        with _local_size_lock:
                            _local_size_refreshing.discard(cache_key)

                try:
                    threading.Thread(target=_bg_refresh, daemon=True, name="local-size-refresh").start()
                except RuntimeError:
                    with _local_size_lock:
                        _local_size_refreshing.discard(cache_key)
            return stale_data

        if wait_evt is not None:
            wait_evt.wait(timeout=_LOCAL_SIZE_WALK_BUDGET + 1.0)
            continue

        try:
            data = _run_walk_size(path, exclude_names)
            _store_local_size(cache_key, data)
            return data
        finally:
            if own_evt is not None:
                with _local_size_lock:
                    if _local_size_inflight.get(cache_key) is own_evt:
                        _local_size_inflight.pop(cache_key, None)
                own_evt.set()
