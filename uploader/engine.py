"""Движок сканирования папки и параллельной загрузки фото и видео в /photounlim.

Принципы работы:
- Исходная папка на компьютере открывается строго на чтение — файлы никогда не удаляются и не меняются.
- NTFS-junction и симлинки не обходятся, чтобы исключить выход за пределы выбранной папки и зацикливание.
- Дедупликация тройная: локальные дубли (size+md5 с координацией in-flight), индекс /photounlim и HTTP 409 code 72.
- При 429 / SmartCaptcha все воркеры уходят в общую паузу без сжигания попыток файла.
- Quota Guard проверяет storage_type='photounlim' и контролирует, что обычное место Диска не расходуется.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from uploader.cookies import (
    AuthExpiredError,
    CaptchaError,
    CookiesFormatError,
    RateLimitError,
    UnlimApiError,
    YandexUnavailableError,
    get_sk_uid,
    make_session,
)
from uploader.media import (
    classify_local_file,
    extract_shot_time,
    is_service_file,
    should_skip_dir,
)
from uploader.quota_guard import (
    PaidSpaceUsedError,
    QuotaGuard,
    QuotaGuardError,
    QuotaSnapshot,
    fetch_quota_snapshot,
)
from uploader.remote_index import sync_remote_index
from uploader.state import (
    ACCOUNT_KEY,
    MAX_ATTEMPTS,
    QUOTA_STOP_KEY,
    UNLIM_BYTES_KEY,
    UploadRow,
    UploadState,
    last_cleanup_at,
)
from uploader.stoppable_http import make_stoppable
from uploader.transport_base import UploadTransport
from uploader.transport_web import SessionContext, WebModelsTransport
from uploader.utils import (
    DEFAULT_CHUNK_MB,
    DEFAULT_WORKERS,
    EXIT_AUTH,
    EXIT_INTERRUPTED,
    EXIT_LOCAL_IO,
    EXIT_OK,
    EXIT_OUTAGE,
    EXIT_PARTIAL,
    EXIT_QUOTA_DRIFT,
    MAX_WORKERS,
    CancelledError,
    compute_hashes_with_size,
    files_text,
    human_bytes,
    is_damaged_db,
    is_path_inside,
    is_sqlite_disk_error,
    keep_awake,
    path_key,
    project_root_dir,
    redact_urls,
    strip_long_prefix,
    to_long_path,
)
from utils import is_symlink_or_junction

log = logging.getLogger("unlim_uploader")

REMOTE_INDEX_TTL_SEC = 6 * 3600
SHRUNK_LIST_AGE_SEC = 600.0  # чаще раза в 10 минут список не перечитываем, даже если Безлимит уменьшился
QUOTA_CHECK_EVERY_FILES = 15
QUOTA_CHECK_EVERY_BYTES = 200 * 1024 * 1024
MAX_CONSECUTIVE_QUOTA_ERRORS = 3
OUTAGE_STREAK_LIMIT = 6
MAX_TAIL_OUTAGE_PASSES = 3  # проход, повтор для отложенных «ещё пишутся» и повтор после сбоя Яндекса
WATCH_SETTLE_SEC = 5.0
FRESH_FILE_SEC = 2.0  # файл менялся только что — его, скорее всего, ещё копируют
LIMIT_PAUSE_MAX_SEC = 600.0
LIMIT_STREAK_MAX = 8  # паузы 35 с, 70 с, … 10 мин: примерно 40 минут, дальше ждать бессмысленно
REFUSED_FILES_MAX = 10  # столько разных файлов подряд с одной и той же ошибкой — дело уже не в файлах
UNREADABLE_NAMES_SHOWN = 3
PROGRAM_FOLDER_NOTE = (
    "Папку самой программы пропускаю. Если нужно загрузить то, что она скачала, выберите папку downloads внутри неё"
)
DAMAGED_QUEUE_TEXT = (
    "Файл очереди загрузки повреждён. Нажмите «Проверить папку» или «Загрузить в Безлимит»: "
    "программа начнёт новую очередь, а старую сохранит рядом"
)

_VARYING_RE = re.compile(r"[0-9a-f]{8,}|\d{4,}", re.IGNORECASE)  # номера и ключи: у каждого файла свои

EventCallback = Callable[[str, str], None]


@dataclass
class ScanSummary:
    source_dir: str
    scanned_total: int = 0
    photos: int = 0
    videos: int = 0
    unsupported: int = 0
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    pruned: int = 0
    unreadable_dirs: int = 0
    unreadable_files: int = 0
    unreadable_names: list[str] = field(default_factory=list)  # несколько примеров для сообщения
    skipped_links: int = 0
    still_writing: int = 0
    refused_media: int = 0  # фото и видео, которые Безлимит не принимает; остальные unsupported — документы
    program_folder: bool = False  # внутри выбранной папки лежит сама программа

    @property
    def other_files(self) -> int:
        return self.unsupported - self.refused_media

    def note_unreadable(self, path: str) -> None:
        if len(self.unreadable_names) < UNREADABLE_NAMES_SHOWN:
            # Имя с пробелом на конце без кавычек не отличить от обычного; непечатные знаки заменяем
            name = os.path.basename(path).encode("utf-8", "replace").decode("utf-8")
            self.unreadable_names.append(f"«{name}»")

    def unreadable_text(self) -> str:
        more = self.unreadable_dirs + self.unreadable_files - len(self.unreadable_names)
        return (
            f"Не удалось прочитать часть локальных данных: папок {self.unreadable_dirs}, "
            f"файлов {self.unreadable_files} (проверьте права доступа): "
            + ", ".join(self.unreadable_names)
            + (f" и ещё {more}" if more > 0 else "")
        )


@dataclass
class RunSummary:
    exit_code: int
    uploaded: int = 0
    hardlinked: int = 0
    skipped_remote: int = 0
    skipped_dup_local: int = 0
    skipped_limit: int = 0
    failed: int = 0
    bytes_uploaded: int = 0
    message: str = ""
    quota_before: QuotaSnapshot | None = None
    quota_after: QuotaSnapshot | None = None


@dataclass
class LiveProgress:
    """Потокобезопасные метрики текущей загрузки для Web UI и CLI."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    phase: str = "idle"
    active_files: dict[int, dict[str, Any]] = field(default_factory=dict)
    bytes_samples: deque[tuple[float, int]] = field(default_factory=lambda: deque(maxlen=120))
    session_bytes: int = 0
    session_uploaded: int = 0
    cooldown_until: float = 0.0
    indexed_remote: int = 0
    scanned_files: int = 0

    def set_phase(self, phase: str) -> None:
        with self.lock:
            self.phase = phase

    def set_active(self, worker_id: int, name: str, sent: int, total: int, stage: str) -> None:
        with self.lock:
            prev = self.active_files.get(worker_id)
            prev_sent = int(prev["sent"]) if prev and prev["name"] == name else 0
            delta = max(0, sent - prev_sent)
            if delta > 0:
                self.session_bytes += delta
                self.bytes_samples.append((time.monotonic(), self.session_bytes))
            self.active_files[worker_id] = {
                "name": name,
                "sent": sent,
                "total": total,
                "stage": stage,
            }

    def clear_active(self, worker_id: int) -> None:
        with self.lock:
            self.active_files.pop(worker_id, None)

    def speed_bps(self, window_sec: float = 15.0) -> float:
        """Средняя скорость за последние window_sec до этой секунды: передача замерла — скорость падает до нуля."""
        now = time.monotonic()
        with self.lock:
            oldest = next((s for s in self.bytes_samples if s[0] >= now - window_sec), None)
            if oldest is None or self.phase != "uploading":
                return 0.0
            dt = now - oldest[0]
            if dt < 0.5:
                return 0.0
            return max(0.0, (self.bytes_samples[-1][1] - oldest[1]) / dt)

    def snapshot(self) -> dict[str, Any]:
        speed = self.speed_bps()
        with self.lock:
            finished = self.phase in ("done", "idle", "error")
            return {
                "phase": self.phase,
                "active_files": list(self.active_files.values()),
                "speed_bps": int(speed),
                "session_bytes": self.session_bytes,
                "session_uploaded": self.session_uploaded,
                "cooldown_sec": 0 if finished else max(0, int(self.cooldown_until - time.time())),
                "indexed_remote": self.indexed_remote,
                "scanned_files": self.scanned_files,
            }


class _StopOrAbort:
    """Сигнал для идущей передачи: остановил человек или прогон прерван (защита квоты, вход)."""

    def __init__(self, stop: threading.Event, abort: threading.Event):
        self._stop, self._abort = stop, abort

    def is_set(self) -> bool:
        return self._stop.is_set() or self._abort.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            left = 0.25 if deadline is None else min(0.25, deadline - time.monotonic())
            if left <= 0:
                break
            self._stop.wait(left)
        return self.is_set()


def db_error_text(e: BaseException) -> str:
    """Почему не работает база очереди — словами, по которым понятно, что делать."""
    if is_damaged_db(e):
        return DAMAGED_QUEUE_TEXT
    if is_sqlite_disk_error(e):
        return f"Нет места на локальном диске или ошибка ввода-вывода базы состояния: {e}"
    return f"Ошибка базы состояния SQLite: {e}"


def _is_reparse_or_symlink(entry: os.DirEntry[str], st: os.stat_result | None = None) -> bool:
    if entry.is_symlink():
        return True
    is_junc = getattr(entry, "is_junction", None)
    if callable(is_junc):
        try:
            if is_junc():
                return True
        except OSError:
            return True
    try:
        info = st if st is not None else entry.stat(follow_symlinks=False)
    except OSError:
        return True
    return is_symlink_or_junction(entry.path, st=info)


def _is_program_folder(path: str, name: str) -> bool:
    """Папка самой программы: в ней её картинки и превью, а не фото человека."""
    own = project_root_dir()
    if name.casefold() != own.name.casefold():
        return False
    try:
        return os.path.samefile(to_long_path(path), to_long_path(str(own)))
    except OSError:
        return False


def _rel_path(full_path: str, root: str) -> str:
    # Только разделитель этой системы: на Mac и Linux имя файла может начинаться с обратной черты
    return full_path[len(root) :].lstrip(os.sep)


def scan_source_folder(
    source_dir: str,
    state: UploadState,
    *,
    verify_magic: bool = True,
    settle_sec: float = 0.0,
    stop_event: threading.Event | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> ScanSummary:
    """Рекурсивно сканирует локальную папку (только чтение) и обновляет очередь в SQLite."""
    root = os.path.abspath(strip_long_prefix(source_dir))
    if not os.path.isdir(to_long_path(root)):
        raise FileNotFoundError(f"Папка не найдена или недоступна: {root}")

    summary = ScanSummary(source_dir=root)
    records: list[dict[str, Any]] = []
    existing = state.existing_scan_index()
    present: set[str] = set()  # эти файлы в папке есть, но их строки в базе менять не нужно
    unchanged = 0
    visited_dirs: set[tuple[int, int]] = set()
    try:
        root_st = os.stat(to_long_path(root))
        if root_st.st_ino:
            visited_dirs.add((root_st.st_dev, root_st.st_ino))
    except OSError:
        pass

    stack = [root]
    while stack:
        if stop_event is not None and stop_event.is_set():
            raise CancelledError("Сканирование папки остановлено")
        current = stack.pop()
        try:
            with os.scandir(to_long_path(current)) as it:
                entries = list(it)
        except OSError as e:
            log.warning("Не удалось прочитать папку %s: %s", current, e)
            summary.unreadable_dirs += 1
            summary.note_unreadable(current)
            continue

        for entry in entries:
            if stop_event is not None and stop_event.is_set():
                raise CancelledError("Сканирование папки остановлено")
            try:
                entry.name.encode("utf-8")
            except UnicodeEncodeError:
                # Обрезанный эмодзи или имя в чужой кодировке: базе его не сохранить, но остальное загрузим
                log.warning("Имя файла не читается как Unicode: %r", entry.path)
                summary.unreadable_files += 1
                summary.note_unreadable(entry.path)
                continue
            full_path = strip_long_prefix(entry.path)
            try:
                st = entry.stat(follow_symlinks=False)
                if _is_reparse_or_symlink(entry, st):
                    summary.skipped_links += 1
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if should_skip_dir(entry.name):
                        continue
                    if _is_program_folder(full_path, entry.name):
                        summary.program_folder = True
                        continue
                    dir_key = (st.st_dev, st.st_ino)
                    if st.st_ino and dir_key in visited_dirs:
                        continue
                    if st.st_ino:
                        visited_dirs.add(dir_key)
                    stack.append(full_path)
                    continue
                if not entry.is_file(follow_symlinks=False) or is_service_file(entry.name):
                    continue
            except OSError as e:
                log.warning("Не удалось получить сведения о %s: %s", entry.path, e)
                summary.unreadable_files += 1
                summary.note_unreadable(entry.path)
                present.add(path_key(full_path))
                continue

            rel_path = _rel_path(full_path, root)
            key = path_key(full_path)
            prev = existing.get(key)
            fresh = prev is None or prev[0] != st.st_size or prev[1] != st.st_mtime_ns
            if fresh and (settle_sec > 0 or st.st_size == 0):
                # Пока файл открыт на запись, NTFS держит в списке папки старые размер и время — спрашиваем сам файл
                try:
                    st = os.stat(to_long_path(full_path), follow_symlinks=False)
                except OSError as e:
                    log.warning("Не удалось получить сведения о %s: %s", full_path, e)
                    summary.unreadable_files += 1
                    summary.note_unreadable(full_path)
                    present.add(key)
                    continue
                # Файл ещё пишется — возьмём в следующий проход (будущие даты камеры с age < -2.0 не блокируются)
                if settle_sec > 0 and -2.0 <= time.time() - st.st_mtime < settle_sec:
                    summary.still_writing += 1
                    present.add(key)
                    continue
            if (
                prev is not None
                and prev[0] == st.st_size
                and prev[1] == st.st_mtime_ns
                and prev[2] != "skipped_unsupported"
                and prev[3] in ("photo", "video")
            ):
                present.add(key)
                unchanged += 1
                summary.scanned_total += 1
                if prev[3] == "video":
                    summary.videos += 1
                else:
                    summary.photos += 1
                if on_progress is not None and (summary.scanned_total % 50 == 0):
                    on_progress(summary.scanned_total)
                continue

            verdict = classify_local_file(full_path, st.st_size, verify_magic=verify_magic)
            if verdict.io_error:
                summary.unreadable_files += 1
                summary.note_unreadable(full_path)
            shot_time = (
                extract_shot_time(full_path, verdict.media_kind, st.st_mtime)
                if verdict.accepted and verdict.media_kind
                else None
            )
            records.append(
                {
                    "local_path": full_path,
                    "path_key": key,
                    "rel_path": rel_path,
                    "name": entry.name,
                    "accepted": verdict.accepted,
                    "io_error": verdict.io_error,
                    "media_kind": verdict.media_kind,
                    "mime": verdict.mime,
                    "reason": verdict.reason,
                    "size": st.st_size,
                    "mtime_ns": st.st_mtime_ns,
                    "shot_time": shot_time,
                }
            )
            summary.scanned_total += 1
            if verdict.accepted:
                if verdict.media_kind == "video":
                    summary.videos += 1
                else:
                    summary.photos += 1
            elif not verdict.io_error:
                summary.unsupported += 1
                if verdict.media_kind:
                    summary.refused_media += 1
            if on_progress is not None and (summary.scanned_total % 50 == 0):
                on_progress(summary.scanned_total)

    if on_progress is not None:
        on_progress(summary.scanned_total)

    diff = state.upsert_scanned_files(
        records,
        root,
        prune_missing=summary.unreadable_dirs == 0,
        known=existing,
        present=present,
    )
    summary.added = diff["added"]
    summary.updated = diff["updated"]
    summary.unchanged = diff["unchanged"] + unchanged
    summary.pruned = diff["pruned"]
    return summary


class UploadEngine:
    """Координирует preflight, индексацию /photounlim, скан, параллельную загрузку и watch-режим."""

    def __init__(
        self,
        state: UploadState,
        *,
        workers: int = DEFAULT_WORKERS,
        chunk_mb: int = DEFAULT_CHUNK_MB,
        strict_quota_guard: bool = True,
        allow_quota_count: bool = False,
        refresh_remote_index: bool = False,
        cookies_file: str | os.PathLike | None = None,
        transport: UploadTransport | None = None,
        session_ctx: SessionContext | None = None,
        quota_fetcher: Callable[[], QuotaSnapshot] | None = None,
        remote_indexer: Callable[[], int] | None = None,
        on_event: EventCallback | None = None,
        progress: LiveProgress | None = None,
        stop_event: threading.Event | None = None,
    ):
        self.state = state
        self.workers = max(1, min(MAX_WORKERS, int(workers)))
        self.chunk_mb = chunk_mb
        self.strict_quota_guard = strict_quota_guard
        self.allow_quota_count = allow_quota_count
        self.refresh_remote_index = refresh_remote_index
        self.cookies_file = cookies_file
        self._custom_transport = transport
        self._session_ctx = session_ctx
        self._owns_session_ctx = session_ctx is None
        self._quota_fetcher = quota_fetcher
        self._remote_indexer = remote_indexer
        self._on_event = on_event
        self.progress = progress or LiveProgress()
        self.stop_event = stop_event or threading.Event()

        self._lock = threading.Lock()
        self._dup_cond = threading.Condition()
        self._inflight_hashes: set[tuple[str, int]] = set()
        self._source_root: str = ""
        self._fatal_code: int | None = None
        self._fatal_message: str = ""
        self._outage_files: set[int] = set()  # на них Яндекс не ответил: до конца прохода не берём
        self._outage_streak: int = 0  # сбоев подряд
        self._changed_files: set[int] = set()  # менялись во время загрузки: возьмём в следующий запуск
        self._limit_streak: int = 0  # пауз «слишком много запросов» подряд
        self._limit_until: float = 0.0
        self._refusal: str = ""  # последний отказ Яндекса и файлы, получившие его подряд
        self._refused_files: set[int] = set()
        # Наблюдение за папкой — это много коротких проходов: рост обычного Диска считаем за все вместе
        self._quota_growth: int = 0
        self._quota_uploaded: int = 0
        self._abort = threading.Event()
        self._interrupt = _StopOrAbort(self.stop_event, self._abort)
        self._cooldown_until: float = 0.0
        self._files_since_quota: int = 0
        self._bytes_since_quota: int = 0
        self._quota_check_failures: int = 0
        self._said: set[str] = set()  # что уже сообщили за этот проход наблюдения
        self._said_before: set[str] = set()  # и за прошлый
        self._summary = RunSummary(exit_code=EXIT_OK)

    def close(self) -> None:
        if self._owns_session_ctx and self._session_ctx is not None:
            self._session_ctx.close()
            self._session_ctx = None

    def _emit(self, kind: str, text: str) -> None:
        clean = redact_urls(text)
        self._said.add(clean)
        if clean in self._said_before:
            return  # папка под наблюдением проверяется каждую минуту: одно и то же не повторяем
        log.info("[%s] %s", kind, clean)
        if self._on_event is not None:
            try:
                self._on_event(kind, clean)
            except Exception as e:  # noqa: BLE001
                log.warning("Ошибка обработчика событий UI/CLI: %s", e)

    def _init_session(self) -> SessionContext:
        if self._session_ctx is not None:
            return self._session_ctx
        sess = make_stoppable(make_session(cookies_file=self.cookies_file), self._interrupt)
        try:
            sk, uid = get_sk_uid(sess)
        except BaseException:
            sess.close()
            raise
        self._session_ctx = SessionContext(sess, sk, uid, owns_session=True, stop=self._interrupt)
        self._owns_session_ctx = True
        return self._session_ctx

    def _fetch_quota(self) -> QuotaSnapshot:
        if self._quota_fetcher is not None:
            return self._quota_fetcher()
        return self._init_session().call(
            lambda session, sk, uid: fetch_quota_snapshot(session, sk, uid, stop_event=self._interrupt)
        )

    def _account_uid(self) -> str | None:
        """uid аккаунта, куда грузим; None — сведения о Диске подставлены снаружи и входа нет."""
        if self._session_ctx is None and self._quota_fetcher is not None:
            return None
        return self._init_session().get()[1]

    def _cloud_list_is_fresh(self, quota: QuotaSnapshot) -> bool:
        """Можно ли верить сохранённому списку Безлимита, не читая его заново."""
        read_at = self.state.get_meta("remote_indexed_at")
        if self.refresh_remote_index or not isinstance(read_at, (int, float)):
            return False
        age = time.time() - read_at
        if not 0 <= age <= REMOTE_INDEX_TTL_SEC or last_cleanup_at() >= read_at:
            return False
        known_bytes = self.state.get_meta(UNLIM_BYTES_KEY)
        shrunk = isinstance(known_bytes, int) and quota.actual_photounlim_size < known_bytes
        if shrunk and age > SHRUNK_LIST_AGE_SEC:
            return False  # в Безлимите стало меньше: что-то удалили с телефона или на сайте
        return self.state.remote_count() > 0

    def _read_cloud_list(self) -> tuple[int, bool]:
        """Читает список Безлимита в базу: сколько в нём файлов и дочитан ли он до конца."""

        def _on_prog(count: int) -> None:
            with self.progress.lock:
                self.progress.indexed_remote = count

        started = time.time()
        if self._remote_indexer is not None:
            count = self._remote_indexer()
        else:
            count = sync_remote_index(
                self._init_session(),
                None,
                None,
                self.state,
                stop_event=self._interrupt,
                on_progress=_on_prog,
            )
        read_at = self.state.get_meta("remote_indexed_at")
        return count, isinstance(read_at, (int, float)) and read_at >= started

    def _mark_gone_from_cloud(self) -> None:
        """Загруженное раньше, чего в Безлимите уже нет, показать ошибкой.

        Само оно обратно не загружается: человек мог удалить фото нарочно.
        """
        self.state.forgive_returned()
        missing = self.state.missing_in_cloud()
        if not missing:
            return
        # Список приходит страницами. Удалили фото, пока их читали, — соседнее сдвинулось на уже прочитанную
        # страницу и в список не попало. Пропавшим считаем только то, чего нет и во второй раз
        try:
            _count, complete = self._read_cloud_list()
        except BaseException:
            self.state.forget_cloud_list()  # сверка не закончена: в следующий раз начать её сначала
            raise
        if not complete:
            return
        known = self.state.gone_count(self._source_root)
        self.state.mark_gone(missing & self.state.missing_in_cloud())
        gone = self.state.gone_count(self._source_root) - known
        if gone > 0:
            self._emit(
                "warn",
                f"Раньше были в Безлимите, а теперь их там нет: {files_text(gone)}. Сам обратно не загружаю — "
                "вдруг вы удалили их нарочно. Чтобы вернуть, нажмите «Повторить ошибки» и запустите загрузку",
            )

    def _sync_remote_if_needed(self, quota: QuotaSnapshot) -> None:
        uid = self._account_uid()
        if uid:
            known_uid = self.state.get_meta(ACCOUNT_KEY)
            if known_uid != uid:
                self.state.switch_account(uid, reset_statuses=known_uid is not None)
                if known_uid is not None:
                    self._emit("info", "Вход выполнен в другой аккаунт — сверяю папку с его Безлимитом заново")
        if self._cloud_list_is_fresh(quota):
            self._emit(
                "info",
                f"Использую сохранённый список Безлимита ({files_text(self.state.remote_count())})",
            )
            return

        self.progress.set_phase("indexing")
        self._emit(
            "run", "Читаю список файлов в Безлимите (/photounlim), чтобы пропустить дубликаты…"
        )
        count, complete = self._read_cloud_list()
        # Пустой список, когда Безлимит занят, — скорее сбой Яндекса, чем пропажа всех файлов разом
        if complete and (count > 0 or quota.actual_photounlim_size <= 0):
            self._mark_gone_from_cloud()
        self.state.set_meta(UNLIM_BYTES_KEY, quota.actual_photounlim_size)
        self._emit("ok", f"В Безлимите уже есть {files_text(count)} — их повторно грузить не буду")

    def _set_fatal(self, code: int, message: str) -> None:
        with self._lock:
            if self._fatal_code is None:
                self._fatal_code = code
                self._fatal_message = redact_urls(message)
        self._abort.set()  # передачи других потоков тоже прерываем: защита квоты не должна ждать конца файла
        with self._dup_cond:
            self._dup_cond.notify_all()

    def _has_fatal(self) -> bool:
        with self._lock:
            return self._fatal_code is not None

    def _set_cooldown(self, seconds: float) -> None:
        until = time.time() + seconds
        with self._lock:
            if until > self._cooldown_until:
                self._cooldown_until = until
        with self.progress.lock:
            if until > self.progress.cooldown_until:
                self.progress.cooldown_until = until

    def _rest_after_limit(self, e: Exception) -> None:
        """«Слишком много запросов» или капча: общая пауза, с каждым разом длиннее, потом остановка."""
        now = time.time()
        with self._lock:
            if now < self._limit_until:
                return  # тот же отказ, только другому потоку: пауза уже идёт
            self._limit_streak += 1
            streak = self._limit_streak
            base = 60.0 if isinstance(e, CaptchaError) else 35.0
            pause = min(LIMIT_PAUSE_MAX_SEC, base * 2 ** (streak - 1))
            self._limit_until = now + pause
        if streak >= LIMIT_STREAK_MAX:
            msg = "Яндекс просит сделать перерыв: слишком много запросов — попробуйте через час"
            self._set_fatal(EXIT_OUTAGE, msg)
            self._emit("err", msg)
            return
        self._set_cooldown(pause)
        self._emit("warn", f"{e} — пауза {int(pause)} сек")

    def _note_refusal(self, row_id: int, reason: str) -> None:
        """Один и тот же отказ многим файлам подряд: дело уже не в файлах, остальные не перебираем.

        Попытка файлам засчитана, поэтому следующий запуск начнёт с других.
        """
        kind = _VARYING_RE.sub("#", reason)
        with self._lock:
            if kind != self._refusal:
                self._refusal, self._refused_files = kind, set()
            self._refused_files.add(row_id)
            enough = len(self._refused_files) >= REFUSED_FILES_MAX
        if enough:
            msg = f"Яндекс отказал {files_text(REFUSED_FILES_MAX)} подряд с одной и той же ошибкой — попробуйте позже: {reason}"
            self._set_fatal(EXIT_OUTAGE, msg)
            self._emit("err", msg)

    def _remember_quota_stop(self, guard: QuotaGuard, e: QuotaGuardError) -> None:
        """Наши файлы заняли обычный Диск: следующий запуск не начнёт, пока это место не освободят."""
        if isinstance(e, PaidSpaceUsedError):
            record = guard.stop_record(e, self._account_uid())
            self._safe_db_mark(partial(self.state.set_meta, QUOTA_STOP_KEY, record), "quota_stop")

    def _wait_cooldown(self) -> None:
        while not self.stop_event.is_set() and not self._has_fatal():
            with self._lock:
                wait = self._cooldown_until - time.time()
            if wait <= 0:
                return
            self.stop_event.wait(min(wait, 1.0))

    def _safe_db_mark(self, fn: Callable[[], Any], context: str) -> Any:
        try:
            return fn()
        except sqlite3.Error as db_err:
            msg = db_error_text(db_err)
            log.exception("%s (%s)", msg, context)
            self._emit("err", msg)
            self._set_fatal(EXIT_LOCAL_IO, msg)
            return None

    def _maybe_check_quota_drift(self, guard: QuotaGuard, added_bytes: int) -> None:
        need_check = False
        delta_files = 0
        delta_bytes = 0
        with self._lock:
            self._files_since_quota += 1
            self._bytes_since_quota += added_bytes
            if (
                self._files_since_quota >= QUOTA_CHECK_EVERY_FILES
                or self._bytes_since_quota >= QUOTA_CHECK_EVERY_BYTES
            ):
                need_check = True
                delta_files = self._files_since_quota
                delta_bytes = self._bytes_since_quota
                self._files_since_quota = 0
                self._bytes_since_quota = 0
        if not need_check:
            return
        try:
            snap = self._fetch_quota()
            guard.check_drift(snap, delta_bytes)
            with self._lock:
                self._quota_check_failures = 0
        except CancelledError:
            return  # файл уже в Безлимите и отмечен; прогон закончится сам
        except QuotaGuardError as e:
            self._remember_quota_stop(guard, e)
            self._emit("err", str(e))
            self._set_fatal(EXIT_QUOTA_DRIFT, str(e))
        except AuthExpiredError as e:
            self._emit("err", f"Данные входа истекли при проверке квоты: {e}")
            self._set_fatal(EXIT_AUTH, str(e))
        except (CaptchaError, RateLimitError) as e:
            with self._lock:
                self._files_since_quota += delta_files
                self._bytes_since_quota += delta_bytes
            self._rest_after_limit(e)
        except Exception as e:  # noqa: BLE001
            with self._lock:
                self._files_since_quota += delta_files
                self._bytes_since_quota += delta_bytes
                self._quota_check_failures += 1
                fails = self._quota_check_failures
            log.warning(
                "Не удалось перепроверить квоту (%d/%d): %s", fails, MAX_CONSECUTIVE_QUOTA_ERRORS, e
            )
            if (
                self.strict_quota_guard
                and guard.baseline.unlimited_free
                and fails >= MAX_CONSECUTIVE_QUOTA_ERRORS
            ):
                msg = f"Не удаётся проверить квоту Диска {fails} раза подряд — останавливаю загрузку ради безопасности"
                self._emit("err", msg)
                self._set_fatal(EXIT_OUTAGE, msg)

    def _worker_loop(self, worker_id: int, transport: UploadTransport, guard: QuotaGuard) -> None:
        try:
            while not self.stop_event.is_set() and not self._has_fatal():
                self._wait_cooldown()
                if self.stop_event.is_set() or self._has_fatal():
                    break

                with self._lock:
                    skip_ids = self._outage_files | self._changed_files
                row = self.state.take_next_pending(exclude_ids=skip_ids or None)
                if row is None:
                    break

                try:
                    self._process_one(worker_id, row, transport, guard)
                except CancelledError:
                    self._safe_db_mark(
                        partial(
                            self.state.mark_retry_or_fail,
                            row.id,
                            "остановлено пользователем" if self.stop_event.is_set() else "загрузка прервана",
                            burn_attempt=False,
                        ),
                        "cancel",
                    )
                    break
                except AuthExpiredError as e:
                    self._set_fatal(EXIT_AUTH, str(e))
                    self._emit("err", f"Данные входа истекли: {e}")
                    self._safe_db_mark(
                        partial(
                            self.state.mark_retry_or_fail,
                            row.id,
                            str(e),
                            burn_attempt=False,
                        ),
                        "auth_expired",
                    )
                    break
                except QuotaGuardError as e:
                    self._remember_quota_stop(guard, e)
                    self._set_fatal(EXIT_QUOTA_DRIFT, str(e))
                    self._emit("err", str(e))
                    self._safe_db_mark(
                        partial(
                            self.state.mark_retry_or_fail,
                            row.id,
                            str(e),
                            burn_attempt=False,
                        ),
                        "quota_guard",
                    )
                    break
                except (CaptchaError, RateLimitError) as e:
                    self._rest_after_limit(e)
                    self._safe_db_mark(
                        partial(
                            self.state.mark_retry_or_fail,
                            row.id,
                            str(e),
                            burn_attempt=False,
                        ),
                        "rate_limit",
                    )
                except YandexUnavailableError as e:
                    with self._lock:
                        self._outage_files.add(row.id)
                        self._outage_streak += 1
                        outage_cnt = self._outage_streak
                    if outage_cnt >= OUTAGE_STREAK_LIMIT:
                        msg = "Яндекс не отвечает на загрузку нескольких файлов подряд — попробуйте позже"
                        self._set_fatal(EXIT_OUTAGE, msg)
                        self._emit("err", msg)
                    else:
                        self._set_cooldown(10.0)
                        self._emit("warn", f"Яндекс временно не ответил ({row.name}): {e}")
                    self._safe_db_mark(
                        partial(
                            self.state.mark_retry_or_fail,
                            row.id,
                            str(e),
                            burn_attempt=False,
                        ),
                        "outage",
                    )
                    if outage_cnt >= OUTAGE_STREAK_LIMIT:
                        break
                except FileNotFoundError as e:
                    parent_dir = os.path.dirname(row.local_path)
                    drive_gone = (
                        not os.path.isdir(to_long_path(self._source_root))
                        if self._source_root
                        else not os.path.isdir(to_long_path(parent_dir))
                    )
                    if drive_gone:
                        msg = f"Папка на компьютере стала недоступна (отключён диск?): {self._source_root or parent_dir}"
                        self._set_fatal(EXIT_LOCAL_IO, msg)
                        self._emit("err", msg)
                        self._safe_db_mark(
                            partial(
                                self.state.mark_retry_or_fail,
                                row.id,
                                msg,
                                burn_attempt=False,
                            ),
                            "drive_gone",
                        )
                        break
                    self._safe_db_mark(
                        partial(self.state.mark_failed_permanent, row.id, str(e)),
                        "file_missing",
                    )
                    with self._lock:
                        self._summary.failed += 1
                    self._emit("warn", f"Файл пропал с диска: {row.rel_path}")
                except OSError as e:
                    parent_dir = os.path.dirname(row.local_path)
                    drive_gone = (
                        not os.path.isdir(to_long_path(self._source_root))
                        if self._source_root
                        else not os.path.isdir(to_long_path(parent_dir))
                    )
                    if drive_gone:
                        msg = f"Папка на компьютере стала недоступна (отключён диск?): {self._source_root or parent_dir}"
                        self._set_fatal(EXIT_LOCAL_IO, msg)
                        self._emit("err", msg)
                        self._safe_db_mark(
                            partial(
                                self.state.mark_retry_or_fail,
                                row.id,
                                msg,
                                burn_attempt=False,
                            ),
                            "oserror_drive_gone",
                        )
                        break
                    new_st = self._safe_db_mark(
                        partial(
                            self.state.mark_retry_or_fail,
                            row.id,
                            f"ошибка чтения файла: {e}",
                            burn_attempt=True,
                        ),
                        "oserror_read",
                    )
                    if new_st == "failed":
                        with self._lock:
                            self._summary.failed += 1
                    self._emit("warn", f"Не удалось прочитать {row.rel_path}: {e}")
                    if new_st != "failed":
                        backoff = min(2.0, 0.25 * max(1, row.attempts + 1))
                        self.stop_event.wait(backoff)
                except UnlimApiError as e:
                    clean_err = redact_urls(str(e))
                    new_status = self._safe_db_mark(
                        partial(
                            self.state.mark_retry_or_fail,
                            row.id,
                            clean_err,
                            burn_attempt=True,
                            max_attempts=MAX_ATTEMPTS,
                        ),
                        "api_error",
                    )
                    if new_status == "failed":
                        with self._lock:
                            self._summary.failed += 1
                        self._emit("err", f"Не удалось загрузить {row.rel_path}: {clean_err}")
                    else:
                        self._emit("warn", f"Повтор позже для {row.name}: {clean_err}")
                    self._note_refusal(row.id, clean_err)
                except sqlite3.Error as e:
                    msg = db_error_text(e)
                    log.exception(msg)
                    self._emit("err", msg)
                    self._set_fatal(EXIT_LOCAL_IO, msg)
                    break
                except Exception as e:  # noqa: BLE001
                    clean_err = redact_urls(f"{type(e).__name__}: {e}")
                    new_status = self._safe_db_mark(
                        partial(
                            self.state.mark_retry_or_fail,
                            row.id,
                            clean_err,
                            burn_attempt=True,
                        ),
                        "unexpected_file_error",
                    )
                    if new_status == "failed":
                        with self._lock:
                            self._summary.failed += 1
                    self._emit("err", f"Ошибка для {row.rel_path}: {clean_err}")
                finally:
                    self.progress.clear_active(worker_id)
        except Exception as fatal_err:  # noqa: BLE001 — воркер никогда не должен умирать молча
            log.exception("Критическая ошибка потока загрузки w%d", worker_id)
            code = (
                EXIT_LOCAL_IO
                if isinstance(fatal_err, sqlite3.Error) or is_sqlite_disk_error(fatal_err)
                else EXIT_PARTIAL
            )
            msg = (
                db_error_text(fatal_err)
                if isinstance(fatal_err, sqlite3.Error)
                else f"Сбой воркера загрузки: {redact_urls(str(fatal_err))}"
            )
            self._emit("err", msg)
            self._set_fatal(code, msg)

    def _process_one(
        self,
        worker_id: int,
        row: UploadRow,
        transport: UploadTransport,
        guard: QuotaGuard,
    ) -> None:
        # Проверка принадлежности файла исходной папке (защита от подмены симлинком после скана)
        if self._source_root and not is_path_inside(row.local_path, self._source_root):
            self.state.mark_failed_permanent(row.id, "файл указывает за пределы выбранной папки")
            with self._lock:
                self._summary.failed += 1
            self._emit("warn", f"Пропущен небезопасный путь: {row.rel_path}")
            return

        # Актуальный stat перед хешированием/загрузкой (ловим изменение размера после скана)
        st = os.stat(to_long_path(row.local_path))
        if -2.0 <= time.time() - st.st_mtime < FRESH_FILE_SEC:
            self._put_off(row, "файл ещё записывается — загружу, когда запись закончится")
            return
        if st.st_size <= 0:
            self.state.mark_skipped_unsupported(row.id, "пустой файл (0 байт)")
            return
        if st.st_size != row.size or st.st_mtime_ns != row.mtime_ns:
            row.size = st.st_size
            row.mtime_ns = st.st_mtime_ns
            row.md5 = None
            row.sha256 = None
            self.state.update_file_stat(row.id, st.st_size, st.st_mtime_ns)

        size_err = guard.check_file_size(row.size)
        if size_err:
            self.state.mark_skipped_limit(row.id, size_err)
            with self._lock:
                self._summary.skipped_limit += 1
            self._emit("warn", f"Пропущен {row.rel_path}: {size_err}")
            return

        md5, sha256 = row.md5, row.sha256
        if not md5 or not sha256:
            self.progress.set_active(worker_id, row.name, 0, row.size, "hashing")
            md5, sha256, bytes_read = compute_hashes_with_size(
                row.local_path, stop_event=self._interrupt
            )
            if bytes_read <= 0:
                self.state.mark_skipped_unsupported(row.id, "пустой файл (0 байт)")
                return
            if bytes_read != row.size:
                row.size = bytes_read
                self.state.update_file_stat(
                    row.id, bytes_read, os.stat(to_long_path(row.local_path)).st_mtime_ns
                )
                size_err2 = guard.check_file_size(row.size)
                if size_err2:
                    self.state.mark_skipped_limit(row.id, size_err2)
                    with self._lock:
                        self._summary.skipped_limit += 1
                    return

        hash_key = (md5.lower(), int(row.size))

        # Атомарное владение (md5, size): одновременно этот хеш обрабатывает только один воркер.
        # Второй воркер ждёт завершения первого, затем проверяет БД — если первый загрузился,
        # второй отметится skipped_dup_local с его remote_id; если первый упал, второй загрузит файл.
        with self._dup_cond:
            while hash_key in self._inflight_hashes:
                if self.stop_event.is_set() or self._has_fatal():
                    raise CancelledError("Остановлено во время ожидания дубля")
                self._dup_cond.wait(timeout=0.5)
            self._inflight_hashes.add(hash_key)

        try:
            verdict, _ref = self.state.mark_hashes_and_check_dup(row.id, md5, sha256, row.size)
            if verdict == "skipped_remote":
                with self._lock:
                    self._summary.skipped_remote += 1
                return
            if verdict == "skipped_dup_local":
                with self._lock:
                    self._summary.skipped_dup_local += 1
                return
            if verdict == "gone":
                with self._lock:
                    self._summary.failed += 1
                return

            self.progress.set_active(worker_id, row.name, 0, row.size, "uploading")
            last_prog_ts = 0.0
            last_prog_sent = 0

            def _on_prog(sent: int, total: int) -> None:
                nonlocal last_prog_ts, last_prog_sent
                now_ts = time.monotonic()
                if (
                    sent < total
                    and (sent - last_prog_sent) < 1024 * 1024
                    and (now_ts - last_prog_ts) < 0.1
                ):
                    return
                last_prog_sent = sent
                last_prog_ts = now_ts
                self.progress.set_active(worker_id, row.name, sent, total, "uploading")

            result = transport.upload_file(
                row,
                md5=md5,
                sha256=sha256,
                on_progress=_on_prog,
                stop_event=self._interrupt,
            )

            with self._lock:
                self._outage_streak = 0
                self._limit_streak = 0
                self._refusal, self._refused_files = "", set()

            try:
                after = os.stat(to_long_path(row.local_path))
            except OSError:
                after = None  # файл убрали уже после загрузки — в облаке он есть
            if after is not None and (after.st_size, after.st_mtime_ns) != (row.size, row.mtime_ns):
                self.state.update_file_stat(row.id, after.st_size, after.st_mtime_ns)
                self._put_off(row, "файл изменился во время загрузки — загружу заново")
                self._emit("warn", f"{row.rel_path}: файл изменился во время загрузки — загружу его заново")
                return

            if result.outcome == "duplicate_remote":
                self.state.mark_skipped_remote(
                    row.id,
                    result.remote_id,
                    result.note or "уже есть в Безлимите",
                    index_name=result.remote_name,
                    index_size=row.size,
                    index_md5=md5,
                    index_time=row.shot_time,
                )
                with self._lock:
                    self._summary.skipped_remote += 1
                return

            self.state.mark_uploaded(
                row.id,
                result.remote_id,
                result.remote_name,
                result.note,
                index_size=row.size,
                index_md5=md5,
                index_time=row.shot_time,
            )
            with self._lock:
                if result.outcome == "hardlinked":
                    self._summary.hardlinked += 1
                else:
                    self._summary.uploaded += 1
                    self._summary.bytes_uploaded += row.size
            with self.progress.lock:
                self.progress.session_uploaded += 1

            self._maybe_check_quota_drift(guard, row.size)
        finally:
            with self._dup_cond:
                self._inflight_hashes.discard(hash_key)
                self._dup_cond.notify_all()

    def _put_off(self, row: UploadRow, reason: str) -> None:
        """Файл меняется прямо сейчас: вернуть в очередь без траты попытки и взять в конце прохода."""
        with self._lock:
            self._changed_files.add(row.id)
        self.state.mark_retry_or_fail(row.id, reason, burn_attempt=False)

    def _stop_on_db_error(self, e: sqlite3.Error) -> RunSummary:
        msg = db_error_text(e)
        log.error("База очереди загрузки: %s", e)
        self.progress.set_phase("error")
        self._emit("err", msg)
        self._summary.exit_code = EXIT_LOCAL_IO
        self._summary.message = msg
        return self._summary

    def _left_out_text(self, scan: ScanSummary, st: dict[str, Any]) -> str:
        """« (не загружено — больше лимита тарифа: 1, …)» или пусто: что из папки в Безлимит не попало."""
        parts = [
            f"{label}: {count}"
            for label, count in (
                ("больше лимита тарифа", st["skipped_limit"]),
                ("не подходят для Безлимита", scan.refused_media),
                ("ссылок на другие папки", scan.skipped_links),
                ("ещё записываются", scan.still_writing + len(self._changed_files)),
            )
            if count
        ]
        return f" (не загружено — {', '.join(parts)})" if parts else ""

    def _problems(self, scan: ScanSummary, st: dict[str, Any]) -> list[str]:
        """Что не получилось загрузить, словами для итога."""
        gone = self.state.gone_count(self._source_root) if st["failed"] else 0
        return [
            f"{label}: {count}"
            for label, count in (
                ("ошибок", st["failed"] - gone),
                ("больше нет в Безлимите", gone),
                ("недоступных папок", scan.unreadable_dirs),
                ("недоступных файлов", scan.unreadable_files),
            )
            if count > 0
        ]

    def run_once(
        self, source_dir: str, *, settle_sec: float = 0.0, _close_session: bool = True
    ) -> RunSummary:
        """Выполняет один полный проход: preflight -> индекс -> скан -> загрузка."""
        self._summary = RunSummary(exit_code=EXIT_OK)
        self._fatal_code = None
        self._fatal_message = ""
        self._outage_files.clear()
        self._outage_streak = 0
        self._limit_streak = 0
        self._refusal, self._refused_files = "", set()
        self._changed_files.clear()
        self._abort.clear()
        self._quota_check_failures = 0
        self._source_root = os.path.abspath(strip_long_prefix(source_dir))

        own_transport: WebModelsTransport | None = None
        keeper: sqlite3.Connection | None = None
        try:
            with keep_awake():
                # 1. Preflight и Quota Guard
                self.progress.set_phase("preflight")
                try:
                    # Открытое соединение удерживает WAL: без него каждая операция очереди создаёт и удаляет его заново
                    keeper = self.state._conn()
                    keeper.execute("SELECT 1 FROM upload_meta LIMIT 1").fetchall()
                    quota_before = self._fetch_quota()
                    self._summary.quota_before = quota_before
                    guard = QuotaGuard(
                        quota_before,
                        strict=self.strict_quota_guard,
                        allow_quota_count=self.allow_quota_count,
                        grown_before=self._quota_growth,
                        uploaded_before=self._quota_uploaded,
                    )
                    guard.check_preflight()
                    if guard.check_previous_stop(self.state.get_meta(QUOTA_STOP_KEY), self._account_uid()):
                        self.state.set_meta(QUOTA_STOP_KEY, None)
                    if quota_before.warning:
                        self._emit("warn", quota_before.warning)
                    else:
                        self._emit(
                            "ok",
                            f"Доступ подтверждён: в Безлимите уже {human_bytes(quota_before.actual_photounlim_size)}, "
                            f"лимит файла {human_bytes(quota_before.filesize_limit)}",
                        )
                except CancelledError:
                    self.progress.set_phase("idle")
                    self._summary.exit_code = EXIT_INTERRUPTED
                    self._summary.message = "Остановлено пользователем"
                    return self._summary
                except (CookiesFormatError, AuthExpiredError) as e:
                    self.progress.set_phase("error")
                    self._emit("err", str(e))
                    self._summary.exit_code = EXIT_AUTH
                    self._summary.message = str(e)
                    return self._summary
                except QuotaGuardError as e:
                    self.progress.set_phase("error")
                    self._emit("err", str(e))
                    self._summary.exit_code = EXIT_QUOTA_DRIFT
                    self._summary.message = str(e)
                    return self._summary
                except (YandexUnavailableError, UnlimApiError, RuntimeError) as e:
                    self.progress.set_phase("error")
                    self._emit("err", str(e))
                    self._summary.exit_code = EXIT_OUTAGE
                    self._summary.message = str(e)
                    return self._summary
                except sqlite3.Error as e:
                    return self._stop_on_db_error(e)

                # 2. Восстановление после обрыва + облачный индекс
                try:
                    released = self.state.release_in_progress()
                    self.state.release_limit(quota_before.filesize_limit)
                except sqlite3.Error as e:
                    return self._stop_on_db_error(e)
                if released:
                    self._emit(
                        "info",
                        f"Вернул в очередь {files_text(released)} после незавершённого запуска",
                    )

                try:
                    self._sync_remote_if_needed(quota_before)
                except CancelledError:
                    self.progress.set_phase("idle")
                    self._summary.exit_code = EXIT_INTERRUPTED
                    self._summary.message = "Остановлено пользователем"
                    return self._summary
                except AuthExpiredError as e:
                    self.progress.set_phase("error")
                    self._emit("err", str(e))
                    self._summary.exit_code = EXIT_AUTH
                    self._summary.message = str(e)
                    return self._summary
                except (YandexUnavailableError, UnlimApiError, RuntimeError) as e:
                    self.progress.set_phase("error")
                    self._emit("err", f"Не удалось получить список Безлимита: {e}")
                    self._summary.exit_code = EXIT_OUTAGE
                    self._summary.message = str(e)
                    return self._summary
                except sqlite3.Error as e:
                    return self._stop_on_db_error(e)

                # 3. Сканирование локальной папки
                self.progress.set_phase("scanning")
                self._emit("run", f"Сканирую папку {source_dir}…")
                try:

                    def _on_scan(n: int) -> None:
                        with self.progress.lock:
                            self.progress.scanned_files = n

                    scan = scan_source_folder(
                        source_dir,
                        self.state,
                        settle_sec=settle_sec,
                        stop_event=self.stop_event,
                        on_progress=_on_scan,
                    )
                    deduped = self.state.apply_remote_dedup()
                    st_before = self.state.stats(self._source_root)
                except CancelledError:
                    self.progress.set_phase("idle")
                    self._summary.exit_code = EXIT_INTERRUPTED
                    self._summary.message = "Остановлено пользователем"
                    return self._summary
                except sqlite3.Error as e:
                    return self._stop_on_db_error(e)
                except OSError as e:
                    self.progress.set_phase("error")
                    self._emit("err", str(e))
                    self._summary.exit_code = EXIT_LOCAL_IO
                    self._summary.message = str(e)
                    return self._summary

                self._summary.skipped_remote += deduped
                if scan.unreadable_dirs or scan.unreadable_files:
                    self._emit("warn", scan.unreadable_text())
                if scan.program_folder:
                    self._emit("info", PROGRAM_FOLDER_NOTE)
                self._emit(
                    "info",
                    f"Найдено: {scan.photos} фото, {scan.videos} видео "
                    f"(к загрузке {files_text(st_before['pending'])}, "
                    f"пропущено неподходящих: {scan.unsupported})",
                )

                if st_before["pending"] == 0:
                    left_out = self._left_out_text(scan, st_before)
                    problems = self._problems(scan, st_before)
                    if problems:
                        self.progress.set_phase("done")
                        self._summary.exit_code = EXIT_PARTIAL
                        advice = [
                            text
                            for text, fits in (
                                ("проверьте права доступа", scan.unreadable_dirs or scan.unreadable_files),
                                ("нажмите «Повторить ошибки»", st_before["failed"]),
                            )
                            if fits
                        ]
                        self._summary.message = (
                            f"Новых файлов к загрузке нет, но есть проблемы ({', '.join(problems)}) — "
                            f"{' или '.join(advice)}{left_out}"
                        )
                        self._emit("warn", self._summary.message)
                        return self._summary
                    self.progress.set_phase("done")
                    if scan.photos + scan.videos + scan.still_writing == 0:
                        self._summary.message = "В папке нет фото и видео, которые принимает Безлимит"
                    elif left_out:
                        self._summary.message = "Новых файлов к загрузке нет"
                    else:
                        self._summary.message = "Все фото и видео из папки уже загружены в Безлимит"
                    self._summary.message += left_out
                    if st_before["skipped_limit"]:
                        self._summary.exit_code = EXIT_PARTIAL
                    self._emit("warn" if left_out else "ok", self._summary.message)
                    return self._summary

                # 4. Запуск воркеров (с повторным проходом для хвоста <= OUTAGE_STREAK_LIMIT)
                self.progress.set_phase("uploading")
                if self._custom_transport is not None:
                    transport: UploadTransport = self._custom_transport
                else:
                    own_transport = WebModelsTransport(self._init_session(), chunk_mb=self.chunk_mb)
                    transport = own_transport

                for tail_pass in range(MAX_TAIL_OUTAGE_PASSES):
                    threads = [
                        threading.Thread(
                            target=self._worker_loop,
                            args=(idx + 1, transport, guard),
                            name=f"upload-w{idx + 1}",
                            daemon=True,
                        )
                        for idx in range(self.workers)
                    ]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join()

                    if (
                        self._has_fatal()
                        or self.stop_event.is_set()
                        or not (self._outage_files or self._changed_files)
                    ):
                        break
                    if tail_pass + 1 < MAX_TAIL_OUTAGE_PASSES:
                        if self._outage_files:
                            self._emit(
                                "info",
                                f"Повторяю {files_text(len(self._outage_files))}, на которых Яндекс временно не ответил…",
                            )
                        if self._changed_files:
                            self.stop_event.wait(FRESH_FILE_SEC)  # дать дописать то, что копировалось
                        self._outage_files.clear()
                        self._changed_files.clear()
                        self._outage_streak = 0
                        self._wait_cooldown()

                # Финальная сверка квоты
                if (
                    not self._has_fatal()
                    and not self.stop_event.is_set()
                    and (self._summary.bytes_uploaded > 0 or self._summary.hardlinked > 0)
                ):
                    try:
                        quota_after = self._fetch_quota()
                        self._summary.quota_after = quota_after
                        with self._lock:
                            uploaded, self._bytes_since_quota = self._bytes_since_quota, 0
                        guard.check_drift(quota_after, uploaded)
                        # Наблюдение начинает каждый проход с новой точки отсчёта — рост складываем
                        self._quota_growth += max(0, quota_after.used - quota_before.used)
                        self._quota_uploaded = guard.uploaded_bytes_checked
                        self.state.set_meta(UNLIM_BYTES_KEY, quota_after.actual_photounlim_size)
                    except QuotaGuardError as e:
                        self._remember_quota_stop(guard, e)
                        self._emit("err", str(e))
                        self._set_fatal(EXIT_QUOTA_DRIFT, str(e))
                    except CancelledError:
                        pass  # нажали «Остановить»: итог ниже
                    except AuthExpiredError as e:
                        self._emit("err", f"Данные входа истекли при финальной проверке: {e}")
                        self._set_fatal(EXIT_AUTH, str(e))
                    except Exception as e:  # noqa: BLE001
                        self._emit("warn", f"Финальная проверка квоты не удалась: {e}")

            if self._fatal_code is not None:
                self.progress.set_phase("error")
                self._summary.exit_code = self._fatal_code
                self._summary.message = self._fatal_message
                return self._summary

            if self._outage_files and not self.stop_event.is_set():
                msg = "Яндекс временно не принял оставшиеся файлы — попробуйте снова чуть позже"
                self.progress.set_phase("error")
                self._emit("warn", msg)
                self._summary.exit_code = EXIT_OUTAGE
                self._summary.message = msg
                return self._summary

            if self.stop_event.is_set():
                self.progress.set_phase("idle")
                self._summary.exit_code = EXIT_INTERRUPTED
                self._summary.message = (
                    "Остановлено пользователем — при следующем запуске продолжу с того же места"
                )
                self._emit("info", self._summary.message)
                return self._summary

            final_stats = self.state.stats(self._source_root)
            left_out = self._left_out_text(scan, final_stats)
            problems = self._problems(scan, final_stats)
            done_now = self._summary.uploaded + self._summary.hardlinked
            self.progress.set_phase("done")
            if problems:
                self._summary.exit_code = EXIT_PARTIAL
                self._summary.message = (
                    f"Загрузка завершена с ошибками: загружено {done_now}, {', '.join(problems)}{left_out}"
                )
                self._emit("warn", self._summary.message)
                return self._summary

            self._summary.exit_code = EXIT_OK
            self._summary.message = (
                f"Готово: загружено {files_text(done_now)} ({human_bytes(self._summary.bytes_uploaded)}), "
                f"дубликатов пропущено {self._summary.skipped_remote + self._summary.skipped_dup_local}"
            )
            self._summary.message += left_out
            if final_stats["skipped_limit"] or self._changed_files:
                self._summary.exit_code = EXIT_PARTIAL
            self._emit("warn" if left_out else "ok", self._summary.message)
            return self._summary
        finally:
            if keeper is not None:
                keeper.close()
            if own_transport is not None:
                own_transport.close()
            if _close_session:
                self.close()

    def run_watch(self, source_dir: str, *, interval_sec: int = 60) -> RunSummary:
        """Непрерывное наблюдение за папкой: подгружает новые фото и видео по мере появления."""
        interval = max(10, int(interval_sec))
        try:
            last_res = self.run_once(source_dir, settle_sec=WATCH_SETTLE_SEC, _close_session=False)
            if last_res.exit_code in (EXIT_AUTH, EXIT_QUOTA_DRIFT, EXIT_INTERRUPTED):
                return last_res

            self._emit("info", f"Включён режим наблюдения за папкой (проверка каждые {interval} с)")
            while not self.stop_event.is_set():
                self.progress.set_phase("watching")
                if self.stop_event.wait(interval):
                    break
                self.refresh_remote_index = False
                self._said_before, self._said = self._said, set()
                last_res = self.run_once(
                    source_dir, settle_sec=WATCH_SETTLE_SEC, _close_session=False
                )
                if last_res.exit_code in (EXIT_AUTH, EXIT_QUOTA_DRIFT, EXIT_INTERRUPTED):
                    return last_res

            self.progress.set_phase("idle")
            last_res.exit_code = EXIT_INTERRUPTED
            last_res.message = "Наблюдение остановлено"
            return last_res
        finally:
            self.close()
