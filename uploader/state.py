"""SQLite WAL хранилище очереди загрузки (upload_state.db).

Статусы файла в upload_files:
  pending             — ждёт загрузки
  uploading           — взят воркером прямо сейчас
  uploaded            — успешно загружен в /photounlim (или hardlinked)
  skipped_remote      — такой же файл (size + md5) уже есть в /photounlim
  skipped_dup_local   — точный дубль другого уже загруженного файла из этой же папки
  skipped_limit       — размер файла превышает лимит тарифа (filesize_limit)
  skipped_unsupported — не фото/видео, RAW/DNG, 0 байт или повреждённый заголовок
  failed              — исчерпаны попытки загрузки или ошибка чтения локального файла
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from uploader import paths
from uploader.utils import (
    contains_text,
    name_with_tag,
    path_key,
    sanitize_remote_name,
    search_key,
    sqlite_tx,
    to_long_path,
)
from utils import path_key as root_path_key, replace_with_retry, sqlite_ro_uri

log = logging.getLogger("unlim_uploader")

MAX_ATTEMPTS = 5
# Свежезагруженный файл Яндекс показывает в списке не сразу: такие строки со списком не сверяем
RECONCILE_GRACE_SEC = 1800.0
# Удалённое из Безлимита сами обратно не загружаем: человек мог убрать фото нарочно. Решает он — кнопкой
GONE_ERROR = "Файла больше нет в Безлимите. Нажмите «Повторить ошибки», чтобы загрузить его снова"
IN_CLOUD_NOTE = "уже есть в Безлимите"
# Ключи upload_meta
QUOTA_STOP_KEY = "quota_stop"  # загрузка остановлена, потому что занимала обычный Диск
ACCOUNT_KEY = "account_uid"  # чьи это отметки «загружено»
UNLIM_BYTES_KEY = "unlim_bytes"  # сколько занимал Безлимит, когда читали его список
_IN_CLOUD_STATUSES = "('uploaded', 'skipped_remote', 'skipped_dup_local')"

_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: dict[str, tuple[int, int]] = {}  # abs_path -> (st_dev, st_ino)

SCHEMA = """
CREATE TABLE IF NOT EXISTS upload_files (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    local_path    TEXT NOT NULL,
    path_key      TEXT UNIQUE NOT NULL,
    rel_path      TEXT NOT NULL,
    name          TEXT NOT NULL,
    media_kind    TEXT,
    mime          TEXT,
    size          INTEGER NOT NULL DEFAULT 0,
    mtime_ns      INTEGER NOT NULL DEFAULT 0,
    md5           TEXT,
    sha256        TEXT,
    shot_time     REAL,
    remote_name   TEXT,
    remote_id     TEXT,
    status        TEXT NOT NULL DEFAULT 'pending',
    error         TEXT,
    attempts      INTEGER NOT NULL DEFAULT 0,
    uploaded_at   REAL,
    updated_at    REAL
);
CREATE INDEX IF NOT EXISTS idx_upload_status ON upload_files(status);
CREATE INDEX IF NOT EXISTS idx_upload_queue ON upload_files(status, attempts, COALESCE(shot_time, 0), id);
CREATE INDEX IF NOT EXISTS idx_upload_md5_size ON upload_files(md5, size);
CREATE INDEX IF NOT EXISTS idx_upload_remote_name ON upload_files(remote_name);
CREATE INDEX IF NOT EXISTS idx_upload_folder_stats ON upload_files(path_key, status, media_kind, size);
CREATE INDEX IF NOT EXISTS idx_upload_updated ON upload_files(updated_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS remote_unlim_index (
    file_id       TEXT PRIMARY KEY,
    name          TEXT,
    size          INTEGER NOT NULL DEFAULT 0,
    md5           TEXT,
    file_time     REAL
);
CREATE INDEX IF NOT EXISTS idx_remote_md5_size ON remote_unlim_index(md5, size);
CREATE INDEX IF NOT EXISTS idx_remote_name ON remote_unlim_index(name);

CREATE TABLE IF NOT EXISTS upload_meta (
    key           TEXT PRIMARY KEY,
    value         TEXT
);
"""


@dataclass
class UploadRow:
    id: int
    local_path: str
    rel_path: str
    name: str
    media_kind: str
    mime: str
    size: int
    mtime_ns: int
    md5: str | None
    sha256: str | None
    shot_time: float | None
    remote_name: str
    remote_id: str | None
    status: str
    error: str | None
    attempts: int


class KnownFile(NamedTuple):
    """Что база уже знает о файле папки: по этому сканирование решает, изменился ли он."""

    size: int
    mtime_ns: int
    status: str
    media_kind: str | None
    id: int
    remote_name: str | None


def connect_db(
    db_path: str | os.PathLike | None = None, timeout: float = 60.0
) -> sqlite3.Connection:
    p = os.fspath(db_path or paths.DB_FILE)
    parent = os.path.dirname(os.path.abspath(p))
    if parent:
        os.makedirs(parent, exist_ok=True)
    c = sqlite3.connect(p, timeout=timeout, isolation_level=None)
    try:
        c.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
        c.execute("PRAGMA synchronous=NORMAL")
        c.row_factory = sqlite3.Row
    except BaseException:
        c.close()
        raise
    return c


def last_cleanup_at() -> float:
    """Когда «Чистка Безлимита» в последний раз убрала файлы в Корзину Яндекса; 0 — ещё не убирала."""
    p = paths.UNLIM_DB_FILE
    if not p.exists():
        return 0.0
    c: sqlite3.Connection | None = None
    try:
        c = sqlite3.connect(sqlite_ro_uri(p), uri=True, timeout=5.0)
        return float(c.execute("SELECT MAX(trashed_at) FROM unlim_files").fetchone()[0] or 0.0)
    except sqlite3.Error as e:  # база старой версии: столбца ещё нет, значит, и чистки не было
        log.debug("last_cleanup_at: %s", e)
        return 0.0
    finally:
        if c is not None:
            c.close()


def set_aside_damaged_db(db_path: str | os.PathLike | None = None) -> str:
    """Переименовывает испорченную базу очереди (ничего не удаляя), чтобы начать новую. Возвращает имя копии."""
    p = Path(os.fspath(db_path or paths.DB_FILE))
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    kept, n = p.with_name(f"{p.stem}.damaged-{stamp}{p.suffix}"), 1
    while kept.exists():
        n += 1
        kept = p.with_name(f"{p.stem}.damaged-{stamp}-{n}{p.suffix}")
    # Сначала сама база: не вышло (файл занят) — её журналы остаются на месте, при ней
    for tail in ("", "-wal", "-shm"):
        src = f"{p}{tail}"
        if os.path.exists(src):
            replace_with_retry(src, f"{kept}{tail}")
    with _INIT_LOCK:
        _INITIALIZED_DBS.pop(root_path_key(str(p)), None)
    log.warning("База очереди загрузки повреждена, сохранил её как %s", kept.name)
    return kept.name


def _inside(root: str | None) -> tuple[str, list[str]]:
    """Условие «файл из этой папки»: в базе лежат и строки папок, которые загружали раньше."""
    if not root:
        return "1=1", []
    base = path_key(root).rstrip(os.sep)
    return "path_key > ? AND path_key < ?", [base + os.sep, base + chr(ord(os.sep) + 1)]


class UploadState:
    """Потокобезопасная работа с upload_state.db через короткие BEGIN IMMEDIATE транзакции."""

    def __init__(self, db_path: str | os.PathLike | None = None):
        self.db_path = os.path.abspath(os.fspath(db_path or paths.DB_FILE))
        self.init_schema()

    def _conn(self) -> sqlite3.Connection:
        return connect_db(self.db_path)

    def init_schema(self, *, force: bool = False) -> None:
        db_key = root_path_key(self.db_path)
        with _INIT_LOCK:
            if not force and os.path.exists(self.db_path):
                try:
                    st = os.stat(self.db_path)
                    if st.st_ino != 0 and _INITIALIZED_DBS.get(db_key) == (st.st_dev, st.st_ino):
                        return
                except OSError:
                    pass
            last_err: sqlite3.Error | None = None
            for attempt in range(5):
                c = self._conn()
                try:
                    c.execute("PRAGMA journal_mode=WAL")
                    c.executescript(SCHEMA)
                    if not os.name == "nt":
                        for candidate in (
                            self.db_path,
                            f"{self.db_path}-wal",
                            f"{self.db_path}-shm",
                        ):
                            if os.path.exists(candidate):
                                try:
                                    os.chmod(candidate, 0o600)
                                except OSError:
                                    pass
                    try:
                        st = os.stat(self.db_path)
                        if st.st_ino != 0:
                            _INITIALIZED_DBS[db_key] = (st.st_dev, st.st_ino)
                        else:
                            _INITIALIZED_DBS.pop(db_key, None)
                    except OSError:
                        pass
                    return
                except sqlite3.OperationalError as e:
                    last_err = e
                    if "locked" in str(e).lower() and attempt < 4:
                        time.sleep(0.05 * (attempt + 1))
                        continue
                    raise
                finally:
                    c.close()
            if last_err is not None:
                raise last_err

    def check_health(self) -> None:
        """Бросает sqlite3.DatabaseError, если файл базы испорчен: иначе это всплыло бы посреди загрузки."""
        c = self._conn()
        try:
            verdict = c.execute("PRAGMA quick_check(1)").fetchone()
        finally:
            c.close()
        if verdict is None or verdict[0] != "ok":
            raise sqlite3.DatabaseError(f"database disk image is malformed: {verdict and verdict[0]}")

    # ── Метаданные ──────────────────────────────────────────────────────────

    def get_meta(self, key: str, default: Any = None) -> Any:
        c = self._conn()
        try:
            row = c.execute("SELECT value FROM upload_meta WHERE key = ?", (key,)).fetchone()
            if row is None or row["value"] is None:
                return default
            try:
                return json.loads(row["value"])
            except ValueError as e:
                log.debug("upload_meta[%s] не JSON (%s) — возвращаю строку", key, e)
                return row["value"]
        finally:
            c.close()

    def set_meta(self, key: str, value: Any) -> None:
        raw = json.dumps(value, ensure_ascii=False)
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.execute(
                    "INSERT OR REPLACE INTO upload_meta (key, value) VALUES (?, ?)",
                    (key, raw),
                )
        finally:
            c.close()

    # ── Облачный индекс /photounlim ─────────────────────────────────────────

    def replace_remote_index(
        self,
        items: Iterable[tuple[str, str, int, str | None, float | None]],
        *,
        complete: bool = True,
        read_at: float | None = None,
    ) -> int:
        """Сохраняет снимок /photounlim в remote_unlim_index. При complete=False не перезатирает больший кеш.

        read_at — когда начали читать список: убранное из Безлимита позже в нём ещё значится.
        """
        rows = list(items)
        c = self._conn()
        try:
            with sqlite_tx(c):
                if not complete:
                    cur = int(c.execute("SELECT COUNT(*) FROM remote_unlim_index").fetchone()[0])
                    if cur > len(rows):
                        # Дополняем существующий индекс без стирания ранее собранных записей
                        c.executemany(
                            "INSERT OR REPLACE INTO remote_unlim_index (file_id, name, size, md5, file_time) "
                            "VALUES (?, ?, ?, ?, ?)",
                            rows,
                        )
                        return cur
                c.execute("DELETE FROM remote_unlim_index")
                c.executemany(
                    "INSERT OR REPLACE INTO remote_unlim_index (file_id, name, size, md5, file_time) "
                    "VALUES (?, ?, ?, ?, ?)",
                    rows,
                )
                if complete:
                    c.execute(
                        "INSERT OR REPLACE INTO upload_meta (key, value) VALUES ('remote_indexed_at', ?)",
                        (json.dumps(time.time() if read_at is None else read_at),),
                    )
            return len(rows)
        finally:
            c.close()

    def forget_cloud_list(self) -> None:
        """Сохранённому списку Безлимита больше не верить: следующий запуск прочитает его заново."""
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.execute("DELETE FROM upload_meta WHERE key='remote_indexed_at'")
        finally:
            c.close()

    def missing_in_cloud(self) -> set[int]:
        """Строки, отмеченные загруженными, которых в прочитанном списке Безлимита нет.

        Файл под тем же именем, но с другим содержимым — уже не наш: Безлимит отдаёт освободившееся
        имя следующему фото. Загруженное только что в список попадает не сразу — его не трогаем.
        """
        c = self._conn()
        try:
            return {
                int(r["id"])
                for r in c.execute(
                    f"SELECT u.id FROM upload_files u WHERE u.status IN {_IN_CLOUD_STATUSES} "
                    "AND COALESCE(u.updated_at, 0) < ? AND (u.remote_id IS NOT NULL OR u.md5 IS NOT NULL) "
                    "AND NOT EXISTS (SELECT 1 FROM remote_unlim_index r WHERE r.file_id = u.remote_id "
                    "AND (r.md5 IS NULL OR u.md5 IS NULL OR r.md5 = u.md5)) "
                    "AND NOT EXISTS (SELECT 1 FROM remote_unlim_index r WHERE r.md5 = u.md5 AND r.size = u.size)",
                    (time.time() - RECONCILE_GRACE_SEC,),
                )
            }
        finally:
            c.close()

    def mark_gone(self, row_ids: Iterable[int]) -> None:
        """Этих файлов в Безлимите больше нет: показать ошибкой, а решение — загружать ли — оставить человеку."""
        now = time.time()
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.executemany(
                    "UPDATE upload_files SET status='failed', error=?, updated_at=? "
                    f"WHERE id=? AND status IN {_IN_CLOUD_STATUSES}",
                    [(GONE_ERROR, now, i) for i in row_ids],
                )
        finally:
            c.close()

    def forgive_returned(self) -> int:
        """Файл снова в Безлимите (его достали из Корзины): снять с него отметку «больше нет»."""
        c = self._conn()
        try:
            with sqlite_tx(c):
                return c.execute(
                    "UPDATE upload_files SET status='skipped_remote', error=?, attempts=0, updated_at=?, "
                    "remote_id=(SELECT MIN(r.file_id) FROM remote_unlim_index r "
                    "WHERE r.md5 = upload_files.md5 AND r.size = upload_files.size) "
                    "WHERE status='failed' AND error=? AND EXISTS (SELECT 1 FROM remote_unlim_index r "
                    "WHERE r.md5 = upload_files.md5 AND r.size = upload_files.size)",
                    (IN_CLOUD_NOTE, time.time(), GONE_ERROR),
                ).rowcount
        finally:
            c.close()

    def gone_count(self, root: str | None = None) -> int:
        """Сколько файлов папки было в Безлимите, а теперь их там нет."""
        cond, args = _inside(root)
        c = self._conn()
        try:
            return int(
                c.execute(
                    f"SELECT COUNT(*) FROM upload_files WHERE status='failed' AND error=? AND {cond}",
                    [GONE_ERROR, *args],
                ).fetchone()[0]
            )
        finally:
            c.close()

    def switch_account(self, uid: str, *, reset_statuses: bool) -> None:
        """Вход сменился: список Безлимита и (если аккаунт точно другой) отметки «загружено» к нему не относятся."""
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.execute("DELETE FROM remote_unlim_index")
                c.execute("DELETE FROM upload_meta WHERE key IN ('remote_indexed_at', ?)", (UNLIM_BYTES_KEY,))
                c.execute(
                    "INSERT OR REPLACE INTO upload_meta (key, value) VALUES (?, ?)",
                    (ACCOUNT_KEY, json.dumps(uid)),
                )
                if reset_statuses:
                    c.execute(
                        "UPDATE upload_files SET status='pending', remote_id=NULL, attempts=0, error=NULL, updated_at=? "
                        f"WHERE status IN {_IN_CLOUD_STATUSES} OR (status='failed' AND error=?)",
                        (time.time(), GONE_ERROR),
                    )
        finally:
            c.close()

    def release_limit(self, filesize_limit: int) -> int:
        """Тариф стал больше: файлы, которые теперь проходят по размеру, возвращаются в очередь."""
        c = self._conn()
        try:
            with sqlite_tx(c):
                return c.execute(
                    "UPDATE upload_files SET status='pending', error=NULL, updated_at=? "
                    "WHERE status='skipped_limit' AND size <= ?",
                    (time.time(), int(filesize_limit)),
                ).rowcount
        finally:
            c.close()

    def add_remote_entry(
        self,
        file_id: str,
        name: str,
        size: int,
        md5: str | None,
        file_time: float | None = None,
    ) -> None:
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.execute(
                    "INSERT OR REPLACE INTO remote_unlim_index (file_id, name, size, md5, file_time) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (file_id, name, int(size), md5.lower() if md5 else None, file_time),
                )
        finally:
            c.close()

    def find_remote_by_hash(self, md5: str, size: int) -> str | None:
        c = self._conn()
        try:
            row = c.execute(
                "SELECT file_id FROM remote_unlim_index WHERE md5 = ? AND size = ? LIMIT 1",
                (md5.lower(), int(size)),
            ).fetchone()
            return row["file_id"] if row else None
        finally:
            c.close()

    def remote_count(self) -> int:
        c = self._conn()
        try:
            return int(c.execute("SELECT COUNT(*) FROM remote_unlim_index").fetchone()[0])
        finally:
            c.close()

    # ── Локальное сканирование и дедупликация ───────────────────────────────

    def existing_scan_index(self) -> dict[str, KnownFile]:
        """Что база уже знает о файлах, по path_key: так сканирование пропускает неизменённые."""
        c = self._conn()
        try:
            return self._known_files(c)
        finally:
            c.close()

    @staticmethod
    def _known_files(c: sqlite3.Connection) -> dict[str, KnownFile]:
        cur = c.cursor()
        cur.row_factory = None  # на 250 тысячах файлов обычные кортежи вдвое быстрее sqlite3.Row
        intern = sys.intern  # статусов и видов несколько, строк — сотни тысяч: одна копия на всех
        return {
            key: KnownFile(size, mtime_ns, intern(status), kind and intern(kind), row_id, remote_name)
            for key, size, mtime_ns, status, kind, row_id, remote_name in cur.execute(
                "SELECT path_key, size, mtime_ns, status, media_kind, id, remote_name FROM upload_files"
            )
        }

    def upsert_scanned_files(
        self,
        records: list[dict[str, Any]],
        source_dir: str,
        *,
        prune_missing: bool = True,
        known: dict[str, KnownFile] | None = None,
        present: Collection[str] = (),
    ) -> dict[str, int]:
        """Обновляет очередь по результатам сканирования папки.

        - Уже обработанные файлы с тем же (size, mtime_ns) не перехешируются и не перезагружаются.
        - Изменившиеся локально файлы (другой size или mtime_ns) возвращаются в pending.
        - Ждущие загрузки файлы прошлой папки из очереди убираются: загружаем только выбранную.
        - При prune_missing=True (прочитаны все подпапки) убираются и строки файлов, которых в папке
          больше нет. Отметки о загруженном остаются: фото часто удаляют с компьютера после загрузки.

        known — что вернул existing_scan_index() перед этим сканированием (чтобы не читать базу дважды);
        present — ключи файлов, которые в папке есть, но обновлять их строки не нужно.
        """
        now = time.time()
        added = updated = unchanged = unsupported = pruned = 0
        seen_keys: set[str] = set(present)
        c = self._conn()
        try:
            with sqlite_tx(c):
                existing = self._known_files(c) if known is None else known
                used_remote_names = (
                    {r.remote_name.casefold() for r in existing.values() if r.remote_name}
                    if records
                    else set()
                )

                update_rows: list[tuple] = []
                insert_rows: list[tuple] = []
                for rec in records:
                    pk = rec.get("path_key") or path_key(rec["local_path"])
                    if pk in seen_keys:
                        # Два разных имени дали один ключ (ß и ss, папка с учётом регистра) — это два файла
                        pk = f"{pk}|{rec['name']}"
                    seen_keys.add(pk)
                    prev = existing.get(pk)
                    accepted = bool(rec["accepted"])
                    io_error = bool(rec.get("io_error"))
                    size = int(rec["size"])
                    mtime_ns = int(rec["mtime_ns"])

                    if io_error:
                        desired_status = "failed"
                    elif accepted:
                        desired_status = "pending"
                    else:
                        desired_status = "skipped_unsupported"

                    if prev is not None:
                        same_file = prev.size == size and prev.mtime_ns == mtime_ns
                        if same_file:
                            prev_st = prev.status
                            # Не сбрасываем skipped_limit (файл > filesize_limit) обратно в pending на каждом скане
                            if accepted and prev_st == "skipped_limit":
                                unchanged += 1
                                continue
                            if accepted and prev_st == "skipped_unsupported":
                                pass
                            elif not accepted and not io_error and (
                                prev_st != "skipped_unsupported"
                                or prev.media_kind != rec.get("media_kind")
                            ):
                                pass
                            elif io_error and prev_st != "failed":
                                pass
                            else:
                                unchanged += 1
                                continue

                        rname = prev.remote_name or (
                            self._pick_unique_name(rec["name"], pk, used_remote_names)
                            if accepted
                            else None
                        )
                        update_rows.append((
                            rec["local_path"],
                            rec["rel_path"],
                            rec["name"],
                            rec.get("media_kind"),
                            rec.get("mime"),
                            size,
                            mtime_ns,
                            rec.get("shot_time"),
                            rname,
                            desired_status,
                            rec.get("reason"),
                            now,
                            prev.id,
                        ))
                        if accepted:
                            updated += 1
                        else:
                            unsupported += 1
                        continue

                    rname = (
                        self._pick_unique_name(rec["name"], pk, used_remote_names)
                        if accepted
                        else None
                    )
                    insert_rows.append((
                        rec["local_path"],
                        pk,
                        rec["rel_path"],
                        rec["name"],
                        rec.get("media_kind"),
                        rec.get("mime"),
                        size,
                        mtime_ns,
                        rec.get("shot_time"),
                        rname,
                        desired_status,
                        rec.get("reason"),
                        now,
                    ))
                    if accepted:
                        added += 1
                    else:
                        unsupported += 1

                if update_rows:
                    c.executemany(
                        "UPDATE upload_files SET local_path=?, rel_path=?, name=?, media_kind=?, "
                        "mime=?, size=?, mtime_ns=?, md5=NULL, sha256=NULL, shot_time=?, "
                        "remote_name=?, remote_id=NULL, status=?, error=?, attempts=0, "
                        "uploaded_at=NULL, updated_at=? WHERE id=?",
                        update_rows,
                    )
                if insert_rows:
                    c.executemany(
                        "INSERT INTO upload_files "
                        "(local_path, path_key, rel_path, name, media_kind, mime, size, mtime_ns, "
                        "shot_time, remote_name, status, error, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        insert_rows,
                    )

                inside = path_key(source_dir).rstrip(os.sep) + os.sep
                stale_ids = [
                    (row.id,)
                    for pk, row in existing.items()
                    if row.status not in ("uploaded", "skipped_remote")
                    and pk not in seen_keys
                    and (prune_missing if pk.startswith(inside) else row.status == "pending")
                ]
                if stale_ids:
                    c.executemany("DELETE FROM upload_files WHERE id=?", stale_ids)
                    pruned = len(stale_ids)

                c.execute(
                    "INSERT OR REPLACE INTO upload_meta (key, value) VALUES ('source_dir', ?)",
                    (json.dumps(source_dir, ensure_ascii=False),),
                )
                c.execute(
                    "INSERT OR REPLACE INTO upload_meta (key, value) VALUES ('last_scan_at', ?)",
                    (json.dumps(now),),
                )
        finally:
            c.close()
        return {
            "added": added,
            "updated": updated,
            "unchanged": unchanged,
            "unsupported": unsupported,
            "pruned": pruned,
        }

    @staticmethod
    def _pick_unique_name(raw_name: str, seed: str, taken: set[str]) -> str:
        base = sanitize_remote_name(raw_name)
        if base.casefold() not in taken:
            taken.add(base.casefold())
            return base
        short = hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:6]
        cand = name_with_tag(base, f"_{short}")
        idx = 2
        while cand.casefold() in taken:
            cand = name_with_tag(base, f"_{short}_{idx}")
            idx += 1
        taken.add(cand.casefold())
        return cand

    def update_file_stat(self, row_id: int, size: int, mtime_ns: int) -> None:
        """Обновляет size/mtime_ns и сбрасывает кешированные хеши, если файл изменился после скана."""
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.execute(
                    "UPDATE upload_files SET size=?, mtime_ns=?, md5=NULL, sha256=NULL, updated_at=? "
                    "WHERE id=?",
                    (int(size), int(mtime_ns), time.time(), row_id),
                )
        finally:
            c.close()

    def apply_remote_dedup(self) -> int:
        now = time.time()
        c = self._conn()
        try:
            with sqlite_tx(c):
                rows = c.execute(
                    # Копий одного фото в Безлимите бывает несколько: строка на локальный файл
                    "SELECT u.id, MIN(r.file_id) AS file_id FROM upload_files u "
                    "JOIN remote_unlim_index r ON r.md5 = u.md5 AND r.size = u.size "
                    "WHERE u.status = 'pending' AND u.md5 IS NOT NULL GROUP BY u.id"
                ).fetchall()
                if not rows:
                    return 0
                c.executemany(
                    "UPDATE upload_files SET status='skipped_remote', remote_id=?, error=?, updated_at=? "
                    "WHERE id=? AND status='pending'",
                    [(r["file_id"], IN_CLOUD_NOTE, now, r["id"]) for r in rows],
                )
                return len(rows)
        finally:
            c.close()

    def mark_hashes_and_check_dup(
        self,
        row_id: int,
        md5: str,
        sha256: str,
        size: int,
    ) -> tuple[str, str | None]:
        """Записывает MD5/SHA256 и атомарно проверяет дубли.

        Возвращает:
          ('ok', None)                       — можно загружать
          ('skipped_dup_local', other_rel)   — такой же файл из этой папки уже загружен / найден в облаке
          ('skipped_remote', remote_file_id) — такой же файл уже в /photounlim
          ('gone', None)                     — такой же файл был в Безлимите, но его оттуда удалили
        """
        md5_low = md5.lower()
        sha_low = sha256.lower()
        now = time.time()
        same = (row_id, md5_low, int(size))
        find_done = (
            "SELECT id, local_path, rel_path, remote_id, status, error, uploaded_at FROM upload_files "
            "WHERE id != ? AND md5 = ? AND size = ? "
            "AND status IN ('uploaded', 'skipped_remote') ORDER BY id ASC LIMIT 1"
        )
        c = self._conn()
        try:
            twin = c.execute(find_done, same).fetchone()
            # Диск спрашиваем до транзакции: он может спать, а база в это время нужна другим потокам
            moved_from = (
                twin["id"]
                if twin is not None and not os.path.lexists(to_long_path(twin["local_path"]))
                else None
            )
            with sqlite_tx(c):
                c.execute(
                    "UPDATE upload_files SET md5=?, sha256=?, size=?, updated_at=? WHERE id=?",
                    (md5_low, sha_low, int(size), now, row_id),
                )
                # 1. Уже успешно обработанный локальный дубль
                done_dup = c.execute(find_done, same).fetchone()
                if done_dup is not None and done_dup["id"] == moved_from:
                    # Не второй экземпляр, а тот же файл: его перенесли или переименовали вместе с папкой.
                    # Отметка о загрузке переходит на новое место, иначе он считался бы дважды
                    c.execute("DELETE FROM upload_files WHERE id=?", (moved_from,))
                    c.execute(
                        "UPDATE upload_files SET status=?, remote_id=?, error=?, uploaded_at=?, updated_at=? "
                        "WHERE id=?",
                        (
                            done_dup["status"],
                            done_dup["remote_id"],
                            done_dup["error"],
                            done_dup["uploaded_at"],
                            now,
                            row_id,
                        ),
                    )
                    return "skipped_remote", done_dup["remote_id"]
                if done_dup is not None:
                    c.execute(
                        "UPDATE upload_files SET status='skipped_dup_local', remote_id=?, "
                        "error=?, updated_at=? WHERE id=?",
                        (
                            done_dup["remote_id"],
                            f"дубль локального файла {done_dup['rel_path']}",
                            now,
                            row_id,
                        ),
                    )
                    return "skipped_dup_local", done_dup["rel_path"]

                # 2. Уже существует в /photounlim
                rem = c.execute(
                    "SELECT file_id FROM remote_unlim_index WHERE md5=? AND size=? LIMIT 1",
                    (md5_low, int(size)),
                ).fetchone()
                if rem is not None:
                    c.execute(
                        "UPDATE upload_files SET status='skipped_remote', remote_id=?, error=?, updated_at=? "
                        "WHERE id=?",
                        (rem["file_id"], IN_CLOUD_NOTE, now, row_id),
                    )
                    return "skipped_remote", rem["file_id"]

                # 3. Это же фото было в Безлимите и удалено оттуда: копия или новое имя — не повод вернуть его молча
                gone = c.execute(
                    "SELECT 1 FROM upload_files WHERE id != ? AND md5 = ? AND size = ? "
                    "AND status = 'failed' AND error = ? LIMIT 1",
                    (*same, GONE_ERROR),
                ).fetchone()
                if gone is not None:
                    c.execute(
                        "UPDATE upload_files SET status='failed', error=?, updated_at=? WHERE id=?",
                        (GONE_ERROR, now, row_id),
                    )
                    return "gone", None
                return "ok", None
        finally:
            c.close()

    # ── Очередь воркеров ────────────────────────────────────────────────────

    def release_in_progress(self) -> int:
        c = self._conn()
        try:
            with sqlite_tx(c):
                return c.execute(
                    "UPDATE upload_files SET status='pending', updated_at=? WHERE status='uploading'",
                    (time.time(),),
                ).rowcount
        finally:
            c.close()

    def retry_failed(self, root: str | None = None) -> int:
        """Ошибки папки root — снова в очередь. Чужие не трогаем: на экране человек видел только эти."""
        cond, args = _inside(root)
        c = self._conn()
        try:
            with sqlite_tx(c):
                return c.execute(
                    "UPDATE upload_files SET status='pending', attempts=0, error=NULL, updated_at=? "
                    f"WHERE status='failed' AND {cond}",
                    (time.time(), *args),
                ).rowcount
        finally:
            c.close()

    def clear_queue(self) -> None:
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.execute("DELETE FROM upload_files")
                c.execute("DELETE FROM remote_unlim_index")
                # Сброс очереди не освобождает место на обычном Диске: об остановке защиты помним дальше
                c.execute("DELETE FROM upload_meta WHERE key != ?", (QUOTA_STOP_KEY,))
        finally:
            c.close()

    def take_next_pending(self, exclude_ids: set[int] | None = None) -> UploadRow | None:
        c = self._conn()
        try:
            with sqlite_tx(c):
                # Отложенных файлов бывают тысячи: перебираем по порядку очереди, а не списком в запросе —
                # у SQLite есть предел на число значений в нём
                skip = exclude_ids or ()
                queue = c.execute(
                    "SELECT id, local_path, rel_path, name, media_kind, mime, size, mtime_ns, "
                    "md5, sha256, shot_time, remote_name, remote_id, status, error, attempts "
                    "FROM upload_files WHERE status = 'pending' "
                    "ORDER BY attempts ASC, COALESCE(shot_time, 0) ASC, id ASC"
                )
                row = next((r for r in queue if r["id"] not in skip), None)
                queue.close()
                if row is None:
                    return None
                c.execute(
                    "UPDATE upload_files SET status='uploading', updated_at=? WHERE id=?",
                    (time.time(), row["id"]),
                )
                return UploadRow(
                    id=int(row["id"]),
                    local_path=row["local_path"],
                    rel_path=row["rel_path"],
                    name=row["name"],
                    media_kind=row["media_kind"] or "photo",
                    mime=row["mime"] or "application/octet-stream",
                    size=int(row["size"]),
                    mtime_ns=int(row["mtime_ns"]),
                    md5=row["md5"],
                    sha256=row["sha256"],
                    shot_time=row["shot_time"],
                    remote_name=row["remote_name"] or sanitize_remote_name(row["name"]),
                    remote_id=row["remote_id"],
                    status="uploading",
                    error=row["error"],
                    attempts=int(row["attempts"]),
                )
        finally:
            c.close()

    def mark_uploaded(
        self,
        row_id: int,
        remote_id: str,
        remote_name: str,
        note: str | None = None,
        *,
        index_size: int | None = None,
        index_md5: str | None = None,
        index_time: float | None = None,
    ) -> None:
        """Атомарно отмечает файл загруженным и (при наличии size/md5) добавляет в remote_unlim_index."""
        now = time.time()
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.execute(
                    "UPDATE upload_files SET status='uploaded', remote_id=?, remote_name=?, "
                    "error=?, uploaded_at=?, updated_at=? WHERE id=?",
                    (remote_id, remote_name, note, now, now, row_id),
                )
                if index_size is not None and index_md5:
                    c.execute(
                        "INSERT OR REPLACE INTO remote_unlim_index (file_id, name, size, md5, file_time) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (remote_id, remote_name, int(index_size), index_md5.lower(), index_time),
                    )
        finally:
            c.close()

    def mark_skipped_remote(
        self,
        row_id: int,
        remote_id: str | None,
        note: str = IN_CLOUD_NOTE,
        *,
        index_name: str | None = None,
        index_size: int | None = None,
        index_md5: str | None = None,
        index_time: float | None = None,
    ) -> None:
        now = time.time()
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.execute(
                    "UPDATE upload_files SET status='skipped_remote', remote_id=?, error=?, updated_at=? "
                    "WHERE id=?",
                    (remote_id, note, now, row_id),
                )
                if remote_id and index_size is not None and index_md5:
                    c.execute(
                        "INSERT OR REPLACE INTO remote_unlim_index (file_id, name, size, md5, file_time) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            remote_id,
                            index_name or remote_id.rsplit("/", 1)[-1],
                            int(index_size),
                            index_md5.lower(),
                            index_time,
                        ),
                    )
        finally:
            c.close()

    def mark_skipped_limit(self, row_id: int, reason: str) -> None:
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.execute(
                    "UPDATE upload_files SET status='skipped_limit', error=?, updated_at=? WHERE id=?",
                    (reason, time.time(), row_id),
                )
        finally:
            c.close()

    def mark_skipped_unsupported(self, row_id: int, reason: str) -> None:
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.execute(
                    "UPDATE upload_files SET status='skipped_unsupported', error=?, updated_at=? WHERE id=?",
                    (reason, time.time(), row_id),
                )
        finally:
            c.close()

    def mark_retry_or_fail(
        self,
        row_id: int,
        error: str,
        *,
        burn_attempt: bool = True,
        max_attempts: int = MAX_ATTEMPTS,
    ) -> str:
        now = time.time()
        c = self._conn()
        try:
            with sqlite_tx(c):
                row = c.execute(
                    "SELECT attempts FROM upload_files WHERE id=?", (row_id,)
                ).fetchone()
                cur = int(row["attempts"]) if row else 0
                nxt = cur + 1 if burn_attempt else cur
                status = "failed" if (burn_attempt and nxt >= max_attempts) else "pending"
                c.execute(
                    "UPDATE upload_files SET status=?, attempts=?, error=?, updated_at=? WHERE id=?",
                    (status, nxt, error[:500], now, row_id),
                )
                return status
        finally:
            c.close()

    def mark_failed_permanent(self, row_id: int, error: str) -> None:
        c = self._conn()
        try:
            with sqlite_tx(c):
                c.execute(
                    "UPDATE upload_files SET status='failed', error=?, updated_at=? WHERE id=?",
                    (error[:500], time.time(), row_id),
                )
        finally:
            c.close()

    # ── Статистика и выборки для UI/CLI ─────────────────────────────────────

    @staticmethod
    def empty_stats() -> dict[str, Any]:
        """Пустая статистика без создания файла БД на диске."""
        return {
            "total_files": 0,
            "media_files": 0,
            "media_bytes": 0,
            "photos": 0,
            "photos_bytes": 0,
            "videos": 0,
            "videos_bytes": 0,
            "pending": 0,
            "pending_bytes": 0,
            "uploading": 0,
            "uploading_bytes": 0,
            "uploaded": 0,
            "uploaded_bytes": 0,
            "skipped_remote": 0,
            "skipped_remote_bytes": 0,
            "skipped_dup_local": 0,
            "skipped_dup_local_bytes": 0,
            "skipped_limit": 0,
            "skipped_limit_bytes": 0,
            "skipped_unsupported": 0,
            "skipped_unsupported_bytes": 0,
            "refused_media": 0,
            "refused_media_bytes": 0,
            "other_files": 0,
            "failed": 0,
            "failed_bytes": 0,
            "remote_index_count": 0,
        }

    @staticmethod
    def _stats_from_conn(c: sqlite3.Connection, root: str | None = None) -> dict[str, Any]:
        """Счётчики очереди; root — только файлы этой папки (в базе лежат и строки прошлых папок)."""
        cond, args = _inside(root)
        by_status: dict[str, tuple[int, int]] = {}
        by_kind: dict[str, tuple[int, int]] = {}
        refused_n = refused_b = 0
        # Один проход по покрывающему индексу idx_upload_folder_stats: интерфейс зовёт это каждые 1,5 секунды
        for r in c.execute(
            "SELECT status, media_kind, COUNT(*) AS cnt, COALESCE(SUM(size), 0) AS total_bytes "
            f"FROM upload_files WHERE {cond} GROUP BY status, media_kind",
            args,
        ):
            count, size = int(r["cnt"]), int(r["total_bytes"])
            prev_n, prev_b = by_status.get(r["status"], (0, 0))
            by_status[r["status"]] = (prev_n + count, prev_b + size)
            if r["media_kind"] is None:
                continue
            if r["status"] == "skipped_unsupported":  # RAW, пустые и повреждённые: снимки, а не документы
                refused_n, refused_b = refused_n + count, refused_b + size
            else:
                prev_n, prev_b = by_kind.get(r["media_kind"], (0, 0))
                by_kind[r["media_kind"]] = (prev_n + count, prev_b + size)

        remote_cnt = int(c.execute("SELECT COUNT(*) FROM remote_unlim_index").fetchone()[0])

        def pair(st: str) -> tuple[int, int]:
            return by_status.get(st, (0, 0))

        pend_n, pend_b = pair("pending")
        up_n, up_b = pair("uploading")
        done_n, done_b = pair("uploaded")
        rem_n, rem_b = pair("skipped_remote")
        dup_n, dup_b = pair("skipped_dup_local")
        lim_n, lim_b = pair("skipped_limit")
        uns_n, uns_b = pair("skipped_unsupported")
        fail_n, fail_b = pair("failed")

        media_total = pend_n + up_n + done_n + rem_n + dup_n + lim_n + fail_n
        media_bytes = pend_b + up_b + done_b + rem_b + dup_b + lim_b + fail_b
        return {
            "total_files": media_total + uns_n,
            "media_files": media_total,
            "media_bytes": media_bytes,
            "photos": by_kind.get("photo", (0, 0))[0],
            "photos_bytes": by_kind.get("photo", (0, 0))[1],
            "videos": by_kind.get("video", (0, 0))[0],
            "videos_bytes": by_kind.get("video", (0, 0))[1],
            "pending": pend_n,
            "pending_bytes": pend_b,
            "uploading": up_n,
            "uploading_bytes": up_b,
            "uploaded": done_n,
            "uploaded_bytes": done_b,
            "skipped_remote": rem_n,
            "skipped_remote_bytes": rem_b,
            "skipped_dup_local": dup_n,
            "skipped_dup_local_bytes": dup_b,
            "skipped_limit": lim_n,
            "skipped_limit_bytes": lim_b,
            "skipped_unsupported": uns_n + lim_n,
            "skipped_unsupported_bytes": uns_b + lim_b,
            "refused_media": refused_n,
            "refused_media_bytes": refused_b,
            "other_files": uns_n - refused_n,
            "failed": fail_n,
            "failed_bytes": fail_b,
            "remote_index_count": remote_cnt,
        }

    @classmethod
    def read_status_snapshot(
        cls, db_path: str | os.PathLike
    ) -> tuple[dict[str, Any], Any, Any, Any]:
        """Читает stats и ключи upload_meta за одно read-only соединение без init_schema."""
        p = Path(os.fspath(db_path))
        if not p.exists():
            return cls.empty_stats(), None, None, None
        c: sqlite3.Connection | None = None
        try:
            c = sqlite3.connect(sqlite_ro_uri(p), uri=True, timeout=15.0)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA cache_size=-16384")
            c.execute("PRAGMA temp_store=MEMORY")
            meta: dict[str, Any] = {}
            for row in c.execute(
                "SELECT key, value FROM upload_meta "
                "WHERE key IN ('source_dir', 'last_scan_at', 'remote_indexed_at')"
            ):
                raw_val = row["value"]
                if raw_val is None:
                    meta[row["key"]] = None
                else:
                    try:
                        meta[row["key"]] = json.loads(raw_val)
                    except ValueError:
                        meta[row["key"]] = raw_val
            return (
                cls._stats_from_conn(c, meta.get("source_dir")),
                meta.get("source_dir"),
                meta.get("last_scan_at"),
                meta.get("remote_indexed_at"),
            )
        except sqlite3.Error:
            return cls.empty_stats(), None, None, None
        finally:
            if c is not None:
                c.close()

    def stats(self, root: str | None = None) -> dict[str, Any]:
        c = self._conn()
        try:
            return self._stats_from_conn(c, root)
        finally:
            c.close()

    @staticmethod
    def _build_filter(
        status: str | None, search: str | None, root: str | None = None
    ) -> tuple[str, list[Any]]:
        where: list[str] = []
        args: list[Any] = []
        if root:
            cond, args = _inside(root)
            where.append(cond)
        if status and status != "all":
            if status == "skipped":
                where.append(
                    "status IN ('skipped_remote', 'skipped_dup_local', 'skipped_limit', 'skipped_unsupported')"
                )
            else:
                where.append("status = ?")
                args.append(status)
        if search:
            where.append("(contains_text(rel_path, ?) OR contains_text(error, ?))")
            args.extend([search_key(search)] * 2)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        return clause, args

    def list_files(
        self,
        *,
        status: str | None = None,
        search: str | None = None,
        offset: int = 0,
        limit: int = 100,
        root: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        clause, args = self._build_filter(status, search, root)
        c = self._conn()
        try:
            c.create_function("contains_text", 2, contains_text, deterministic=True)
            total = int(c.execute(f"SELECT COUNT(*) FROM upload_files{clause}", args).fetchone()[0])
            rows = c.execute(
                f"SELECT id, rel_path, name, media_kind, size, shot_time, remote_name, remote_id, "
                f"status, error, attempts, uploaded_at FROM upload_files{clause} "
                f"ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                [*args, int(limit), int(offset)],
            ).fetchall()
            return [dict(r) for r in rows], total
        finally:
            c.close()

    def iter_files_for_csv(
        self,
        *,
        status: str | None = None,
        batch_size: int = 1000,
        root: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Потоковая выборка строк порциями без загрузки всей таблицы в память."""
        clause, args = self._build_filter(status, None, root)
        last_id = 0
        while True:
            c = self._conn()
            try:
                and_id = f"{clause} AND id > ?" if clause else " WHERE id > ?"
                rows = c.execute(
                    f"SELECT id, rel_path, media_kind, size, status, remote_id, error "
                    f"FROM upload_files{and_id} ORDER BY id ASC LIMIT ?",
                    [*args, last_id, int(batch_size)],
                ).fetchall()
            finally:
                c.close()
            if not rows:
                break
            for r in rows:
                last_id = int(r["id"])
                yield dict(r)
