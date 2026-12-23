"""Параллельный воркер скачивания безлимита (photoslice).

Берёт pending файлы пачками и складывает их в DOWNLOAD_DIR/_unlim/. Два режима:
  direct (по умолчанию) — каждый файл пачки по прямой ссылке на оригинал
           (mpfs/url), как кнопка «Скачать» в веб-версии. Работает, пока Яндекс
           держит отключённым массовое скачивание (с октября 2026).
  zip    — Яндекс собирает ZIP из всей пачки (mpfs/bulk-download-prepare),
           воркер скачивает и распаковывает его. Быстрее на мелких файлах,
           но работает, только когда Яндекс отдаёт архивы.

Можно запускать несколько процессов параллельно — каждый атомарно
забирает свою пачку из БД и не мешает другим.

Запуск:
  uv run core/unlim_worker.py --id 1
  uv run core/unlim_worker.py --id 2 --mode zip
  uv run core/unlim_worker.py --id 1 --wait   # отложенные повторять каждые 30 минут, как Web UI

Коды выхода:
  0 — очередь пуста, работа закончена
  1 — очередь пройдена, часть файлов не скачалась
  2 — куки протухли (auth_expired), нужен новый cookies.json
  3 — Яндекс больше часа не отдаёт файлы (bulk_unavailable и др.), повторить позже
  4 — на локальном диске нет места
  5 — всё доступное скачано, остальные файлы ждут, когда оживут серверы Яндекса
      (в консоли — и когда последние файлы ещё держит другое окно воркера)
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import logging
import math
import os
import re
import shutil
import sqlite3
import stat
import sys
import threading
import time
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.append(_PROJECT_ROOT)

import fs_helpers  # noqa: E402
import unlim_common as uc  # noqa: E402
from file_dates import DateRow, restore_all, restored_line, restored_text, set_file_time  # noqa: E402
from storage_fetch import (  # noqa: E402
    FetchFailure,
    fetch_preview,
    fetch_to_file,
    preview_failure_text,
)
from unlim_common import (  # noqa: E402
    BASE,
    COOKIES_FILE,
    DEFERRED_MARKER,
    DOWNLOAD_DIR,
    LOG_DIR,
    UNLIM_DB_FILE,
    AuthExpiredError,
    CookiesFormatError,
    UnlimError,
    YandexUnavailableError,
    clear_dead_hosts,
    connect_unlim_db,
    count_deferred,
    count_failed,
    count_in_progress,
    ensure_unlim_schema,
    get_sk_uid,
    is_captcha_response,
    is_json_auth_error,
    make_cid,
    make_session as common_make_session,
    reset_failed_files,
    response_trace,
    unlim_tx,
)
from unlim_match import (  # noqa: E402, F401 — реэкспорт для обратной совместимости
    ExtractedItem,
    FetchResult,
    RejectedItem,
    SplitResult,
    _batch_name,
    _batch_size,
    _clean_stem,
    split_by_extracted,
)
from utils import (  # noqa: E402
    APP_VERSION,
    DEFAULT_UNLIM_BATCH,
    EXIT_AUTH,
    EXIT_DEFERRED,
    EXIT_DISK_FULL,
    EXIT_INTERRUPTED,
    EXIT_OUTAGE,
    EXIT_PARTIAL,
    IS_WINDOWS,
    MAX_NAME_LEN,
    TELEGRAM_CHANNEL,
    _strip_long_prefix,
    categorize,
    deferred_round_text,
    ensure_utf8_stdio,
    files_text,
    hhmm,
    human_bytes,
    is_local_disk_error,
    is_sqlite_disk_error,
    keep_awake,
    local_copy_matches,
    local_error_kind,
    name_with_tag,
    path_key,
    preview_path_for,
    previews_enabled,
    remove_preview,
    remove_quiet,
    retry_every_sec,
    sanitize_component,
    scrub_urls,
    to_long_path,
    too_big_for_folder,
    under_webui,
)

# Отдельное имя модуля — тесты подменяют его через monkeypatch
DB_FILE = UNLIM_DB_FILE
LOG_FILE = os.path.join(LOG_DIR, "unlim_worker.log")

EXTRACT_DIR = os.path.join(DOWNLOAD_DIR, "_unlim")
# Временные файлы: ZIP пачек и недокачанные .part режима direct
ZIP_TMP_DIR = os.path.join(DOWNLOAD_DIR, "_unlim_tmp_zips")
# Их имена: w1_4321_file.part, w1_4321_b7.zip(.part); у прежних версий — без номера процесса
_TMP_NAME_RE = re.compile(r"w\d+_(?:\d+_)?(?:file\.part|b\d+\.zip(?:\.part)?)")
# Временный файл старше считаем брошенным: столько один файл не качается
TMP_ABANDONED_SEC = 24 * 3600
MODES = ("direct", "zip")
DEFAULT_MODE = "direct"
BATCH_SIZE = DEFAULT_UNLIM_BATCH
MAX_BATCH_BYTES = 250 * 1024 * 1024  # 250 MB (быстрая подготовка архива без зависаний CDN)
LARGE_FILE_THRESHOLD = 150 * 1024 * 1024  # 150 MB (тяжёлые файлы качаем соло)
MIN_FREE_BYTES = 500 * 1024 * 1024

MAX_ATTEMPTS = 3  # после стольких неудач файл уходит в 'failed', чтобы не крутиться вечно
# Одиночный файл, который сервер раз за разом не отдаёт «по своей вине» (50x/таймаут),
# попытку не сжигает. Но после стольких подряд таких сбоев — сжигаем, иначе последний
# битый файл крутится в очереди бесконечно.
SOLO_SERVER_FAIL_STREAK = 5
# Глобальный предохранитель: столько пачек подряд без единого файла (любая причина) —
# значит, Яндекс не отдаёт архивы вообще. Дальше попытки файлов не сжигаем, ждём
# растущими паузами и через OUTAGE_GIVE_UP_SEC без успеха выходим с кодом 3.
OUTAGE_STREAK_THRESHOLD = 5
# ...и при этом сбои должны затрагивать разные файлы: один и тот же битый файл —
# это не отказ Яндекса, а битый файл (им занимается SOLO_SERVER_FAIL_STREAK)
OUTAGE_MIN_DISTINCT_FILES = 3
OUTAGE_PAUSES_SEC = (30, 60, 120, 300, 600, 900)
OUTAGE_GIVE_UP_SEC = 3600
# 429 от Яндекса: пауза растёт 45 → 90 → 180 … до 10 минут и действует на ВСЕ воркеры
RATE_LIMIT_BASE_PAUSE_SEC = 45
RATE_LIMIT_MAX_PAUSE_SEC = 600
# Дольше общая пауза не бывает (пауза отказа или 429). Запись в базе с более поздним концом
# испорчена: её оставили прежние версии, верившие любому Retry-After
MAX_SHARED_COOLDOWN_SEC = max(OUTAGE_PAUSES_SEC[-1], RATE_LIMIT_MAX_PAUSE_SEC)
# Сервер хранения, не ответивший за STORAGE_READ_TIMEOUT_SEC, считается недоступным
# столько секунд (для всех воркеров); потом его файлы пробуются снова.
# Живые серверы отвечают меньше чем за секунду, молчащие — не отвечают никогда
STORAGE_READ_TIMEOUT_SEC = 10
DEAD_HOST_TTL_SEC = 1800
# Пачка, где все файлы отложены из-за недоступных серверов, — пауза растёт до этой
DEFERRED_MAX_PAUSE_SEC = 30
# Сбои скачивания самого файла, после которых файл откладывается, а не сжигает попытку
_RETRY_FILE_KINDS = ("server_50x", "timeout", "connection")
# Столько подряд проверок «нет места на диске» — выходим с кодом 4
DISK_FULL_GIVE_UP = 10
# Сколько подряд пустых выборок из очереди — и воркер завершает работу
EMPTY_POLLS_BEFORE_EXIT = 3
# Живой воркер раз в минуту продлевает assigned_at своей пачки (heartbeat),
# поэтому зависшей считается пачка без признаков жизни дольше STUCK_TIMEOUT_SEC
HEARTBEAT_EVERY_SEC = 60
STUCK_TIMEOUT_SEC = 900
# Ограничения при распаковке архивов (защита от zip-бомб): пачка — не больше 80 файлов
MAX_ZIP_MEMBERS = 1000
MAX_ZIP_BYTES = 20 * 1024 ** 3
# Хосты Яндекса, которым безопасно передавать авторизованную сессию скачивания
_YANDEX_DOWNLOAD_HOSTS = (
    ".yandex.net", ".yandex.ru", ".yandex.com",
    ".yandex.kz", ".yandex.by", ".yandex.uz", ".yandex.com.tr",
    ".yadi.sk",
)


def _is_yandex_https_url(url: str) -> bool:
    """True, только если URL ведёт по HTTPS на домен Яндекса."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        return False
    return any(host == s.lstrip(".") or host.endswith(s) for s in _YANDEX_DOWNLOAD_HOSTS)


def _is_authenticated_session(s) -> bool:
    """Настоящая сессия requests или сессия с куками (тестовые заглушки без кук не ограничиваем)."""
    return isinstance(s, requests.Session) or bool(getattr(s, "cookies", None))


log = logging.getLogger("unlim_worker")


def _setup_logging() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    logging.basicConfig(filename=LOG_FILE, level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s | %(name)s | %(levelname)s | %(message)s")


# ── БД ──────────────────────────────────────────────────────────────────────


def _tx():
    """Транзакция над текущей DB_FILE (модульная переменная — её подменяют тесты)."""
    return unlim_tx(DB_FILE)


_schema_cache_lock = threading.Lock()
_schema_cache: dict[tuple[str, int, int], tuple[frozenset[str], bool]] = {}


def _invalidate_schema_cache(db_path: str | os.PathLike | None = None) -> None:
    db_key = os.path.abspath(str(db_path or DB_FILE))
    with _schema_cache_lock:
        for k in [k for k in _schema_cache if k[0] == db_key]:
            del _schema_cache[k]


def _schema_info(c) -> tuple[frozenset[str], bool]:
    db_key = os.path.abspath(str(DB_FILE))
    try:
        st_ino = os.stat(db_key).st_ino
    except OSError:
        st_ino = 0
    ver = int(c.execute("PRAGMA schema_version").fetchone()[0])
    key = (db_key, st_ino, ver)
    with _schema_cache_lock:
        hit = _schema_cache.get(key)
    if hit is not None:
        return hit
    cols = frozenset(r[1] for r in c.execute("PRAGMA table_info(unlim_files)"))
    has_meta = c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unlim_meta'"
    ).fetchone() is not None
    info = (cols, has_meta)
    with _schema_cache_lock:
        if len(_schema_cache) > 128:
            _schema_cache.clear()
        _schema_cache[key] = info
    return info


def ensure_attempts_column() -> None:
    """Миграция для старых БД: колонки attempts и storage_host могли отсутствовать."""
    ensure_unlim_schema(DB_FILE)
    _invalidate_schema_cache(DB_FILE)


def _columns(c) -> set[str]:
    return set(_schema_info(c)[0])


def _has_meta(c) -> bool:
    return _schema_info(c)[1]


def check_disk_space(target_dir: str, min_bytes: int = MIN_FREE_BYTES) -> tuple[bool, int]:
    """Проверяет наличие свободного места на целевом диске."""
    try:
        usage = shutil.disk_usage(to_long_path(target_dir))
        return usage.free >= min_bytes, usage.free
    except OSError as e:
        log.warning("не удалось проверить свободное место в %s: %s", target_dir, e)
        return True, -1


def take_batch(worker_id: int, size: int = BATCH_SIZE, max_bytes: int = MAX_BATCH_BYTES,
               exclude_ids: Iterable[str] | None = None) -> list[dict]:
    """Атомарно забирает пачку pending с контролем как количества, так и суммарного веса.

    Если первый файл уже тяжёлый (>= LARGE_FILE_THRESHOLD) или имел сбои (attempts > 0) —
    забирает ровно 1 файл, изолируя проблемные файлы в индивидуальные загрузки.
    exclude_ids — файлы, уже отложенные этим воркером в текущем раунде (без dead_host):
    не крутим их по кругу до следующего раунда.
    """
    skip = set(exclude_ids) if exclude_ids else set()
    with _tx() as c:
        cols = _columns(c)
        has_attempts = "attempts" in cols
        has_assigned = "assigned_at" in cols

        att_col = "COALESCE(attempts, 0) AS attempts" if has_attempts else "0 AS attempts"
        md5_col = "md5" if "md5" in cols else "NULL AS md5"
        md5_col += ", preview_path" if "preview_path" in cols else ", NULL AS preview_path"
        md5_col += ", file_time" if "file_time" in cols else ", NULL AS file_time"
        # Файлы молчащих серверов хранения не берём: зря спросили бы ссылку у Яндекса
        dead_filter = ""
        if "storage_host" in cols and _has_meta(c):
            dead_filter = (
                " AND (storage_host IS NULL OR NOT EXISTS (SELECT 1 FROM unlim_meta m "
                "WHERE m.key = 'dead_host:' || unlim_files.storage_host "
                "AND CAST(m.value AS REAL) > CAST(strftime('%s', 'now') AS REAL)))"
            )
        order_parts = []
        if has_attempts:
            # С именем таблицы: просто attempts — это COALESCE из SELECT, а для него индекса нет,
            # и каждая пачка сортировала бы всю очередь, пока остальные воркеры ждут базу
            order_parts.append("unlim_files.attempts ASC")
        if has_assigned:
            order_parts.append("assigned_at ASC NULLS FIRST")
        order_parts.append("rowid ASC")

        params: list = []
        skip_sql = ""
        if skip and len(skip) <= 500:
            skip_list = sorted(skip)
            placeholders = ",".join("?" for _ in skip_list)
            skip_sql = f" AND file_id NOT IN ({placeholders})"
            params.extend(skip_list)
        fetch_limit = max(size * 2, 40) + (len(skip) if not skip_sql else 0)
        params.append(fetch_limit)
        rows = list(c.execute(
            f"SELECT file_id, name, size, {md5_col}, {att_col} "
            f"FROM unlim_files WHERE status='pending'{dead_filter}{skip_sql} "
            f"ORDER BY {', '.join(order_parts)} "
            f"LIMIT ?",
            params,
        ))

        items: list[dict] = []
        total_size = 0
        for r in rows:
            if skip and str(r["file_id"]) in skip:
                continue
            file_size = int(r["size"] or 0)
            attempts = int(r["attempts"] or 0)
            item = {"file_id": r["file_id"], "name": r["name"], "size": file_size,
                    "md5": r["md5"], "attempts": attempts, "preview_path": r["preview_path"],
                    "file_time": r["file_time"]}
            # Если первый же файл тяжёлый или уже имел сбои — качаем соло (1 файл)
            if not items and (file_size >= LARGE_FILE_THRESHOLD or attempts > 0):
                items.append(item)
                break
            # Если добавление превысит лимит размера или наткнулись на проблемный файл — останавливаемся
            if items and (total_size + file_size > max_bytes or len(items) >= size or attempts > 0):
                break
            items.append(item)
            total_size += file_size

        if items:
            c.executemany(
                "UPDATE unlim_files SET status='in_progress', worker_id=?, "
                "assigned_at=CURRENT_TIMESTAMP WHERE file_id=?",
                [(worker_id, it["file_id"]) for it in items],
            )
        return items


def _owner_clause(worker_id: int | None) -> tuple[str, tuple]:
    """Ограничение «только своя пачка»: чужой или уже сброшенный recover_stuck файл не трогаем."""
    if worker_id is None:
        return "", ()
    return " AND worker_id=?", (worker_id,)


def _release_to_pending(file_ids: list[str], worker_id: int | None = None) -> None:
    """Возвращает файлы в очередь без сжигания попытки — пачка не собралась, файлы не виноваты.

    Трогает только in_progress: скачанный другим воркером файл никогда не станет pending.
    """
    if not file_ids:
        return
    clause, extra = _owner_clause(worker_id)
    with _tx() as c:
        c.executemany(
            "UPDATE unlim_files SET status='pending', worker_id=NULL "
            f"WHERE file_id=? AND status='in_progress'{clause}",
            [(i, *extra) for i in file_ids],
        )


def mark_done(file_ids: list[str], paths: dict[str, str] | None = None,
              worker_id: int | None = None, dated_ids: set[str] | None = None) -> None:
    """Помечает файлы скачанными; paths — file_id → локальный путь (если известен).

    Оригинал на месте — страховочное превью больше не нужно: оно удаляется (drop_previews).
    Если передан worker_id, обновляем только свою строку (или без владельца), чтобы проснувшийся
    после сна воркер не перетёр local_path, уже скачанный соседом.
    dated_ids — file_id, которым set_file_time только что выставил дату (чтобы restore_dates их не перепроверял).
    """
    if not file_ids:
        return
    paths = paths or {}
    dated_set = dated_ids or set()
    with _tx() as c:
        cols = _columns(c)
        host_reset = ", storage_host=NULL" if "storage_host" in cols else ""
        can_date = "dated" in cols and "file_time" in cols
        dated_sql = ", dated=CASE WHEN ? THEN file_time ELSE dated END" if can_date else ""
        if worker_id is not None and "worker_id" in cols:
            owner_sql = " AND (worker_id=? OR worker_id IS NULL)"
            params = [
                (paths.get(i), *( (1 if i in dated_set else 0,) if can_date else () ), i, worker_id)
                for i in file_ids
            ]
        else:
            owner_sql = ""
            params = [
                (paths.get(i), *( (1 if i in dated_set else 0,) if can_date else () ), i)
                for i in file_ids
            ]
        c.executemany(
            "UPDATE unlim_files SET status='downloaded', local_path=COALESCE(?, local_path), "
            f"downloaded_at=CURRENT_TIMESTAMP, worker_id=NULL, error=NULL{host_reset}{dated_sql} "
            f"WHERE file_id=? AND status <> 'downloaded'{owner_sql}",
            params,
        )
        previews = []
        if "preview_path" in cols:
            for start in range(0, len(file_ids), 500):
                chunk = file_ids[start:start + 500]
                marks = ",".join("?" * len(chunk))
                for row in c.execute(
                    f"SELECT file_id, preview_path FROM unlim_files "
                    f"WHERE file_id IN ({marks}) AND preview_path IS NOT NULL",
                    chunk,
                ):
                    if row[1]:
                        previews.append((row[0], row[1]))
    drop_previews(previews)


# Скачанные файлы с датой от Яндекса, ещё не сверенной с копией (file_dates)
_DATES_TO_CHECK = (
    "status = 'downloaded' AND file_time IS NOT NULL AND local_path IS NOT NULL AND local_path <> '' "
    "AND (dated IS NULL OR dated <> file_time)"
)
DATES_CHUNK = 500


def dates_to_check() -> Iterator[list[DateRow]]:
    """Скачанные фото и видео, чью дату ещё не сверяли с Яндексом, — порциями.

    Порция — короткое соединение и запрос по возрастанию rowid: снимок базы не держится
    весь проход, пока остальные воркеры в неё пишут, и память не растёт с размером базы.
    """
    last = 0
    while True:
        with closing(connect_unlim_db(DB_FILE)) as c:
            rows = c.execute(
                "SELECT rowid, file_id, local_path, size, file_time, downloaded_at FROM unlim_files "
                f"WHERE {_DATES_TO_CHECK} AND rowid > ? ORDER BY rowid LIMIT ?",
                (last, DATES_CHUNK),
            ).fetchall()
        if not rows:
            return
        last = rows[-1]["rowid"]
        yield [DateRow(r["file_id"], r["local_path"], r["size"], r["file_time"], r["downloaded_at"])
               for r in rows]


def mark_dated(items: list[tuple[float | None, str]]) -> None:
    """Дату копии сверили с Яндексом: items — (file_time на момент сверки, file_id)."""
    if not items:
        return
    with _tx() as c:
        c.executemany("UPDATE unlim_files SET dated=? WHERE file_id=?", items)


def restore_dates(say: Callable[[str], None] | None = None) -> int:
    """Возвращает дату с Яндекса фото и видео, скачанным без неё (до 2.8.9 Безлимит дат не ставил).

    Сколько файлов получили дату. Папки «_unlim» нет или она пустая (диск отключён, ещё
    ничего не скачано) — ничего не делает (см. file_dates.restore_all). Никогда не бросает.
    """
    try:
        with closing(connect_unlim_db(DB_FILE)) as c:
            if not {"file_time", "dated"} <= _columns(c):
                return 0
        return restore_all(dates_to_check(), mark_dated, EXTRACT_DIR, say)
    except Exception as e:  # noqa: BLE001 — даты не должны ломать шаг скачивания
        log.warning("даты файлов: %s", e)
        return 0


def sweep_previews() -> int:
    """Удаляет превью уже скачанных файлов. Сколько удалено; никогда не бросает.

    Такие превью остались от прошлых версий или не удалились в прошлый раз (файл
    был открыт в программе просмотра).
    """
    try:
        with closing(connect_unlim_db(DB_FILE)) as c:
            if "preview_path" not in _columns(c):
                return 0
            rows = [(r[0], r[1]) for r in c.execute(
                "SELECT file_id, preview_path FROM unlim_files "
                "WHERE status='downloaded' AND preview_path IS NOT NULL")]
    except Exception as e:  # noqa: BLE001 — уборка не должна мешать скачиванию
        log.warning("уборка превью: %s", e)
        return 0
    return drop_previews(rows)


def sweep_tmp_files() -> int:
    """Удаляет временные файлы, брошенные прошлыми запусками. Сколько удалено; никогда не бросает.

    Остановленный посреди файла процесс за собой не убирает, а перезаписать его файл уже некому:
    в имени номер процесса. Младше суток не трогаем — его может качать другое окно. Файл только
    удаляем, не открывая: после прерванного переноса это бывает вторая ссылка на готовое фото.
    """
    try:
        names = [n for n in os.listdir(to_long_path(ZIP_TMP_DIR)) if _TMP_NAME_RE.fullmatch(n)]
    except OSError:  # папки ещё нет или диск отключён
        return 0
    removed = 0
    for name in names:
        path = to_long_path(os.path.join(ZIP_TMP_DIR, name))
        try:
            st = os.lstat(path)
            if stat.S_ISREG(st.st_mode) and time.time() - st.st_mtime > TMP_ABANDONED_SEC:
                os.remove(path)
                removed += 1
        except OSError as e:
            log.warning("не удалён временный файл %s: %s", name, e)
    return removed


def drop_previews(previews: list[tuple[str, str]]) -> int:
    """Удаляет превью файлов, чьи оригиналы скачаны, и забывает их. Сколько удалено.

    Корень — <папка над _unlim>/_превью, как у Worker._save_preview. Никогда не
    бросает: ошибка уборки не должна ронять скачивание. Неудалённое превью остаётся
    записанным и уберётся при следующем запуске воркера.
    """
    if not previews:
        return 0
    try:
        root = os.path.dirname(EXTRACT_DIR)
        gone, kept = [], []
        for fid, path in previews:
            (gone if remove_preview(path, root) else kept).append((fid, path))
        if gone:
            with _tx() as c:
                c.executemany("UPDATE unlim_files SET preview_path=NULL WHERE file_id=? AND preview_path=?", gone)
        if kept:
            log.warning("не удалено превью: %d (файл занят или лежит не в «_превью»), например %s",
                        len(kept), kept[0][1])
        return len(gone)
    except Exception as e:  # noqa: BLE001 — уборка не должна ронять скачивание
        log.warning("уборка превью: %s", e)
        return 0


def mark_deferred(file_ids: list[str], host: str, error: str, worker_id: int | None = None) -> None:
    """Файлы на молчащем сервере хранения: обратно в очередь без сжигания попытки.

    Сервер записывается в storage_host — пока он в списке молчащих, take_batch эти
    файлы не берёт. assigned_at обновляется, чтобы они вставали в конец очереди.
    """
    if not file_ids:
        return
    text = error if error.startswith(DEFERRED_MARKER) else DEFERRED_MARKER + error
    clause, extra = _owner_clause(worker_id)
    with _tx() as c:
        has_host = "storage_host" in _columns(c)
        host_set = ", storage_host=?" if has_host else ""
        host_arg = (host or None,) if has_host else ()
        c.executemany(
            "UPDATE unlim_files SET status='pending', worker_id=NULL, error=?, "
            f"assigned_at=CURRENT_TIMESTAMP{host_set} "
            f"WHERE file_id=? AND status='in_progress'{clause}",
            [(text[:500], *host_arg, i, *extra) for i in file_ids],
        )


def set_preview_path(file_id: str, path: str) -> None:
    """Запоминает, что для файла сохранено страховочное превью."""
    with _tx() as c:
        if "preview_path" in _columns(c):
            c.execute("UPDATE unlim_files SET preview_path=? WHERE file_id=?", (path, file_id))


def mark_pending(file_ids: list[str], error: str, worker_id: int | None = None) -> None:
    """Возвращает файлы в очередь, сжигая попытку. После MAX_ATTEMPTS — в 'failed',
    иначе воркер будет вечно крутить одну и ту же битую пачку.
    """
    if not file_ids:
        return
    clause, extra = _owner_clause(worker_id)
    with _tx() as c:
        c.executemany(
            "UPDATE unlim_files SET "
            "  attempts = COALESCE(attempts, 0) + 1, "
            "  status = CASE WHEN COALESCE(attempts, 0) + 1 >= ? THEN 'failed' ELSE 'pending' END, "
            "  worker_id = NULL, error = ?, "
            "  assigned_at = CURRENT_TIMESTAMP "
            f"WHERE file_id = ?{clause}",
            [(MAX_ATTEMPTS, error[:500], i, *extra) for i in file_ids],
        )


def mark_failed(file_ids: list[str], error: str, worker_id: int | None = None) -> None:
    """Сразу в 'failed', без повторов: файл не записать в эту папку (имя, FAT32) — Яндекс
    отдаст его и в третий раз, а лягут байты туда же. «Повторить ошибки» вернёт его в очередь."""
    if not file_ids:
        return
    clause, extra = _owner_clause(worker_id)
    with _tx() as c:
        c.executemany(
            "UPDATE unlim_files SET status='failed', attempts=MAX(COALESCE(attempts, 0), ?), "
            f"worker_id=NULL, error=? WHERE file_id=?{clause}",
            [(MAX_ATTEMPTS, error[:500], i, *extra) for i in file_ids],
        )


def heartbeat(file_ids: list[str], worker_id: int) -> None:
    """Продлевает assigned_at своей пачки — признак, что воркер жив и качает."""
    if not file_ids:
        return
    with _tx() as c:
        c.executemany(
            "UPDATE unlim_files SET assigned_at=CURRENT_TIMESTAMP "
            "WHERE file_id=? AND worker_id=? AND status='in_progress'",
            [(i, worker_id) for i in file_ids],
        )


def recover_stuck(worker_id: int | None = None, timeout_sec: int = STUCK_TIMEOUT_SEC) -> int:
    """Возвращает в pending файлы которые в in_progress.
    Если указан worker_id — сразу сбрасывает файлы этого воркера (от прошлого запуска).
    Также сбрасывает любые зависшие в in_progress без heartbeat дольше timeout_sec. Отметка
    «из будущего» (часы компьютера перевели назад) — тоже зависшая: иначе файл ждал бы того времени.
    """
    with _tx() as c:
        recovered = 0
        if worker_id is not None:
            recovered += c.execute(
                "UPDATE unlim_files SET status='pending', worker_id=NULL "
                "WHERE status='in_progress' AND worker_id=?",
                (worker_id,),
            ).rowcount
        recovered += c.execute(
            "UPDATE unlim_files SET status='pending', worker_id=NULL "
            "WHERE status='in_progress' AND ("
            "assigned_at IS NULL OR "
            "ABS(julianday(CURRENT_TIMESTAMP) - julianday(assigned_at)) * 86400 > ?)",
            (timeout_sec,),
        ).rowcount
        return recovered


def reset_failed() -> int:
    """Сбрасывает все 'failed' файлы и попытки обратно в 'pending'."""
    return reset_failed_files(DB_FILE)


def last_downloaded_file(exclude: str = "") -> str | None:
    """Последний скачанный файл (кроме exclude): он только что был на Диске.

    По нему проверяется ответ «такого файла нет» — см. Worker._confirm_gone.
    """
    c = None
    try:
        c = connect_unlim_db(DB_FILE)
        order = "downloaded_at DESC, rowid DESC" if "downloaded_at" in _columns(c) else "rowid DESC"
        row = c.execute(
            f"SELECT file_id FROM unlim_files WHERE status='downloaded' AND file_id<>? ORDER BY {order} LIMIT 1",
            (exclude,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        if c is not None:
            c.close()
    return str(row[0]) if row else None


# ── Общая пауза по лимиту запросов (429) ────────────────────────────────────
# Воркеры — отдельные процессы. Если пауза только у того, кто получил 429,
# остальные продолжают долбить Яндекс и тоже получают 429. Поэтому момент
# окончания паузы хранится в БД и его соблюдают все.


def _ensure_meta(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS unlim_meta (key TEXT PRIMARY KEY, value TEXT)")
    _invalidate_schema_cache(DB_FILE)


def _cooldown_until(value) -> float | None:
    """Конец общей паузы из unlim_meta (epoch) или None, если запись испорчена.

    Испорчена — не число, «inf»/«nan» или конец дальше MAX_SHARED_COOLDOWN_SEC от «сейчас»
    (минута запаса — если часы компьютера перевели назад). Такую запись оставляли версии до 2.8,
    верившие любому Retry-After: «через сутки» держало бы воркеры без дела сутки, а «inf» вдобавок
    никогда не уступил бы новой паузе — общая пауза по 429 для этой базы перестала бы работать.
    """
    try:
        until = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(until) or until - time.time() > MAX_SHARED_COOLDOWN_SEC + 60:
        return None
    return until


def set_shared_cooldown(seconds: float) -> float:
    """Продлевает общую паузу минимум на seconds. Возвращает момент её окончания (epoch).

    Испорченную запись (см. _cooldown_until) не продлевает, а перезаписывает.
    """
    until = time.time() + min(seconds, MAX_SHARED_COOLDOWN_SEC)
    with _tx() as c:
        _ensure_meta(c)
        row = c.execute("SELECT value FROM unlim_meta WHERE key='cooldown_until'").fetchone()
        current = _cooldown_until(row[0]) if row else None
        if current is not None and current >= until:
            return current
        c.execute(
            "INSERT INTO unlim_meta (key, value) VALUES ('cooldown_until', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (repr(until),),
        )
        return until


def shared_cooldown_remaining() -> float:
    """Сколько секунд ещё действует общая пауза (0 — паузы нет). Испорченную запись стирает."""
    c = None
    try:
        c = connect_unlim_db(DB_FILE)
        row = c.execute("SELECT value FROM unlim_meta WHERE key='cooldown_until'").fetchone()
    except sqlite3.Error:  # старая БД без таблицы или недоступна — паузы нет
        return 0.0
    finally:
        if c is not None:
            c.close()
    if not row:
        return 0.0
    until = _cooldown_until(row[0])
    if until is None:
        # Стираем ровно прочитанное: свежую паузу, которую тем временем назначил другой воркер,
        # не трогаем
        with _tx() as c:
            c.execute("DELETE FROM unlim_meta WHERE key='cooldown_until' AND value IS ?", (row[0],))
        return 0.0
    return max(0.0, until - time.time())


# ── Недоступные серверы хранения ────────────────────────────────────────────
# Файл лежит на конкретном сервере хранения (s123klg.storage.yandex.net). После атак
# на дата-центры часть таких серверов молчит: и REST API, и веб-версия ждут ответа
# вечно. Сервер, который однажды не ответил, на DEAD_HOST_TTL_SEC считается
# недоступным для всех воркеров: его файлы откладываются сразу, без ожидания таймаута.


_DEAD_HOST_CACHE_TTL_SEC = 2.0
_dead_host_tls = threading.local()


def _dead_host_cache() -> dict[tuple[str, str], tuple[float, float, int]]:
    cache = getattr(_dead_host_tls, "cache", None)
    if cache is None:
        cache = {}
        _dead_host_tls.cache = cache
    return cache


def mark_host_dead(host: str, ttl: float = DEAD_HOST_TTL_SEC) -> None:
    db_key = os.path.abspath(str(DB_FILE))
    _dead_host_cache().pop((db_key, host), None)
    with _tx() as c:
        _ensure_meta(c)
        c.execute(
            "INSERT INTO unlim_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (f"dead_host:{host}", repr(time.time() + ttl)),
        )


def is_host_dead(host: str) -> bool:
    db_key = os.path.abspath(str(DB_FILE))
    cache = _dead_host_cache()
    key = (db_key, host)
    epoch = uc._dead_hosts_epoch
    now_mono = time.monotonic()
    cached = cache.get(key)
    if cached is not None:
        cached_at, until, cached_epoch = cached
        if cached_epoch == epoch and (now_mono - cached_at) < _DEAD_HOST_CACHE_TTL_SEC:
            return math.isfinite(until) and until > time.time()

    c = None
    try:
        c = connect_unlim_db(DB_FILE)
        row = c.execute("SELECT value FROM unlim_meta WHERE key=?", (f"dead_host:{host}",)).fetchone()
    except sqlite3.Error:  # старая БД без таблицы
        return False
    finally:
        if c is not None:
            c.close()
    if not row:
        until = 0.0
    else:
        try:
            until = float(row[0])
        except (TypeError, ValueError):
            until = 0.0
    if len(cache) > 256:
        cache.clear()
    cache[key] = (now_mono, until, epoch)
    return math.isfinite(until) and until > time.time()


def queue_summary() -> str:
    """Состояние очереди одной строкой — для старта воркера и логов."""
    try:
        with closing(connect_unlim_db(DB_FILE)) as c:
            rows = c.execute(
                "SELECT status, COUNT(*) AS n, COALESCE(SUM(size), 0) AS b FROM unlim_files GROUP BY status"
            ).fetchall()
    except Exception as e:  # noqa: BLE001 — сводка не должна мешать работе
        return f"очередь: нет данных ({e})"
    parts = [f"{r['status']}={r['n']} ({human_bytes(r['b'])})" for r in rows]
    return "очередь: " + (", ".join(parts) if parts else "пусто")


# ── HTTP: подготовка ZIP ────────────────────────────────────────────────────


def make_session(cookies: dict[str, str] | None = None) -> requests.Session:
    return common_make_session(cookies=cookies, cookies_file=COOKIES_FILE)


@dataclass(frozen=True)
class PrepareError:
    """Почему Яндекс не собрал ZIP.

    kind — машинная категория (auth_expired | rate_limit | server_50x | timeout |
    connection | invalid_json | prepare_failed | refused | gone — файла больше нет на Диске),
    text — объяснение для человека.
    str() даёт 'категория | текст': по этому префиксу диагностика Web UI
    распознаёт проблему в логах воркера.
    """

    kind: str
    text: str
    status: int | None = None
    retry_after: float | None = None  # заголовок Retry-After, если Яндекс его прислал

    def __str__(self) -> str:
        return f"{self.kind} | {self.text}"

    @property
    def is_auth(self) -> bool:
        return self.kind == "auth_expired"

    @property
    def is_server_issue(self) -> bool:
        """Сбой на стороне Яндекса или сети — файл не виноват, попытку не сжигаем."""
        return self.kind in ("rate_limit", "server_50x", "timeout", "connection", "refused")

    @property
    def retry_delay(self) -> float:
        """Пауза перед следующей пачкой, сек."""
        if self.kind == "rate_limit":
            return max(RATE_LIMIT_BASE_PAUSE_SEC, self.retry_after or 0)
        if self.kind == "timeout" or self.status == 504:
            return 15
        if self.kind in ("server_50x", "refused"):
            return 10
        return 5


def _retry_after_sec(r) -> float | None:
    """Retry-After в секундах, если Яндекс его прислал числом; не дольше RATE_LIMIT_MAX_PAUSE_SEC.

    Пауза общая для всех воркеров и следующих запусков: «Retry-After: 86400» (или «inf»)
    остановил бы весь безлимит на сутки.
    """
    headers = getattr(r, "headers", None) or {}
    try:
        value = float(headers.get("Retry-After"))
    except (TypeError, ValueError):
        return None
    return min(value, RATE_LIMIT_MAX_PAUSE_SEC) if math.isfinite(value) and value > 0 else None


def _prepare_http_error(r, op: str = "prepare") -> PrepareError:
    """Не-200 ответ models-v2 → PrepareError; op — что просили (для лога)."""
    code = r.status_code
    if code in (401, 403):
        err = PrepareError(
            "auth_expired",
            f"HTTP {code} Unauthorized/Forbidden: авторизация отклонена Яндексом (куки устарели)",
            code,
        )
        log.error(f"{op} {err}")
        return err
    trace = response_trace(r)
    snippet = scrub_urls(r.text[:200])
    if code == 429:
        retry_after = _retry_after_sec(r)
        hint = f", просит подождать {int(retry_after)} с" if retry_after else ""
        err = PrepareError(
            "rate_limit",
            f"HTTP 429 Too Many Requests: Яндекс просит реже обращаться{hint}{trace}. Ответ: {snippet}",
            code, retry_after,
        )
    elif code == 504:
        err = PrepareError("server_50x", f"HTTP 504 Gateway Timeout (сервер Яндекса не успел ответить){trace}", code)
    elif code in (500, 502, 503):
        err = PrepareError("server_50x", f"HTTP {code} (сбой или перегрузка серверов Яндекса): {snippet}{trace}", code)
    else:
        err = PrepareError("prepare_failed", f"HTTP {code}: {snippet}{trace}", code)
    log.warning(f"{op} {err}")
    return err


def _models_v2_post(
    s, sk: str, uid: str, method: str, params: dict, *,
    op: str, timeout: tuple[int, int], timeout_msg: str, allow_404_gone: bool = False,
) -> tuple[dict | None, str, PrepareError | None]:
    """Общий POST к /models-v2 для mpfs/url и mpfs/bulk-download-prepare.

    Возвращает (словарь JSON, trace, None) или (None, trace, PrepareError).
    """
    base_url = getattr(s, "yadisk_base", BASE).rstrip("/")
    body = {
        "sk": sk,
        "connection_id": make_cid(uid),
        "apiMethod": method,
        "requestParams": params,
    }
    try:
        r = s.post(f"{base_url}/models-v2", params={"m": method}, json=body, timeout=timeout)
    except requests.exceptions.Timeout:
        err = PrepareError("timeout", timeout_msg)
        log.warning(f"{op} exc: {err}")
        return None, "", err
    except requests.exceptions.ConnectionError:
        err = PrepareError("connection", "Разрыв соединения со стороны серверов Яндекса (ConnectionError)")
        log.warning(f"{op} exc: {err}")
        return None, "", err
    except Exception as e:
        err = PrepareError("connection", f"Сбой связи с сервером Яндекса: {scrub_urls(e)}")
        log.warning(f"{op} exc: {err}")
        return None, "", err

    trace = response_trace(r)
    if allow_404_gone and r.status_code == 404:
        # Файл удалили или перенесли после сбора списка — или Яндекс отвечает 404 на всё подряд
        err = PrepareError("gone", f"HTTP 404: Яндекс отвечает, что такого файла нет (удалён или "
                                   f"перенесён после сбора списка){trace}", 404)
        log.warning(f"{op} {err}")
        return None, trace, err
    # На частые запросы Яндекс отвечает капчей — это лимит, а не протухшие куки
    if is_captcha_response(r):
        err = PrepareError("rate_limit", f"Яндекс показал капчу: слишком частые запросы (HTTP {r.status_code}){trace}",
                           r.status_code, _retry_after_sec(r))
        log.warning(f"{op} {err}")
        return None, trace, err
    if r.status_code != 200:
        return None, trace, _prepare_http_error(r, op)

    try:
        data = r.json()
    except Exception:
        data = None
    if data is None:
        err = PrepareError("invalid_json", f"Ответ Яндекса не JSON ({scrub_urls(r.text[:200])}){trace}")
        log.warning(f"{op} {err}")
        return None, trace, err
    if not isinstance(data, dict):
        err = PrepareError("prepare_failed", f"Неожиданный формат ответа Яндекса: {type(data).__name__}{trace}")
        log.warning(f"{op} {err}")
        return None, trace, err
    return data, trace, None


def get_preview_url(s, sk, uid, path: str) -> str | None:
    """Свежая ссылка на самое большое превью файла (XXXL, до 1280 px) или None.

    Ссылки в ответе подписаны и живут недолго, поэтому берём их прямо перед скачиванием.
    """
    base_url = getattr(s, "yadisk_base", BASE).rstrip("/")
    body = {"sk": sk, "connection_id": make_cid(uid), "apiMethod": "mpfs/info",
            "requestParams": {"path": path, "meta": "sizes"}}
    try:
        r = s.post(f"{base_url}/models-v2", params={"m": "mpfs/info"}, json=body, timeout=(30, 60))
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception:  # noqa: BLE001 — превью необязательно
        return None
    sizes = ((data or {}).get("meta") or {}).get("sizes") if isinstance(data, dict) else None
    by_name = {x.get("name"): x.get("url") for x in sizes or [] if isinstance(x, dict)}
    url = by_name.get("XXXL") or by_name.get("XXL") or by_name.get("XL")
    if not isinstance(url, str) or not url:
        return None
    return "https:" + url if url.startswith("//") else url


def get_file_url(s, sk, uid, path: str) -> tuple[str | None, PrepareError | None]:
    """Прямая ссылка на оригинал одного файла (mpfs/url) — так качает кнопка «Скачать»
    в веб-версии. Массовое скачивание Яндекс отключил, одиночное — нет.

    Возвращает (ссылка, None) или (None, ошибка). Ссылка живёт недолго — качать сразу.
    Ошибка gone («такого файла нет») — только слова Яндекса: воркер верит им, лишь когда
    ссылки на другие файлы Яндекс в это же время выдаёт (Worker._confirm_gone).
    """
    data, trace, err = _models_v2_post(
        s, sk, uid, "mpfs/url", {"path": path},
        op="url", timeout=(30, 60),
        timeout_msg="Яндекс не выдал ссылку на файл за 60 с (ReadTimeout)",
        allow_404_gone=True,
    )
    if err is not None:
        return None, err
    assert data is not None
    if "error" in data:
        e = data.get("error")
        e_str = scrub_urls((e.get("title") or e.get("id") or str(e)) if isinstance(e, dict) else str(e))
        if is_json_auth_error(e):
            err = PrepareError("auth_expired", f"Яндекс отклонил сессию/sk: {e_str}{trace}")
        else:
            gone = any(t in str(e).lower() for t in ("not found", "notfound", "не найден"))
            err = PrepareError("gone" if gone else "prepare_failed",
                               f"Яндекс не выдал ссылку на файл: {e_str} | ответ: {scrub_urls(str(e)[:200])}{trace}")
    elif not isinstance(data.get("file"), str) or not data["file"]:
        err = PrepareError("prepare_failed",
                           f"В ответе Яндекса нет ссылки на файл | ответ: {scrub_urls(str(data)[:200])}{trace}")
    else:
        url = data["file"]
        if url.startswith("//"):
            url = "https:" + url
        return url, None
    log.warning(f"url {err}")
    return None, err


def prepare_zip(s, sk, uid, paths: list[str]) -> tuple[str | None, PrepareError | None]:
    """Просит Яндекс собрать ZIP из файлов. Возвращает (download_url, None) или (None, ошибка)."""
    data, trace, err = _models_v2_post(
        s, sk, uid, "mpfs/bulk-download-prepare", {"items": paths},
        op="prepare", timeout=(30, 90),
        timeout_msg="Превышено время ожидания ответа от сервера Яндекса (ReadTimeout > 90с)",
    )
    if err is not None:
        return None, err
    assert data is not None
    if "error" in data:
        e = data.get("error")
        e_str = scrub_urls((e.get("title") or e.get("id") or str(e)) if isinstance(e, dict) else str(e))
        if is_json_auth_error(e):
            err = PrepareError("auth_expired", f"Яндекс отклонил сессию/sk: {e_str}{trace}")
        else:
            err = PrepareError("prepare_failed",
                               f"Ошибка сервиса Яндекса: {e_str} | ответ: {scrub_urls(str(e)[:200])}{trace}")
    elif not data.get("download_url"):
        err = PrepareError("prepare_failed",
                           f"В ответе Яндекса отсутствует download_url | ответ: {scrub_urls(str(data)[:200])}{trace}")
    else:
        url = data["download_url"]
        if url.startswith("//"):
            url = "https:" + url
        log.info("prepare OK → %s%s", url.split("?")[0][:120], trace)
        return url, None
    log.warning(str(err))
    return None, err


# ── Скачивание и распаковка ─────────────────────────────────────────────────


def safe_extract_dst(base_dir: str, member_name: str) -> str | None:
    """Куда безопасно распаковать запись архива.

    Отбрасывает всё, что уводит за пределы base_dir: '..', ведущие слэши,
    букву диска ('C:/evil.txt' — os.path.join такой путь просто заменил бы базу).
    Каждый компонент чистится от символов, запрещённых на Windows (':' в именах
    вроде '2024-05-01 12:30:00.jpg' — иначе файл не распакуется никогда).
    Возвращает None, если запись выглядит враждебно или пустой.
    """
    raw = member_name.replace("\\", "/")
    parts = []
    for part in raw.split("/"):
        part = part.strip()
        if not part or part in (".", ".."):
            continue
        if re.fullmatch(r"[A-Za-z]:", part):  # 'C:' — буква диска, не имя
            continue
        parts.append(sanitize_component(part))
    if not parts:
        return None
    dst = os.path.join(base_dir, *parts)
    # Финальная проверка: результат обязан лежать внутри base_dir
    try:
        base_real = path_key(_strip_long_prefix(os.path.realpath(to_long_path(base_dir))))
        dst_real = path_key(_strip_long_prefix(os.path.realpath(to_long_path(dst))))
        if os.path.commonpath([base_real, dst_real]) != base_real:
            return None
    except (OSError, ValueError):
        return None
    return dst


def _name_taken(e: OSError, path: str) -> bool:
    """Ошибка значит «имя уже занято». На месте имени папка — Windows отвечает «нет доступа»."""
    return isinstance(e, FileExistsError) or (isinstance(e, PermissionError) and os.path.lexists(to_long_path(path)))


def _move_no_clobber(src: str, dst: str) -> bool:
    """Переносит src в dst, только если имя dst свободно. False — занято (файлом, папкой, ссылкой).

    Без «проверил, потом перенёс»: воркеры — отдельные процессы, и между проверкой и переносом
    другой воркер мог положить туда своё фото (IMG_0001.JPG бывает у многих камер). Windows:
    os.rename сам отказывает, если dst есть. Linux и macOS: rename молча затирает, а жёсткая
    ссылка — нет, поэтому link, затем unlink. Прерванный перенос оставляет только src: пустой
    заглушки под настоящим именем, как у «занять имя пустым файлом, потом перенести», нет.
    Диски без жёстких ссылок (FAT, exFAT, часть сетевых) — запасной путь _move_claimed.
    """
    s, d = to_long_path(src), to_long_path(dst)
    if IS_WINDOWS:
        for i in range(8):
            try:
                os.rename(s, d)
                return True
            except OSError as e:
                if _name_taken(e, d):
                    return False
                is_sharing = isinstance(e, PermissionError) or getattr(e, "winerror", None) in fs_helpers._WIN_SHARING_ERRORS
                if not is_sharing or i + 1 >= 8:
                    raise
                time.sleep(0.05 * (i + 1))
        return True
    try:
        os.link(s, d)
    except OSError as e:
        if _name_taken(e, d):
            return False
        if e.errno == errno.EXDEV:
            raise
        # Ошибку самого диска (места нет, нет прав) запасной путь получит и покажет так же
        return _move_claimed(s, d)
    remove_quiet(s)
    return True


def _move_claimed(src: str, dst: str) -> bool:
    """Запасной путь для дисков без жёстких ссылок: имя занимается пустым файлом (O_EXCL),
    затем rename. Заглушка живёт доли миллисекунды, при ошибке и Ctrl+C убирается."""
    try:
        os.close(os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except OSError as e:
        if _name_taken(e, dst):
            return False
        raise
    try:
        os.replace(src, dst)
    except BaseException:
        remove_quiet(dst)
        raise
    return True


def _copy_beside(tmp: str, dst: str) -> str:
    """Копия tmp во временный файл в папке dst: перенести между дисками rename не умеет."""
    local = os.path.join(os.path.dirname(dst), ".yadisk-" + os.path.basename(tmp))
    remove_quiet(to_long_path(local))
    try:
        with open(to_long_path(tmp), "rb") as fs, open(to_long_path(local), "xb") as fd:
            shutil.copyfileobj(fs, fd, 1024 * 1024)
    except BaseException:
        remove_quiet(to_long_path(local))
        raise
    return local


def _place_file(tmp: str, dst: str) -> str:
    """Переносит готовый tmp на свободное имя рядом с dst (dst, dst_1 …). Возвращает итоговый путь.

    Занятое имя не затирается никогда — ни файл, ни папка, ни ссылка (см. _move_no_clobber).
    """
    folder, fname = os.path.split(dst)
    src, cand, i = tmp, dst, 0
    try:
        while True:
            try:
                if _move_no_clobber(src, cand):
                    break
            except OSError as e:
                if e.errno != errno.EXDEV or src != tmp:
                    raise
                src = _copy_beside(tmp, dst)  # временная папка на другом диске
                continue
            i += 1
            cand = os.path.join(folder, name_with_tag(fname, f"_{i}", MAX_NAME_LEN))
    finally:
        if src != tmp:
            remove_quiet(to_long_path(src))  # копия, если перенести её не удалось
    if src != tmp:
        remove_quiet(to_long_path(tmp))
    return cand


_NOT_ZIP_CONTENT_TYPES = ("text/html", "application/json", "text/plain")
_ZIP_REDIRECT_CODES = (301, 302, 303, 307, 308)
_MAX_ZIP_REDIRECTS = 5


def _close_response(r) -> None:
    close = getattr(r, "close", None)
    if callable(close):
        close()
    elif hasattr(r, "__exit__"):
        r.__exit__(None, None, None)


def _download_zip(
    s, url: str, zip_path: str, worker_id: int, batch_idx: int,
    on_progress: Callable[[], None] | None = None,
) -> FetchFailure | None:
    """Стримит ZIP во временный .part и атомарно переименовывает. None — успех."""
    tmp = zip_path + ".part"
    t0 = time.monotonic()
    try:
        return _download_zip_to(s, url, tmp, zip_path, worker_id, batch_idx, t0, on_progress)
    finally:
        remove_quiet(to_long_path(tmp))  # и при Ctrl+C: недокачанный архив не остаётся в папке


def _download_zip_to(s, url: str, tmp: str, zip_path: str, worker_id: int, batch_idx: int, t0: float,
                     on_progress: Callable[[], None] | None) -> FetchFailure | None:
    auth = _is_authenticated_session(s)
    if auth and not _is_yandex_https_url(url):
        failure = FetchFailure("refused", f"ссылка на архив ведёт не на HTTPS-хост Яндекса: {scrub_urls(url)}")
        log.error(f"w{worker_id} b{batch_idx} download: {failure}")
        return failure
    tmp_long = to_long_path(tmp)
    zip_long = to_long_path(zip_path)
    r = None
    try:
        cur_url = url
        r = s.get(cur_url, stream=True, timeout=(30, 300), allow_redirects=False)
        for _ in range(_MAX_ZIP_REDIRECTS):
            code = getattr(r, "status_code", None)
            headers = getattr(r, "headers", None) or {}
            loc = (headers.get("Location") or headers.get("location")) if hasattr(headers, "get") else None
            if code not in _ZIP_REDIRECT_CODES or not loc:
                break
            _close_response(r)
            r = None
            next_url = urljoin(cur_url, str(loc))
            try:
                parsed = urlsplit(next_url)
            except ValueError:
                parsed = None
            if parsed is None or parsed.scheme != "https" or not parsed.hostname:
                failure = FetchFailure("refused", f"небезопасный редирект архива: {scrub_urls(next_url)}")
                log.error(f"w{worker_id} b{batch_idx} download: {failure}")
                return failure
            if auth and not _is_yandex_https_url(next_url):
                failure = FetchFailure(
                    "refused",
                    f"редирект архива ведёт не на HTTPS-хост Яндекса: {scrub_urls(next_url)}",
                )
                log.error(f"w{worker_id} b{batch_idx} download: {failure}")
                return failure
            cur_url = next_url
            r = s.get(cur_url, stream=True, timeout=(30, 300), allow_redirects=False)
        if getattr(r, "status_code", None) in _ZIP_REDIRECT_CODES:
            failure = FetchFailure("refused", f"слишком много редиректов при скачивании архива (HTTP {r.status_code})")
            log.error(f"w{worker_id} b{batch_idx} download: {failure}")
            return failure
        cur_resp = r
        r = None
        ctx = cur_resp if hasattr(cur_resp, "__enter__") else closing(cur_resp)
        with ctx:
            cur_resp.raise_for_status()
            headers = getattr(cur_resp, "headers", {}) or {}
            trace = response_trace(cur_resp)
            ctype = (headers.get("Content-Type") or "").lower()
            if any(t in ctype for t in _NOT_ZIP_CONTENT_TYPES):
                # Яндекс отдал страницу/JSON вместо архива: так выглядит «функция отключена»
                snippet = next(iter(cur_resp.iter_content(512)), b"")[:200]
                return FetchFailure(
                    "not_zip",
                    f"вместо ZIP пришёл {ctype.split(';')[0]}: {snippet.decode('utf-8', 'replace')!r}{trace}",
                )
            try:
                content_len = int(headers.get("Content-Length", 0) or 0)
            except (TypeError, ValueError):
                content_len = 0
            content_encoded = bool(headers.get("Content-Encoding"))
            log.info("w%d b%d: архив %s%s, качаю%s", worker_id, batch_idx,
                     ctype.split(";")[0] or "без типа",
                     f" {human_bytes(content_len)}" if content_len else "", trace)
            written = 0
            last_log = time.monotonic()
            with open(tmp_long, "wb") as f:
                for chunk in cur_resp.iter_content(1024 * 1024):
                    if not chunk:
                        continue
                    f.write(chunk)
                    written += len(chunk)
                    now = time.monotonic()
                    if now - last_log >= 6.0:
                        last_log = now
                        total_str = f" / {human_bytes(content_len)}" if content_len > 0 else ""
                        print(f"[w{worker_id}] b{batch_idx}: качаю архив {human_bytes(written)}{total_str}...", flush=True)
                        if on_progress:
                            on_progress()
        if content_len and not content_encoded and written != content_len:
            return FetchFailure(
                "connection", f"архив оборвался: скачано {written} байт из {content_len}{trace}",
            )
        fs_helpers.replace_with_retry(tmp_long, zip_long)
        if not zipfile.is_zipfile(zip_long):
            with open(zip_long, "rb") as f:
                head = f.read(200)
            remove_quiet(zip_long)
            return FetchFailure("not_zip", f"скачанный файл не ZIP (первые байты: {head!r})")
        dur = max(0.001, time.monotonic() - t0)
        log.info("w%d b%d: архив скачан %s за %.1f с (%s/с)", worker_id, batch_idx,
                 human_bytes(written), dur, human_bytes(written / dur))
        return None
    except requests.exceptions.HTTPError as e:
        resp = getattr(e, "response", None)
        code = getattr(resp, "status_code", None)
        trace = response_trace(resp) if resp is not None else ""
        # В тексте исключения — подписанная ссылка на архив: её в журналы не пишем
        if code == 429:
            failure = FetchFailure("rate_limit", f"HTTP 429 при скачивании архива: {scrub_urls(e)}{trace}")
        elif code is not None and code >= 500:
            failure = FetchFailure("server_50x", f"HTTP {code} при скачивании архива: {scrub_urls(e)}{trace}")
        else:
            failure = FetchFailure("refused", f"HTTP {code} при скачивании архива: {scrub_urls(e)}{trace}")
    except requests.exceptions.Timeout as e:
        failure = FetchFailure("timeout", f"таймаут при скачивании архива: {scrub_urls(e)}")
    except requests.exceptions.ConnectionError as e:
        failure = FetchFailure("connection", f"обрыв соединения при скачивании архива: {scrub_urls(e)}")
    except OSError as e:
        if isinstance(e, requests.RequestException):  # сетевые сбои requests — тоже OSError
            failure = FetchFailure("connection", f"обрыв при скачивании архива: {scrub_urls(e)}")
        else:
            failure = FetchFailure("local_disk", f"ошибка записи архива: {e}")
    except Exception as e:
        failure = FetchFailure("connection", f"сбой скачивания архива: {scrub_urls(e)}")
    finally:
        if r is not None:
            _close_response(r)
    log.error(f"w{worker_id} b{batch_idx} download: {failure}")
    return failure


def _extract_part_path(dst: str, worker_id: int) -> str:
    """Временный файл распаковки рядом с dst — свой у каждого воркера (и процесса).

    Имя только по dst было общим: два воркера, распаковывавшие одноимённые фото из разных
    архивов, писали в один файл, и одно из фото записывалось смесью байтов.
    """
    return os.path.join(os.path.dirname(dst), f".yadisk-w{worker_id}-{os.getpid()}.part")


def _same_as_member(path: str, m: zipfile.ZipInfo) -> str:
    """MD5 файла на этом месте, если это та же запись архива: тот же размер и CRC32 (его хранит
    сам ZIP). Иначе пусто.

    Только по имени и размеру нельзя: «IMG_0001.JPG» того же размера бывает и другим фото.
    """
    crc, md5 = 0, hashlib.md5(usedforsecurity=False)
    try:
        local = to_long_path(path)
        if not os.path.isfile(local) or os.path.getsize(local) != m.file_size:
            return ""
        with open(local, "rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                crc = zlib.crc32(block, crc)
                md5.update(block)
    except OSError:
        return ""
    return md5.hexdigest() if crc == m.CRC else ""


class _ZipLimitExceeded(Exception):
    """Архив превысил допустимый суммарный объём распаковки."""


class _LimitedReader:
    """Обёртка над потоком ZIP: следит за объёмом распакованных байт и считает их MD5."""

    def __init__(self, stream, remaining: int):
        self._stream = stream
        self._remaining = remaining
        self.read_bytes = 0
        self.md5 = hashlib.md5(usedforsecurity=False)

    def read(self, size: int = -1) -> bytes:
        chunk = self._stream.read(size)
        if not chunk:
            return chunk
        self.read_bytes += len(chunk)
        if self.read_bytes > self._remaining:
            raise _ZipLimitExceeded(f"превышен лимит распаковки архива ({human_bytes(MAX_ZIP_BYTES)})")
        self.md5.update(chunk)
        return chunk


def _extract_zip(zip_path: str, worker_id: int, batch_idx: int) -> FetchResult:
    """Распаковывает архив в EXTRACT_DIR."""
    extracted: list[ExtractedItem] = []
    rejected: list[RejectedItem] = []
    total_bytes = 0
    uncompressed_total = 0
    reused = 0
    errors = 0
    try:
        with zipfile.ZipFile(to_long_path(zip_path)) as zf:
            members = [m for m in zf.infolist() if not m.is_dir()]
            if len(members) > MAX_ZIP_MEMBERS:
                msg = f"в архиве слишком много файлов ({len(members)} > {MAX_ZIP_MEMBERS})"
                log.error(f"w{worker_id} b{batch_idx} bad zip: {msg}")
                return FetchResult([], 0, FetchFailure("bad_zip", msg))
            for m in members:
                if m.file_size < 0 or uncompressed_total + m.file_size > MAX_ZIP_BYTES:
                    msg = f"архив превышает допустимый размер распаковки ({human_bytes(MAX_ZIP_BYTES)})"
                    log.error(f"w{worker_id} b{batch_idx} bad zip: {msg}")
                    return FetchResult(extracted, total_bytes, FetchFailure("bad_zip", msg), tuple(rejected))
                dst = safe_extract_dst(EXTRACT_DIR, m.filename)
                if dst is None:
                    log.warning(f"w{worker_id} пропускаю опасное имя в архиве: {m.filename!r}")
                    errors += 1
                    continue
                tmp = _extract_part_path(dst, worker_id)
                try:
                    if md5 := _same_as_member(dst, m):
                        extracted.append(ExtractedItem(os.path.basename(m.filename), m.file_size, dst, md5, True))
                        total_bytes += m.file_size
                        uncompressed_total += m.file_size
                        reused += 1
                        continue
                    os.makedirs(to_long_path(os.path.dirname(dst) or "."), exist_ok=True)
                    # Сначала во временный файл: оборванная распаковка (CRC, место, Ctrl+C) не оставит
                    # обрезанное фото под настоящим именем. Другой файл с тем же именем не затираем.
                    # Старый временный — прочь, а новый только создаём ("xb"): прерванный перенос мог
                    # оставить его жёсткой ссылкой на готовое фото, и запись поверх испортила бы фото
                    remove_quiet(to_long_path(tmp))
                    with zf.open(m) as src, open(to_long_path(tmp), "xb") as f:
                        reader = _LimitedReader(src, MAX_ZIP_BYTES - uncompressed_total)
                        shutil.copyfileobj(reader, f, 1024 * 1024)
                    uncompressed_total += reader.read_bytes
                    dst = _place_file(tmp, dst)
                    extracted.append(ExtractedItem(os.path.basename(m.filename), m.file_size, dst,
                                                   reader.md5.hexdigest()))
                    total_bytes += m.file_size
                except _ZipLimitExceeded as e:
                    remove_quiet(to_long_path(tmp))
                    log.error(f"w{worker_id} b{batch_idx} bad zip: {e}")
                    return FetchResult(extracted, total_bytes, FetchFailure("bad_zip", str(e)), tuple(rejected))
                except BaseException as e:
                    remove_quiet(to_long_path(tmp))
                    if not isinstance(e, Exception):
                        raise
                    if not isinstance(e, OSError):
                        errors += 1
                        log.warning(f"w{worker_id} extract {m.filename}: {e}")
                        continue
                    if is_local_disk_error(e):
                        if local_error_kind(e) == "local_file":
                            # Имя или размер не подходят этой папке (длинный путь, FAT32): виноват
                            # этот файл, а не диск — остальные записи архива распаковываем дальше
                            log.warning(f"w{worker_id} b{batch_idx} extract {m.filename}: {e}")
                            rejected.append(RejectedItem(os.path.basename(m.filename), m.file_size,
                                                         f"local_file | ошибка записи при распаковке: {e}"))
                            continue
                        # Место/права — дальше распаковывать бессмысленно, и файлы не виноваты
                        log.error(f"w{worker_id} b{batch_idx} extract {m.filename}: {e}")
                        return FetchResult(extracted, total_bytes,
                                           FetchFailure("local_disk", f"ошибка записи при распаковке: {e}"),
                                           tuple(rejected))
                    errors += 1
                    log.warning(f"w{worker_id} extract {m.filename}: {e}")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error) as e:
        log.error(f"w{worker_id} b{batch_idx} bad zip: {e}")
        return FetchResult(extracted, total_bytes, FetchFailure("bad_zip", f"архив повреждён: {e}"), tuple(rejected))
    except OSError as e:
        log.error(f"w{worker_id} b{batch_idx} zip io: {e}")
        kind = local_error_kind(e) if is_local_disk_error(e) else "bad_zip"
        return FetchResult(extracted, total_bytes, FetchFailure(kind, f"ошибка чтения архива: {e}"), tuple(rejected))
    log.info("w%d b%d: в архиве %d файлов, распаковано %d (%s), уже были %d, не записать %d, ошибок %d",
             worker_id, batch_idx, len(members), len(extracted) - reused,
             human_bytes(total_bytes), reused, len(rejected), errors)
    return FetchResult(extracted, total_bytes, None, tuple(rejected))


def download_and_extract(
    s, url: str, worker_id: int, batch_idx: int,
    on_progress: Callable[[], None] | None = None,
) -> FetchResult:
    """Качает ZIP пачки и распаковывает.

    Возвращает FetchResult(распакованные ExtractedItem(имя, размер, dst), суммарные байты, причина сбоя).
    """
    try:
        os.makedirs(to_long_path(ZIP_TMP_DIR), exist_ok=True)
        os.makedirs(to_long_path(EXTRACT_DIR), exist_ok=True)
    except OSError as e:  # диск отключили посреди скачивания
        return FetchResult([], 0, FetchFailure("local_disk", f"не создать папку для файлов: {e}"))
    # Номер процесса — чтобы два окна с одним номером воркера не писали в один файл
    zip_path = os.path.join(ZIP_TMP_DIR, f"w{worker_id}_{os.getpid()}_b{batch_idx}.zip")
    failure = _download_zip(s, url, zip_path, worker_id, batch_idx, on_progress)
    if failure is not None:
        return FetchResult([], 0, failure)
    try:
        return _extract_zip(zip_path, worker_id, batch_idx)
    finally:
        remove_quiet(to_long_path(zip_path))


def download_file(
    s, url: str, dst: str, expected_size: int = 0, worker_id: int = 0,
    on_progress: Callable[[], None] | None = None,
    expected_md5: str | None = None,
    host_is_dead: Callable[[str], bool] | None = None,
) -> tuple[str, FetchFailure | None]:
    """Стримит один файл во временный .part и переносит в dst (режим direct).

    Возвращает (итоговый путь, None) или ("", причина сбоя). Итоговый путь получает
    суффикс _1, если файл с таким именем уже лежит в папке: чужой файл не затираем.
    Редирект на сервер хранения и молчащие серверы разбирает storage_fetch.fetch_to_file.
    """
    name = os.path.basename(dst)
    if _is_authenticated_session(s) and not _is_yandex_https_url(url):
        failure = FetchFailure("refused", f"ссылка ведёт не на HTTPS-хост Яндекса: {scrub_urls(url)}")
        log.error(f"w{worker_id} {name}: {failure}")
        return "", failure
    # Номер процесса — чтобы два окна с одним номером воркера не писали в один файл
    tmp = os.path.join(ZIP_TMP_DIR, f"w{worker_id}_{os.getpid()}_file.part")
    tmp_long = to_long_path(tmp)
    t0 = time.monotonic()
    last_log = time.monotonic()

    def progress(written: int, total: int) -> None:
        nonlocal last_log
        now = time.monotonic()
        if now - last_log >= 6.0:
            last_log = now
            total_str = f" / {human_bytes(total)}" if total > 0 else ""
            print(f"[w{worker_id}] качаю {name}: {human_bytes(written)}{total_str}...", flush=True)
            if on_progress:
                on_progress()

    try:
        try:
            os.makedirs(to_long_path(ZIP_TMP_DIR), exist_ok=True)
        except OSError as e:  # диск отключили посреди скачивания
            written, failure = 0, FetchFailure("local_disk", f"не создать папку для файлов: {e}")
        else:
            # Старый .part — прочь до записи: прерванный перенос (link без unlink) мог оставить его
            # жёсткой ссылкой на готовое фото, и запись поверх испортила бы фото
            remove_quiet(tmp_long)
            written, _host, failure = fetch_to_file(
                s, url, tmp_long,
                expected_size=expected_size or None,
                expected_md5=expected_md5,
                host_is_dead=host_is_dead,
                storage_timeout=STORAGE_READ_TIMEOUT_SEC,
                on_progress=progress,
            )
        if failure is None:
            try:
                os.makedirs(to_long_path(os.path.dirname(dst) or "."), exist_ok=True)
                final = _place_file(tmp, dst)
            except OSError as e:
                failure = FetchFailure(local_error_kind(e), f"ошибка записи файла: {e}")
            else:
                dur = max(0.001, time.monotonic() - t0)
                log.info("w%d: %s скачан %s за %.1f с (%s/с)", worker_id, name,
                         human_bytes(written), dur, human_bytes(written / dur))
                return final, None
    finally:
        remove_quiet(tmp_long)  # после успешного переноса его уже нет
    (log.info if failure.is_storage else log.error)(f"w{worker_id} {name}: {failure}")
    return "", failure


# ── Цикл воркера (сопоставление вынесено в unlim_match.py) ──────────────────


# Категория сбоя → как объяснить человеку серию одинаковых отказов
_OUTAGE_TEXT = {
    "rate_limit": ("rate_limit",
                   "Яндекс ограничивает частоту запросов (HTTP 429). Функция не отключена, просто нужно "
                   "обращаться реже. Если повторяется, оставьте 1–2 воркера."),
    "server": ("server_50x",
               "Серверы Яндекса сбоят или перегружены (ошибки 50x, таймауты, обрывы связи)."),
    "refused": ("bulk_unavailable",
                "Похоже, Яндекс ограничил скачивание на своей стороне."),
}


def _failure_cause(kind: str) -> str:
    if kind == "rate_limit":
        return "rate_limit"
    if kind in ("server_50x", "timeout", "connection"):
        return "server"
    return "refused"  # not_zip, refused, prepare_failed, invalid_json, bad_zip, missing


class Worker:
    """Один процесс-воркер: берёт пачки из очереди, пока очередь не опустеет."""

    def __init__(self, worker_id: int, batch_size: int = BATCH_SIZE, mode: str = DEFAULT_MODE):
        if mode not in MODES:
            raise ValueError(f"неизвестный режим {mode!r}, допустимы: {', '.join(MODES)}")
        self.id = worker_id
        self.mode = mode
        self.target_batch = max(1, batch_size)
        self.batch_size = self.target_batch  # адаптивно уменьшается при сбоях
        self.session: requests.Session | None = None
        self.sk = ""
        self.uid = ""
        self.batch_idx = 0
        self.total_files = 0
        self.total_bytes = 0
        # file_id → сколько раз подряд сервер не отдал этот одиночный файл «по своей вине»
        self._solo_streak: dict[str, int] = {}
        # Подряд идущие пачки без единого файла (любая причина) — предохранитель
        self._fail_streak = 0
        self._streak_files: set[str] = set()
        self._streak_causes: Counter[str] = Counter()
        self._rate_limit_streak = 0
        self._cooldown_said_at = 0.0
        self._last_success_at = time.monotonic()
        # На какой файл последний запрос ссылки (mpfs/url) вернул ссылку; None — последний запрос
        # не удался. Пока Яндекс выдаёт ссылки, его «файла нет» про другой файл — правда (_confirm_gone)
        self._last_link: str | None = None
        self._disk_full_streak = 0
        self._deferred_streak = 0  # пачки подряд, целиком отложенные (direct)
        self.previews = 0  # сохранено страховочных превью за запуск
        self._last_heartbeat = 0.0
        self._current_ids: list[str] = []
        # Файлы, отложенные этим воркером в текущем раунде (без dead_host) — не берём их повторно
        self._deferred_this_round: set[str] = set()

    def say(self, msg: str) -> None:
        print(f"[w{self.id}] {msg}", flush=True)

    # ── авторизация ──

    def authorize(self) -> None:
        try:
            self.session = make_session()
        except CookiesFormatError as e:
            self.say(f"auth_expired | {e}")
            self._exit(EXIT_AUTH)
        except (ValueError, OSError) as e:  # битый JSON, не тот файл, нет прав на чтение
            self.say(f"auth_expired | Не получается прочитать cookies.json ({e}). "
                     f"Обновите доступ к Безлимиту в «Настройках».")
            self._exit(EXIT_AUTH)
        try:
            self.sk, self.uid = get_sk_uid(self.session)
        except AuthExpiredError as e:
            self.say(f"auth_expired | КРИТИЧЕСКАЯ ОШИБКА: {e}")
            self.say("Куки устарели. Обновите cookies.json в Web UI или браузере.")
            self._exit(EXIT_AUTH)
        except YandexUnavailableError as e:
            self.say(f"server_50x | Яндекс не отвечает, вход проверить не удалось: {e}. Повторю позже.")
            self._exit(EXIT_OUTAGE)
        except UnlimError as e:
            # Страница пришла без sk/uid: капча или новая вёрстка — не падение с кодом 1
            self.say(f"server_50x | Не удалось войти в веб-версию Диска: {e}. Повторю позже.")
            self._exit(EXIT_OUTAGE)
        self.say("авторизован в веб-версии Диска")

    def _refresh_auth_state(self) -> str:
        """Обновляет sk: 'ok' — сессия жива, 'expired' — куки отклонены, 'unavailable' — сбой сети/капча."""
        try:
            self.sk, self.uid = get_sk_uid(self.session)
            return "ok"
        except AuthExpiredError:
            return "expired"
        except Exception as e:
            log.warning("w%d: не удалось обновить sk (сеть/капча): %s", self.id, e)
            return "unavailable"

    def _refresh_auth(self) -> bool:
        """sk живёт недолго — после сбоя обновляем. True, если сессия по кукам не отклонена."""
        return self._refresh_auth_state() != "expired"

    # ── основной цикл ──

    def run(self) -> int:
        empty_polls = 0
        while True:
            wait = shared_cooldown_remaining()
            if wait > 0:
                if time.monotonic() - self._cooldown_said_at > 60:
                    self._cooldown_said_at = time.monotonic()
                    self.say(f"rate_limit | общая пауза по лимиту Яндекса (429): жду ещё {int(wait)} с")
                time.sleep(min(wait, 30))
                continue
            batch = take_batch(self.id, self.batch_size, exclude_ids=self._deferred_this_round)
            if not batch:
                if empty_polls == 0:
                    # Соседний воркер мог упасть посреди пачки — забираем его зависшие строки
                    try:
                        if recover_stuck() > 0:
                            continue
                    except sqlite3.Error:
                        pass
                empty_polls += 1
                if empty_polls >= EMPTY_POLLS_BEFORE_EXIT:
                    break
                time.sleep(5)
                continue
            empty_polls = 0
            self.batch_idx += 1
            self._process(batch)

        self._cleanup()
        self.say(f"ИТОГ: {self.total_files} files / {self.total_bytes / 1e9:.2f} GB")
        deferred = count_deferred(DB_FILE)
        if deferred:
            # Доступное скачано; остальное лежит на молчащих серверах — повторит Rescue
            self.say(f"storage_down | Всё доступное скачано. Ждут, когда серверы хранения Яндекса "
                     f"оживут: {files_text(deferred)}. Попытки не сожжены.")
            return EXIT_DEFERRED
        # Под Web UI файлы остальных воркеров досчитает Rescue, а в консоли здесь было «нет работы»,
        # хотя соседнее окно могли закрыть посреди файла
        held = 0 if under_webui() else count_in_progress(DB_FILE)
        if held:
            self.say(f"Ещё не скачано: {files_text(held)} — их держит другое окно воркера. Если его уже "
                     f"закрыли, через {STUCK_TIMEOUT_SEC // 60} минут они вернутся в очередь.")
            return EXIT_DEFERRED
        failed = count_failed(DB_FILE)
        if failed:
            # Очередь пройдена, но часть файлов так и не скачалась — код 1, как у Диска
            self.say(f"Очередь пройдена, не скачалось: {files_text(failed)} (см. «Подробнее» в интерфейсе)")
            return EXIT_PARTIAL
        self.say("нет работы, выход")
        return 0

    def _process(self, batch: list[dict]) -> None:
        ids = [it["file_id"] for it in batch]
        self._current_ids = ids

        # Место проверяем ДО запроса к Яндексу — иначе просим собрать архив впустую
        if not self._has_disk_space(batch):
            _release_to_pending(ids, self.id)
            self._disk_full_streak += 1
            if self._disk_full_streak >= DISK_FULL_GIVE_UP:
                self.say(f"local_disk | Выход: на диске нет места ({DISK_FULL_GIVE_UP} проверок подряд). "
                         f"Освободите место и запустите снова.")
                self._exit(EXIT_DISK_FULL)
            time.sleep(30)
            return

        total = sum(_batch_size(it) for it in batch)
        max_att = max((int(it.get("attempts") or 0) for it in batch), default=0)
        log.info("w%d b%d: пачка %d файлов, %s, попыток у худшего %d", self.id, self.batch_idx,
                 len(batch), human_bytes(total), max_att)

        if self.mode == "direct":
            self._process_direct(batch)
        else:
            self._process_zip(batch)

    def _process_zip(self, batch: list[dict]) -> None:
        ids = [it["file_id"] for it in batch]
        t_prep = time.monotonic()
        url, err = prepare_zip(self.session, self.sk, self.uid, ids)
        if err is not None and err.is_auth:
            # sk живёт несколько часов: при 401/403 обновляем и пробуем ещё раз, не засчитывая отказ
            old_sk = self.sk
            if self._refresh_auth() and self.sk != old_sk:
                url, err = prepare_zip(self.session, self.sk, self.uid, ids)
        if err is not None:
            self._on_prepare_failed(batch, err)
            return
        log.info("w%d b%d: Яндекс собрал архив за %.1f с", self.id, self.batch_idx, time.monotonic() - t_prep)

        start = time.monotonic()
        result = download_and_extract(self.session, url, self.id, self.batch_idx, on_progress=self._heartbeat)
        self._on_downloaded(batch, result, time.monotonic() - start)

    def _process_direct(self, batch: list[dict]) -> None:
        """Качает пачку по одному файлу через прямые ссылки (mpfs/url), без ZIP.

        Каждый файл помечается скачанным сразу — прерванная пачка не теряет готовое.
        После первого сбоя остаток пачки возвращается в очередь без сжигания попыток.
        """
        ids = [str(it["file_id"]) for it in batch]
        start = time.monotonic()
        files_before, bytes_before = self.total_files, self.total_bytes
        deferred = 0
        failed = False
        # rejected — файл не записать в эту папку: он сразу в ошибках, пачка идёт дальше
        for idx, item in enumerate(batch):
            if idx and shared_cooldown_remaining() > 0:
                # Другой воркер поймал 429 — остаток вернём, общий цикл выждет паузу
                _release_to_pending(ids[idx:], self.id)
                break
            outcome = self._fetch_one(item, ids[idx + 1:])
            self._heartbeat()  # мелкие файлы качаются быстрее, чем срабатывает on_progress
            if outcome == "rejected":
                continue
            if outcome == "failed":
                failed = True
                break
            if outcome == "deferred":
                deferred += 1
        done = self.total_files - files_before
        done_bytes = self.total_bytes - bytes_before
        tail = f", отложено {deferred}: их серверы хранения не отвечают" if deferred else ""
        if done:
            self._deferred_streak = 0
            dur = time.monotonic() - start
            mbps = (done_bytes / 1e6) / max(0.1, dur)
            self.say(f"batch {self.batch_idx}: ✓ {done}/{len(batch)} files / "
                     f"{done_bytes / 1e9:.2f} GB ({mbps:.1f} MB/s, {int(dur)}s{tail})")
        elif deferred and not failed:
            self._on_all_deferred(deferred)

    def _fetch_one(self, item: dict, rest: list[str]) -> str:
        """Один файл режима direct: 'done' | 'deferred' | 'rejected' | 'failed'.

        deferred — сервер хранения файла недоступен: файл вернулся в очередь без
        сжигания попытки, пачка продолжается. rejected — файл не записать в эту папку
        (длинное имя, FAT32): он сразу в ошибках, пачка продолжается. failed — сбой уже
        обработан, а rest (не начатый остаток пачки) возвращён в очередь до обработки:
        она может завершить процесс.
        """
        fid = str(item["file_id"])
        name = sanitize_component(os.path.basename(str(item.get("name") or fid)))
        dst = os.path.join(EXTRACT_DIR, name)
        expected = _batch_size(item)
        if expected > 0 and local_copy_matches(dst, expected, item.get("md5")):
            # Уже лежит в папке (прошлый запуск или архив) — второй раз не качаем. По MD5, а не
            # только по имени и размеру: «IMG_0001.JPG» того же размера бывает и другим фото
            mark_done([fid], {fid: dst}, worker_id=self.id)
            self._on_file_done(fid, expected)
            return "done"
        if why := too_big_for_folder(EXTRACT_DIR, expected):
            mark_failed([fid], f"local_file | {why}", self.id)
            self.say(f"batch {self.batch_idx}: ⚠️ Файл {name} не скачиваю: {why}")
            return "rejected"

        for attempt in range(2):
            url, err = get_file_url(self.session, self.sk, self.uid, fid)
            if err is not None and err.is_auth:
                # sk мог истечь во время долгой работы: обновляем и повторяем сразу без паузы и streak
                old_sk = self.sk
                if self._refresh_auth() and self.sk != old_sk:
                    url, err = get_file_url(self.session, self.sk, self.uid, fid)
            if err is not None and err.kind == "gone":
                err = self._confirm_gone(fid, err)
            else:
                self._last_link = fid if err is None else None
            if err is not None:
                _release_to_pending(rest, self.id)
                self._on_prepare_failed([item], err, f"batch {self.batch_idx}: ⚠️ Яндекс не выдал ссылку на файл {name}")
                return "failed"
            path, failure = download_file(self.session, url, dst, expected, self.id, on_progress=self._heartbeat,
                                          expected_md5=item.get("md5"), host_is_dead=is_host_dead)
            # Обрыв или 50x на самом файле — один быстрый повтор со свежей ссылкой
            if failure is None or failure.kind not in _RETRY_FILE_KINDS or attempt:
                break
            time.sleep(2)
        if failure is not None and failure.kind in _RETRY_FILE_KINDS:
            # Яндекс стабильно не отдаёт файл («no more reliable hosts»): это не вина
            # файла — откладываем до следующего раунда, а не сжигаем попытки
            failure = FetchFailure("storage_down", f"Яндекс не отдал файл после повтора: {failure}", failure.host)
            mark_deferred([fid], failure.host, str(failure), self.id)
            self._deferred_this_round.add(fid)
            self.say(f"batch {self.batch_idx}: ⏳ Файл {name} отложен: {failure}")
            self._save_preview(item, name)
            return "deferred"
        if failure is not None and failure.is_storage:
            mark_deferred([fid], failure.host, str(failure), self.id)
            self._deferred_this_round.add(fid)
            if failure.kind == "storage_down":
                mark_host_dead(failure.host)
                self.say(f"storage_down | Сервер хранения Яндекса {failure.host} не отвечает (файл {name}). "
                         f"Его файлы откладываю на {DEAD_HOST_TTL_SEC // 60} мин, попытки не сжигаю.")
            self._save_preview(item, name)
            return "deferred"
        if failure is not None and failure.is_local_file:
            # Имя или размер не подходят этой папке: повтор ничего не изменит, диск в порядке
            mark_failed([fid], str(failure), self.id)
            self.say(f"batch {self.batch_idx}: ⚠️ Файл {name} не записать в папку: {failure}")
            return "rejected"
        if failure is not None:
            _release_to_pending(rest, self.id)
            if failure.is_local:
                self._on_local_disk_failure([fid], failure)
            else:
                self.say(f"batch {self.batch_idx}: ⚠️ Файл {name} не скачался: {failure}")
                self._on_batch_failed([item], str(failure), failure.is_server_issue, 5, failure.kind)
            return "failed"

        try:
            size = os.path.getsize(to_long_path(path))
        except OSError as e:
            log.warning("w%d: не удалось узнать размер %s: %s", self.id, name, e)
            size = expected
        dated_ok = set_file_time(path, item.get("file_time"))  # дата съёмки, а не время скачивания
        mark_done([fid], {fid: path}, worker_id=self.id, dated_ids={fid} if dated_ok else None)
        self._on_file_done(fid, size)
        return "done"

    def _confirm_gone(self, fid: str, err: PrepareError) -> PrepareError:
        """Яндекс ответил «такого файла нет». Файл правда удалён — или так отвечается всё подряд?

        Удалённым файл считается, только если ссылки на другие файлы Яндекс сейчас выдаёт: на
        прошлый запрос или на последний скачанный файл (он только что был на Диске). Иначе 404 на
        всё подряд (переехал адрес, заглушка на время работ) за три прохода сожгла бы попытки
        всей очереди. Без подтверждения это отказ Яндекса: попытка не сжигается, серия сбоев
        растёт, паузы — как у отказов. Если сама проверка упёрлась в 429 или 50x, причина — она.
        """
        proven = self._last_link not in (None, fid)
        self._last_link = None
        known = None if proven else last_downloaded_file(exclude=fid)
        if known:
            _url, check = get_file_url(self.session, self.sk, self.uid, known)
            if check is None:
                proven, self._last_link = True, known
            elif check.is_auth or check.is_server_issue:
                return check
        if proven:
            return err
        why = ("ссылку на уже скачанный файл он тоже не выдал" if known
               else "проверить не на чем: ни один файл ещё не скачан")
        log.warning("w%d: «файла нет» про %s не подтвердилось: %s", self.id, fid, why)
        return PrepareError("refused", f"Яндекс отвечает, что файла нет, но {why} — похоже на сбой Яндекса, "
                                       f"а не на удалённый файл. Ответ: {err.text}", err.status)

    def _save_preview(self, item: dict, name: str) -> None:
        """Страховочное превью отложенного фото (до 1280 px) в <папка>/_превью/_unlim/.

        Никогда не прерывает скачивание: превью — бонус, оригинал всё равно докачаем.
        """
        if not previews_enabled() or categorize(name) != "photos":
            return
        try:
            old = item.get("preview_path")
            if old and os.path.exists(to_long_path(old)):
                return
            fid = str(item["file_id"])
            url = get_preview_url(self.session, self.sk, self.uid, fid)
            if not url:
                return
            if _is_authenticated_session(self.session) and not _is_yandex_https_url(url):
                log.warning("w%d превью %s: ссылка ведёт не на HTTPS-хост Яндекса (%s) — сессию туда не отправляю",
                            self.id, name, urlsplit(url).hostname)
                return
            # Корень — папка над _unlim (так тесты, подменяя EXTRACT_DIR, не пишут в настоящую)
            dst = preview_path_for(os.path.dirname(EXTRACT_DIR), os.path.join(EXTRACT_DIR, name))
            failure = fetch_preview(self.session, url, to_long_path(dst))
            if failure is not None:
                missing, text = preview_failure_text(failure)
                (log.info if missing else log.warning)("w%d превью %s: %s", self.id, name, text)
                return
            set_preview_path(fid, dst)
            self.previews += 1
            log.info("w%d превью %s сохранено", self.id, name)
        except Exception as e:  # noqa: BLE001 — превью — бонус, сбой не должен ронять воркер
            log.warning("w%d превью %s: %s", self.id, name, scrub_urls(e))

    def _on_all_deferred(self, deferred: int) -> None:
        """Вся пачка — файлы на недоступных серверах хранения. Скорее всего, доступные
        файлы кончились: ждём растущими паузами, через час без успеха выходим с кодом 3."""
        self._deferred_streak += 1
        pause = min(DEFERRED_MAX_PAUSE_SEC, 5 * self._deferred_streak)
        without_success = time.monotonic() - self._last_success_at
        if without_success >= OUTAGE_GIVE_UP_SEC:
            self.say("storage_down | Выход: больше часа доступных файлов нет — оставшиеся лежат на серверах "
                     "хранения Яндекса, которые не отвечают (пострадавшие дата-центры). Попытки не сожжены: "
                     f"файлы скачает следующая попытка. Новости: {TELEGRAM_CHANNEL}")
            self._exit(EXIT_DEFERRED)
        self.say(f"batch {self.batch_idx}: все файлы пачки ({deferred}) на серверах хранения, которые не отвечают. "
                 f"Пауза {pause} с (без успеха {int(without_success // 60)} мин)")
        time.sleep(pause)

    def _heartbeat(self) -> None:
        now = time.monotonic()
        if now - self._last_heartbeat >= HEARTBEAT_EVERY_SEC:
            self._last_heartbeat = now
            try:
                heartbeat(self._current_ids, self.id)
            except Exception as e:
                log.warning(f"w{self.id} heartbeat: {e}")

    # ── обработка исходов ──

    def _on_prepare_failed(self, batch: list[dict], err: PrepareError, headline: str = "") -> None:
        """Яндекс не собрал архив (zip) или не выдал ссылку на файл (direct)."""
        self.say(headline or f"batch {self.batch_idx}: ⚠️ Сбой подготовки архива Яндексом ({len(batch)} файлов)")

        if err.is_auth:
            # 401/403 бывает и при живых куках — когда Яндекс отключил функцию
            # (так было с массовым скачиванием). Проверяем сессию отдельно и только
            # потом печатаем причину: строку «auth_expired |» Web UI показывает как
            # «доступ устарел», и при живых куках она людей обманывает.
            auth_state = self._refresh_auth_state()
            if auth_state == "ok":
                status_txt = f"HTTP {err.status}" if err.status is not None else "JSON auth error"
                err = PrepareError("refused", f"Яндекс отклонил запрос ({status_txt}), "
                                              f"хотя сессия жива: скачивание ограничено на стороне Яндекса", err.status)
            elif auth_state == "unavailable":
                err = PrepareError("server_50x", "Яндекс временно не ответил при перепроверке сессии — "
                                                 "повторю позже", err.status)
            else:
                _release_to_pending([it["file_id"] for it in batch], self.id)
                self.say("auth_expired | КРИТИЧЕСКАЯ ОШИБКА: Авторизация отклонена Яндексом (401/403).")
                self.say("Куки устарели. Обновите cookies.json в Web UI или браузере и перезапустите процесс.")
                self._exit(EXIT_AUTH)
        elif self._refresh_auth_state() == "expired":
            # sk живёт недолго — его обновляем после любого сбоя. Вход на Диск не прошёл
            # (редирект на паспорт) — значит, протухли куки, а не Яндекс отказывает
            _release_to_pending([it["file_id"] for it in batch], self.id)
            self.say("auth_expired | Яндекс больше не пускает по этим кукам. Обновите доступ к Безлимиту "
                     "в «Настройках».")
            self._exit(EXIT_AUTH)
        print(f"             Причина: {err}")
        print(f"             (Статус серверов Яндекса: {TELEGRAM_CHANNEL})")

        self._on_batch_failed(batch, str(err), err.is_server_issue, err.retry_delay, err.kind)

    def _on_downloaded(self, batch: list[dict], result: FetchResult, dur: float) -> None:
        failure = result.failure
        if failure is not None and failure.is_local:
            self._on_local_disk_failure([it["file_id"] for it in batch], failure)
            return

        res = split_by_extracted(batch, result.extracted)
        if res.missing:
            self._drop_lookalikes(batch, res, result.extracted)
        if result.rejected:
            rejected = self._reject_unwritable(batch, res.missing, result.rejected)
            res = res._replace(missing=[fid for fid in res.missing if fid not in rejected])
            if not res.done and not res.missing:
                return  # архив Яндекс отдал, просто эти файлы сюда не записать
            batch = [it for it in batch if str(it["file_id"]) not in rejected]
        if res.done:
            self._on_batch_success(batch, res, dur)
            return

        # Ни один файл не приехал (сбой скачивания/распаковки архива)
        reason = str(failure) if failure else "архив пришёл без нужных файлов"
        self.say(f"batch {self.batch_idx}: ⚠️ Сбой отдачи архива узлом Яндекса ({len(batch)} файлов): {reason}")
        server_issue = failure.is_server_issue if failure else False
        self._on_batch_failed(batch, reason, server_issue, 5, failure.kind if failure else "missing")

    def _drop_lookalikes(self, batch: list[dict], res: SplitResult, extracted: list[ExtractedItem]) -> None:
        """Убирает распакованное, что подошло бы по имени и размеру, но MD5 другой: это другое фото.

        Останься оно в папке под именем нужного, его приняли бы за скачанное там, где сверяют только
        размер. Лежавшее там и до архива не трогаем. Строки пачки ещё наши — чужой копией файл не стал.
        """
        missing, claimed = set(res.missing), set(res.paths.values())
        lost = [{**it, "md5": None} for it in batch if str(it["file_id"]) in missing]
        strays = [it for it in extracted if it.dst and not it.reused and it.dst not in claimed]
        for path in split_by_extracted(lost, strays).paths.values():
            log.warning("w%d b%d: в архиве под именем %s другое фото (MD5 не совпал) — убрано",
                        self.id, self.batch_idx, os.path.basename(path))
            remove_quiet(to_long_path(path))

    def _reject_unwritable(self, batch: list[dict], missing: list[str],
                           rejected: Iterable[RejectedItem]) -> set[str]:
        """Записи архива, которые не записать в эту папку, — сразу в ошибки, как в режиме direct:
        Яндекс отдаст их и в третий раз, а лягут байты туда же. Возвращает их file_id."""
        missing_set = set(missing)
        left = [it for it in batch if str(it["file_id"]) in missing_set]
        failed: set[str] = set()
        for r in rejected:
            ids = split_by_extracted(left, [(r.name, r.size)]).done
            if not ids:
                continue
            mark_failed(ids, r.reason, self.id)
            self.say(f"batch {self.batch_idx}: ⚠️ Файл {r.name} не записать в папку: {r.reason}")
            failed.update(ids)
            left = [it for it in left if str(it["file_id"]) not in failed]
        return failed

    def _on_local_disk_failure(self, ids: list[str], failure: FetchFailure) -> None:
        """Локальный диск (место/права) — Яндекс и файлы ни при чём."""
        self.say(f"batch {self.batch_idx}: ⚠️ {failure}")
        _release_to_pending(ids, self.id)
        self._disk_full_streak += 1
        if self._disk_full_streak >= DISK_FULL_GIVE_UP:
            self.say(f"local_disk | Выход: локальный диск не принимает файлы ({DISK_FULL_GIVE_UP} раз подряд).")
            self._exit(EXIT_DISK_FULL)
        time.sleep(30)

    def _note_success(self) -> None:
        """Яндекс отдал хоть что-то, и файл лёг на диск, — серии сбоев прерваны."""
        self._fail_streak = 0
        self._streak_files.clear()
        self._streak_causes.clear()
        self._rate_limit_streak = 0
        # Только запись файла прерывает серию «диск не принимает». Проверка места перед
        # пачкой — нет: при свободном месте файл может не записываться (права, отключённый
        # диск), и серия обнулялась бы перед каждой пачкой, а файл перекачивался бы вечно
        self._disk_full_streak = 0
        self._last_success_at = time.monotonic()

    def _on_file_done(self, fid: str, size: int) -> None:
        self._note_success()
        self._solo_streak.pop(fid, None)
        self.total_files += 1
        self.total_bytes += size

    def _on_batch_success(self, batch: list[dict], res: SplitResult, dur: float) -> None:
        self._note_success()
        # Пачка прошла — постепенно восстанавливаем размер к целевому
        if self.batch_size < self.target_batch:
            self.batch_size = min(self.target_batch, self.batch_size + 5)

        # Копиям — дата с Яндекса (съёмки или загрузки), а не время распаковки
        times = {str(it.get("file_id")): it.get("file_time") for it in batch}
        dated_ids: set[str] = set()
        for fid, path in res.paths.items():
            if set_file_time(path, times.get(fid)):
                dated_ids.add(fid)
        # Помечаем downloaded ТОЛЬКО те файлы, которые реально нашлись в архиве.
        # Остальные возвращаем в очередь — иначе бэкап «зелёный», а файлов нет.
        mark_done(res.done, res.paths, worker_id=self.id, dated_ids=dated_ids)
        done_set = set(res.done)
        done_bytes = sum(_batch_size(it) for it in batch if str(it.get("file_id")) in done_set)
        self.total_files += len(res.done)
        self.total_bytes += done_bytes
        for fid in res.done:
            self._solo_streak.pop(fid, None)
        if res.missing:
            mark_pending(res.missing, "не найден в распакованном архиве", self.id)
        mbps = (done_bytes / 1e6) / max(0.1, dur)
        tail = f", не приехало {len(res.missing)}" if res.missing else ""
        self.say(f"batch {self.batch_idx}: ✓ {len(res.done)}/{len(batch)} files / "
                 f"{done_bytes / 1e9:.2f} GB ({mbps:.1f} MB/s, {int(dur)}s{tail})")

    def _on_batch_failed(self, batch: list[dict], reason: str, server_issue: bool,
                         delay: float, kind: str = "other") -> None:
        """Пачка не дала ни одного файла. Решает, кто виноват, и что делать дальше."""
        ids = [it["file_id"] for it in batch]
        if kind == "gone" and len(batch) == 1:
            # Файла больше нет на Диске (_confirm_gone проверил, что ссылки на другие файлы Яндекс
            # выдаёт): это не отказ Яндекса и не повод для общей паузы. Иначе несколько удалённых
            # файлов в конце очереди держали бы её «в отказе» часами
            self._burn_attempt(batch[0], reason)
            return
        self._fail_streak += 1
        # Серию «Яндекс не отдаёт» подтверждают новые файлы или сбои на стороне Яндекса.
        # Файл, который уже не скачивался с постоянной ошибкой, — битый файл, а не отказ
        self._streak_files.update(str(it["file_id"]) for it in batch
                                  if server_issue or not int(it.get("attempts") or 0))
        cause = _failure_cause(kind)
        self._streak_causes[cause] += 1

        if cause == "rate_limit":
            # 429: пауза растёт с каждым ответом подряд и действует на все воркеры
            self._rate_limit_streak += 1
            grown = RATE_LIMIT_BASE_PAUSE_SEC * 2 ** (self._rate_limit_streak - 1)
            delay = max(delay, min(RATE_LIMIT_MAX_PAUSE_SEC, grown))
            set_shared_cooldown(delay)
            self.say(f"rate_limit | Яндекс просит реже обращаться (HTTP 429). "
                     f"Общая пауза для всех воркеров: {int(delay)} с")

        outage = (
            self._fail_streak >= OUTAGE_STREAK_THRESHOLD
            and len(self._streak_files) >= OUTAGE_MIN_DISTINCT_FILES
        )
        if outage:
            # Системный отказ: Яндекс не отдаёт архивы по одной причине раз за разом.
            # Попытки файлов не сжигаем, пауза растёт, диагноз — по реальной причине.
            _release_to_pending(ids, self.id)
            self._shrink_batch()
            idx = min(self._fail_streak - OUTAGE_STREAK_THRESHOLD, len(OUTAGE_PAUSES_SEC) - 1)
            pause = max(OUTAGE_PAUSES_SEC[idx], delay)
            if cause == "rate_limit":
                set_shared_cooldown(pause)
            without_success = time.monotonic() - self._last_success_at
            prefix, explain = _OUTAGE_TEXT[self._dominant_cause(cause)]
            streak, what = ("раз подряд не отдал файл", "файлы") if self.mode == "direct" \
                else ("пачек подряд не отдал архив", "архивы")
            self.say(f"{prefix} | Яндекс {self._fail_streak} {streak}. Последняя причина: {reason}")
            self.say(f"{explain} Попытки файлов не сжигаю, пауза {int(pause)} с "
                     f"(без успеха уже {int(without_success // 60)} мин).")
            if without_success >= OUTAGE_GIVE_UP_SEC:
                self.say(f"{prefix} | Выход: Яндекс больше часа не отдаёт {what}. {explain} "
                         f"Запустите скачивание позже. Новости: {TELEGRAM_CHANNEL}")
                self._exit(EXIT_OUTAGE)
            time.sleep(pause)
            return

        if len(batch) > 1:
            # Пачка не собралась — возвращаем в очередь без сжигания попыток
            _release_to_pending(ids, self.id)
            self._shrink_batch()
        elif server_issue:
            self._solo_server_failure(batch[0], reason)
        else:
            # Постоянная ошибка (400, 404 и т.п.) — файл не отдаётся
            self._burn_attempt(batch[0], reason)
        time.sleep(delay)

    # ── вспомогательное ──

    def _dominant_cause(self, last: str) -> str:
        """Чаще всего встречавшаяся причина в текущей серии; при равенстве — последняя."""
        top = max(self._streak_causes.values(), default=0)
        if self._streak_causes.get(last) == top:
            return last
        return self._streak_causes.most_common(1)[0][0] if self._streak_causes else last

    def _shrink_batch(self) -> None:
        """Адаптивно уменьшает пачку при сбоях (25 → 12 → 6 → 1), снижая нагрузку на Яндекс."""
        if self.mode != "zip":
            return  # в direct файлы и так идут по одному: размер пачки нагрузку не меняет
        old = self.batch_size
        self.batch_size = max(1, old // 2)
        if self.batch_size < old:
            self.say(f"снижаю размер пачки: {old} → {self.batch_size} для снижения нагрузки на Яндекс")

    def _burn_attempt(self, item: dict, reason: str) -> None:
        att = int(item.get("attempts") or 0) + 1
        self.say(f"batch {self.batch_idx}: ⚠️ Файл не отдаётся сервером Яндекса → pending (попытка {att}/{MAX_ATTEMPTS})")
        mark_pending([str(item["file_id"])], reason, self.id)

    def _solo_server_failure(self, item: dict, reason: str) -> None:
        """Сервер не отдал одиночный файл по своей вине. Попытку не сжигаем,
        но считаем серию: бесконечно крутить один файл тоже нельзя."""
        fid = str(item["file_id"])
        streak = self._solo_streak.get(fid, 0) + 1
        if streak >= SOLO_SERVER_FAIL_STREAK:
            self._solo_streak.pop(fid, None)
            self._burn_attempt(item, reason)
        else:
            self._solo_streak[fid] = streak
            _release_to_pending([fid], self.id)

    def _has_disk_space(self, batch: list[dict]) -> bool:
        total = sum(_batch_size(it) for it in batch)
        # zip: архив + распакованное + запас; direct: файлы + запас
        need = max(MIN_FREE_BYTES, int(total * (2.5 if self.mode == "zip" else 1.2)))
        ok, free = check_disk_space(DOWNLOAD_DIR, need)
        if ok:
            return True
        free_str = human_bytes(free) if free >= 0 else "неизвестно"
        self.say(f"local_disk | ⚠️ Недостаточно места на диске ({free_str} свободно, нужно ~{human_bytes(need)}). "
                 f"Возвращаю файлы в очередь.")
        return False

    def _exit(self, code: int) -> None:
        self._cleanup()
        sys.exit(code)

    def _cleanup(self) -> None:
        if self.session is not None:
            try:
                self.session.close()  # освобождаем sockets
            except Exception:
                pass
        # Чистим пустую папку для ZIP'ов
        try:
            zip_dir = to_long_path(ZIP_TMP_DIR)
            if os.path.isdir(zip_dir) and not os.listdir(zip_dir):
                os.rmdir(zip_dir)
        except OSError:
            pass


def main() -> int:
    ensure_utf8_stdio()

    ap = argparse.ArgumentParser()
    ap.add_argument("--id", type=int, required=True, help="ID воркера (1, 2, ...)")
    ap.add_argument("--batch", type=int, default=BATCH_SIZE)
    ap.add_argument("--mode", choices=MODES, default=DEFAULT_MODE,
                    help="direct — по одному файлу (работает при отключённых архивах), "
                         "zip — архивами пачек")
    ap.add_argument("--retry-failed", action="store_true", help="Сбросить failed-файлы обратно в pending")
    ap.add_argument("--wait", action="store_true",
                    help="Не выходить, пока есть отложенные файлы: повторять их каждые 30 минут, как Web UI")
    args = ap.parse_args()

    _setup_logging()
    worker = Worker(args.id, args.batch, args.mode)
    mode_text = "по одному файлу" if worker.mode == "direct" else "ZIP-архивами"
    print("=" * 65)
    print(f"  Yandex.Disk Unlim Worker #{worker.id} — by Davron (PXSYS) · v{APP_VERSION}")
    print(f"  Telegram: {TELEGRAM_CHANNEL} (новости о статусе серверов)")
    print(f"  batch={worker.target_batch} · режим: {mode_text} · папка: {EXTRACT_DIR}")
    print("=" * 65)
    log.info("worker %d старт: v%s, batch=%d, режим=%s, БД=%s, папка=%s", worker.id, APP_VERSION,
             worker.target_batch, worker.mode, DB_FILE, EXTRACT_DIR)

    if not os.path.exists(DB_FILE):
        sys.exit("Нет unlim_state.db — сначала запусти unlim_download.py --collect")
    try:
        return _main_run(worker, args)
    except sqlite3.OperationalError as e:
        if not is_sqlite_disk_error(e):
            raise
        # База лежит на том же диске, что и файлы: он кончился — это код 4, а не падение
        worker.say(f"local_disk | Не получается записать базу unlim_state.db: {e}. "
                   f"Освободите место или проверьте, что диск подключён.")
        return EXIT_DISK_FULL


def _main_run(worker: Worker, args: argparse.Namespace) -> int:
    ensure_attempts_column()
    if args.retry_failed:
        n_res = reset_failed()
        if n_res:
            worker.say(f"вернул в очередь {files_text(n_res)} с ошибками")

    n_rec = recover_stuck(worker_id=worker.id)
    if n_rec:
        worker.say(f"возвращено {n_rec} зависших файлов в очередь")
    n_prev = sweep_previews()
    if n_prev:
        worker.say(f"убрано {n_prev} превью: оригиналы этих фото уже скачаны")
    n_tmp = sweep_tmp_files()
    if n_tmp:
        worker.say(f"убраны недокачанные файлы прошлых запусков: {n_tmp}")

    summary = queue_summary()
    ok_space, free = check_disk_space(DOWNLOAD_DIR, 0)
    free_str = human_bytes(free) if free >= 0 else "неизвестно"
    worker.say(f"{summary}; свободно на диске {free_str}")
    log.info("worker %d: %s; свободно %s", worker.id, summary, free_str)

    try:
        os.makedirs(to_long_path(EXTRACT_DIR), exist_ok=True)
        os.makedirs(to_long_path(ZIP_TMP_DIR), exist_ok=True)
    except OSError as e:
        # Диск отключён, путь неверный или нет прав — иначе падение с кодом 1 выглядело
        # бы для интерфейса как «скачано, часть не скачалась»
        worker.say(f"local_disk | Не получается создать папку {EXTRACT_DIR}: {e}. "
                   f"Проверьте, что диск подключён, или выберите другую папку.")
        return EXIT_DISK_FULL

    if args.wait:
        # Компьютер не засыпает и между попытками: серверы Яндекса оживают когда угодно
        with keep_awake():
            return _run_rounds(worker)
    worker.authorize()
    try:
        code = worker.run()
    except SystemExit as e:
        # Выход через _exit (отложенные час не отвечали, Яндекс недоступен): даты — всё равно
        _restore_dates(worker, e.code if isinstance(e.code, int) else EXIT_PARTIAL)
        raise
    log.info("worker %d завершён: код %s, %d файлов, %s", worker.id, code,
             worker.total_files, human_bytes(worker.total_bytes))
    _restore_dates(worker, code)
    if code == EXIT_DEFERRED and not under_webui():
        # Под Web UI отложенные повторяет интерфейс; в консоли — только если попросить
        worker.say("Повторить отложенные: запустите воркер снова позже — или с ключом --wait, "
                   "и он будет пробовать их сам каждые 30 минут.")
    return code


def _restore_dates(worker: Worker, code: int) -> None:
    """После шага воркер №1 возвращает даты скачанным раньше файлам: одного прохода на всех хватает.

    Идёт после скачивания: файлы важнее дат. Диск не принимает файлы (код 4) — не до дат.
    Строку dates_restored читает Web UI.
    """
    if worker.id != 1 or code == EXIT_DISK_FULL:
        return
    n = restore_dates(say=worker.say)
    if n:
        worker.say(restored_text(n))
        worker.say(restored_line(n))


def _wait_for_neighbours(worker: Worker) -> None:
    """Ждёт, пока другое окно воркера докачает свои файлы. Его закрыли — они вернутся в очередь.

    Не дольше, чем брошенный файл числится занятым (STUCK_TIMEOUT_SEC): занятое и после этого
    качает живое окно, а оно может качать большое видео часами.
    """
    worker.say(f"Жду его не дольше {STUCK_TIMEOUT_SEC // 60} минут. Остановить — Ctrl+C, скачанное сохранится.")
    until = time.monotonic() + STUCK_TIMEOUT_SEC + HEARTBEAT_EVERY_SEC
    while count_in_progress(DB_FILE) and not recover_stuck() and time.monotonic() < until:
        time.sleep(5)


def _run_rounds(worker: Worker) -> int:
    """--wait: раунды, как у Web UI. После прохода очереди отложенные файлы пробуются
    снова каждые retry_every_sec(), пока не скачаются. Выход — когда ждать нечего,
    нужен человек (код 2 или 4) или Ctrl+C.
    """
    round_no = 1
    waited_for_neighbours = False
    while True:
        waited = count_deferred(DB_FILE)
        try:
            worker.authorize()
            code = worker.run()
        except SystemExit as e:  # authorize() и _exit() выходят через sys.exit
            code = e.code if isinstance(e.code, int) else EXIT_PARTIAL
        log.info("worker %d, попытка %d: код %s, %d файлов, %s", worker.id, round_no, code,
                 worker.total_files, human_bytes(worker.total_bytes))
        _restore_dates(worker, code)
        if round_no > 1 and waited:
            worker.say(f"попытка №{round_no}: {deferred_round_text(waited, worker.total_files)}")
        if code not in (EXIT_DEFERRED, EXIT_OUTAGE):
            return code
        left = count_deferred(DB_FILE)
        # Код 5 без отложенных: осталось только то, что держит другое окно воркера, Яндекс ни при чём
        only_held = code == EXIT_DEFERRED and not left
        if only_held and waited_for_neighbours:
            return code  # ждали его и всё ещё занято — соседнее окно живо и докачает само
        waited_for_neighbours = only_held
        try:
            if only_held:
                _wait_for_neighbours(worker)
            else:
                next_at = time.time() + retry_every_sec()
                why = f"Ждут Яндекса: {files_text(left)}" if left else "Яндекс сейчас не отвечает"
                worker.say(f"{why}. Следующая попытка в {hhmm(next_at)}. "
                           f"Остановить — Ctrl+C, скачанное сохранится.")
                while (rest := next_at - time.time()) > 0:
                    time.sleep(min(rest, 5.0))
        except KeyboardInterrupt:
            worker.say("Остановлено. Скачанное сохранено, отложенные файлы остались в очереди.")
            return EXIT_INTERRUPTED
        # Молчавшим серверам — новый шанс; свежий воркер — без счётчиков прошлой попытки
        clear_dead_hosts(DB_FILE)
        recover_stuck(worker_id=worker.id)
        worker = Worker(worker.id, worker.target_batch, worker.mode)
        round_no += 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
