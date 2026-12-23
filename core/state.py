"""SQLite-трекер состояния скачивания.

Каждый файл с Яндекс.Диска регистрируется в таблице `files` с одним из статусов:
pending / downloaded / failed / skipped. WAL-режим позволяет писать из нескольких
потоков без блокировок.

Отложенный файл (его сервер хранения Яндекса молчит) остаётся pending с ошибкой
`storage_down | …` и именем сервера в storage_host — отдельного статуса нет, чтобы
retry-failed, фильтр категорий и Web UI работали как раньше.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

from file_dates import DateRow, untouched_copy
from utils import (
    MAX_NAME_LEN,
    file_size_safe,
    legacy_local_path,
    move_file,
    name_len,
    name_with_tag,
    path_key,
    remote_parts,
    remote_path_is_clean,
    resolve_local_path,
    set_aside,
    short_hash,
    sqlite_tx,
    to_long_path,
)

log = logging.getLogger("yadisk_backup")


def _utc_now() -> str:
    """Текущее время UTC в том же формате, что писали раньше (utcnow() устарел)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _never_writable(path: str) -> bool:
    """В пути есть имя длиннее MAX_NAME_LEN, и файла по нему нет.

    Такие пути назначали версии до 2.8: имя больше 255 байт (Linux, macOS) или 255 знаков
    (Windows) не создать, и файл падал при каждом запуске. Раз файла нет, новое имя ничего
    не сдвигает. Если же файловая система такое имя приняла и файл лежит, назначение остаётся.
    """
    # Знак — не больше 4 байт UTF-8 и 2 знаков UTF-16: короткие имена не кодируем (250 000 строк)
    if all(len(part) * 4 <= MAX_NAME_LEN or name_len(part) <= MAX_NAME_LEN
           for part in os.path.normpath(path).split(os.sep)):
        return False
    return not os.path.lexists(to_long_path(path))


def _folders_of(keys: Iterable[str]) -> set[str]:
    """Папки этих файлов и все папки над ними. Файлы и папки — ключами path_key."""
    out: set[str] = set()
    for key in keys:
        folder = key.rpartition(os.sep)[0]
        while folder and folder not in out:
            out.add(folder)
            folder = folder.rpartition(os.sep)[0]
    return out


SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    remote_path TEXT PRIMARY KEY,
    size INTEGER,
    md5 TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    local_path TEXT,
    error TEXT,
    downloaded_at TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_status ON files(status);
-- Служебные записи о самой базе: например, когда последний раз собирали список
-- (webui.py, ключ listing). Удаление базы («Забыть список файлов») стирает и их
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
-- Что последняя проверка скачанного (main.py verify) не нашла в папке или нашла
-- испорченным: kind — missing / size / md5. Кнопки «Скачать недостающие» и «Заменить
-- повреждённые» возвращают их в очередь
CREATE TABLE IF NOT EXISTS verify_problems (
    remote_path TEXT PRIMARY KEY,
    kind TEXT NOT NULL
);
-- Даты папок с Яндекса (created, modified): после скачивания выставляются локальным папкам
-- снизу вверх (см. file_dates.apply_folder_dates)
CREATE TABLE IF NOT EXISTS folders (
    remote_path TEXT PRIMARY KEY,
    created REAL,
    modified REAL
);
-- Кэш MD5 для ускорения повторных проверок (main.py verify; --full пересчитывает с диска)
CREATE TABLE IF NOT EXISTS verify_cache (
    local_path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    md5 TEXT NOT NULL
);
"""

# Маркер отложенного файла в колонке error (его же считает db_stats в webui.py)
DEFERRED_MARKER = "storage_down | "

# Сколько строк очереди get_pending читает за раз
PENDING_CHUNK = 500

# Скачанные (и найденные в папке при докачке) файлы с датой от Яндекса, ещё не сверенной
# с копией. Найденный в папке — только сверенный по MD5: без него совпал лишь размер, и это
# может быть файл, который человек менял. Снятые выбором (skipped с маркером) не попадают
_DATES_TO_CHECK = (
    "modified IS NOT NULL AND local_path IS NOT NULL AND local_path <> '' "
    "AND (status = 'downloaded' OR (status = 'skipped' AND error IS NULL AND md5 IS NOT NULL)) "
    "AND (dated IS NULL OR dated <> modified)"
)

# Маркеры в колонке error: файл снят выбором человека, и это обратимо. Ставит и
# снимает их webui.py; сбор списка обновляет у таких строк размер и MD5, но не статус
CATEGORY_SKIP_MARKER = "not in selected categories"
FOLDER_SKIP_MARKER = "not in selected folders"
# Файл явно «забыт» человеком (кнопка «Забыть файл»): не скачивается, не портит 100%,
# переживает смену категорий/папок и обновление списка; вернуть в очередь можно вручную
USER_SKIP_MARKER = "ignored by user"
SELECTION_MARKERS = (CATEGORY_SKIP_MARKER, FOLDER_SKIP_MARKER)
EXCLUDED_MARKERS = (CATEGORY_SKIP_MARKER, FOLDER_SKIP_MARKER, USER_SKIP_MARKER)

# Когда сбор списка меняет строку, которая уже есть в базе (mark_pending_batch)
_NEW_MD5 = "excluded.md5 IS NOT NULL AND files.md5 IS NOT NULL AND excluded.md5 <> files.md5"
# Дубль (dedupe.py) с новым содержимым — уже другой файл, и его копии ни у кого нет
_CHANGED_TWIN = f"(files.status = 'skipped' AND files.error LIKE 'duplicate (%' AND {_NEW_MD5})"
# Снова в очередь: у скачанного новая версия; у упавшего ошибка устарела — файл опять есть на
# Диске (вернули из корзины) или стал другим
_REQUEUE = (f"((files.status IN ('downloaded', 'skipped') AND files.error IS NULL AND {_NEW_MD5}) "
            f"OR (files.status = 'failed' AND (files.error LIKE 'PathNotFound%' OR files.error LIKE 'gone |%' "
            f"OR excluded.size <> files.size OR ({_NEW_MD5}))) OR {_CHANGED_TWIN})")


class State:
    """Тонкая обёртка над SQLite. Создаёт по соединению на поток (через threading.local).

    SQLite в WAL умеет конкурентные читатели + один писатель. Чтобы не ловить
    `database is locked`, у каждого потока своё соединение.
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._tls = threading.local()
        self._lock = threading.Lock()  # для редких операций над schema
        self._all_conns: list[sqlite3.Connection] = []
        self._all_conns_lock = threading.Lock()
        try:
            self._init_schema()
        except BaseException:
            self.close()
            raise

    # ── низкоуровневое ────────────────────────────────────────────────

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._tls, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                self.db_path,
                timeout=30,
                isolation_level=None,  # autocommit; явные транзакции через BEGIN
                check_same_thread=False,
            )
            try:
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA foreign_keys=ON;")
                conn.row_factory = sqlite3.Row
            except BaseException:
                conn.close()
                raise
            self._tls.conn = conn
            with self._all_conns_lock:
                self._all_conns.append(conn)
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._conn()
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(SCHEMA)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
            # modified — когда файл менялся на Диске (секунды эпохи): то же время получает копия.
            # dated — modified, с которым уже сверили дату скачанной копии (file_dates)
            for col, kind in (("storage_host", "TEXT"), ("preview_path", "TEXT"), ("modified", "REAL"),
                              ("created", "REAL"), ("dated", "REAL")):
                if col in cols:
                    continue
                try:
                    conn.execute(f"ALTER TABLE files ADD COLUMN {col} {kind}")
                except sqlite3.OperationalError as e:  # колонку успел добавить другой процесс
                    if "duplicate column" not in str(e).lower():
                        raise
            # Индексы для баз на 200k–500k файлов: очередь, уборка превью и возврат дат
            conn.execute("CREATE INDEX IF NOT EXISTS idx_files_status_size ON files(status, size)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_files_previews ON files(preview_path) "
                "WHERE preview_path IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_files_undated ON files(status) "
                "WHERE modified IS NOT NULL AND (dated IS NULL OR dated <> modified)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_files_dl_at ON files(downloaded_at DESC) "
                "WHERE downloaded_at IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_files_dl_norm ON files(replace(downloaded_at, 'T', ' ') DESC, status) "
                "WHERE downloaded_at IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_files_part_named ON files(remote_path) "
                "WHERE remote_path LIKE '%.part' OR local_path LIKE '%.part'"
            )

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with sqlite_tx(self._conn()) as conn:
            yield conn

    # ── публичное API ─────────────────────────────────────────────────

    def get_meta(self, key: str) -> str | None:
        row = self._conn().execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str | None) -> None:
        """Записывает служебное значение; None — удаляет его."""
        with self._tx() as conn:
            if value is None:
                conn.execute("DELETE FROM meta WHERE key = ?", (key,))
            else:
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )

    def mark_pending(
        self,
        remote_path: str,
        size: int | None,
        md5: str | None,
    ) -> None:
        """Регистрирует файл как ожидающий скачивания. Не перетирает уже завершённые."""
        self.mark_pending_batch([(remote_path, size, md5)])

    def mark_pending_batch(
        self,
        items: Iterable[tuple],
    ) -> None:
        """Пакетная регистрация файлов — значительно ускоряет scan_tree и scan_media.

        Уже скачанный файл, у которого на Диске изменился MD5, возвращается в pending:
        бэкап должен догнать новую версию. Найденный в папке при докачке (skipped без
        ошибки) — тоже: это такая же скачанная копия. Упавшего с «файла больше нет» или с тех
        пор изменившегося ждёт одна новая попытка, как после «Повторить». Снятого выбором
        человека (категории, папки, «забыть») в очередь не возвращаем, но размер и MD5 обновляем:
        файл мог измениться, пока его папка была не выбрана, и после возврата в очередь проверка
        скачанного сравнит его со старыми данными. Дубль пропущен, пока его содержимое прежнее.

        items — (remote_path, size, md5), (..., modified) или (..., modified, created).
        """
        items_list = [
            (*item[:3], item[3] if len(item) > 3 else None,
             item[4] if len(item) > 4 else None, *EXCLUDED_MARKERS)
            for item in items
        ]
        if not items_list:
            return
        marks = ", ".join("?" * len(EXCLUDED_MARKERS))
        with self._tx() as conn:
            conn.executemany(
                f"""
                INSERT INTO files (remote_path, size, md5, modified, created, status)
                VALUES (?, ?, ?, ?, ?, 'pending')
                ON CONFLICT(remote_path) DO UPDATE SET
                    size = excluded.size,
                    md5 = COALESCE(excluded.md5, files.md5),
                    modified = COALESCE(excluded.modified, files.modified),
                    created = COALESCE(excluded.created, files.created),
                    status = CASE WHEN {_REQUEUE} THEN 'pending' ELSE files.status END,
                    -- Отложенный с новым содержимым — тоже новая попытка: старый сервер ему не указ
                    error = CASE WHEN {_REQUEUE} OR (files.status = 'pending' AND {_NEW_MD5})
                                 THEN NULL ELSE files.error END,
                    storage_host = CASE WHEN {_NEW_MD5} THEN NULL ELSE files.storage_host END
                WHERE files.status <> 'skipped' OR files.error IS NULL OR files.error IN ({marks})
                      OR {_CHANGED_TWIN}
                """,
                items_list,
            )

    def mark_downloaded(self, remote_path: str, local_path: str,
                        dated: float | None = None) -> str | None:
        """Файл скачан. Возвращает путь его страховочного превью, если оно записано:
        оригинал теперь на месте, превью пора убрать (downloader удаляет файл и
        зовёт clear_previews). Если дата уже выставлена при скачивании, передаётся dated."""
        with self._tx() as conn:
            if dated is not None:
                return self._update_returning_preview(
                    conn,
                    """
                    UPDATE files
                       SET status = 'downloaded',
                           local_path = ?,
                           error = NULL,
                           storage_host = NULL,
                           downloaded_at = ?,
                           dated = ?
                     WHERE remote_path = ?
                    """,
                    (local_path, _utc_now(), dated, remote_path),
                    remote_path,
                )
            return self._update_returning_preview(
                conn,
                """
                UPDATE files
                   SET status = 'downloaded',
                       local_path = ?,
                       error = NULL,
                       storage_host = NULL,
                       downloaded_at = ?
                 WHERE remote_path = ?
                """,
                (local_path, _utc_now(), remote_path),
                remote_path,
            )

    def mark_skipped(self, remote_path: str, local_path: str) -> str | None:
        """Файл уже лежит в папке (докачка). Возвращает превью, как mark_downloaded."""
        with self._tx() as conn:
            return self._update_returning_preview(
                conn,
                """
                UPDATE files
                   SET status = 'skipped',
                       local_path = ?,
                       error = NULL,
                       storage_host = NULL,
                       downloaded_at = ?
                 WHERE remote_path = ?
                """,
                (local_path, _utc_now(), remote_path),
                remote_path,
            )

    @staticmethod
    def _update_returning_preview(
        conn: sqlite3.Connection,
        sql: str,
        params: tuple,
        remote_path: str,
    ) -> str | None:
        if sqlite3.sqlite_version_info >= (3, 35, 0):
            cur = conn.execute(sql + " RETURNING preview_path", params)
            try:
                row = cur.fetchone()
            finally:
                cur.close()
            return row["preview_path"] if row else None
        preview = State._preview_of(conn, remote_path)
        conn.execute(sql, params)
        return preview

    @staticmethod
    def _preview_of(conn: sqlite3.Connection, remote_path: str) -> str | None:
        row = conn.execute("SELECT preview_path FROM files WHERE remote_path = ?", (remote_path,)).fetchone()
        return row["preview_path"] if row else None

    def clear_previews(self, items: Iterable[tuple[str, str]]) -> None:
        """Забывает удалённые превью: пары (remote_path, путь превью).

        Строку, где за это время записали другое превью, не трогает.
        """
        with self._tx() as conn:
            conn.executemany(
                "UPDATE files SET preview_path = NULL WHERE remote_path = ? AND preview_path = ?",
                items,
            )

    def stale_previews(self) -> list[tuple[str, str]]:
        """Превью файлов, чьи оригиналы уже на месте: (remote_path, путь превью).

        Скачанные и найденные при докачке (skipped без маркера). Такие превью остались
        от прошлых версий или не удалились в прошлый раз. Снятые выбором (skipped с
        маркером) сюда не входят: их оригиналов в папке нет, превью — единственная копия.
        """
        return [(r["remote_path"], r["preview_path"]) for r in self._conn().execute(
            "SELECT remote_path, preview_path FROM files WHERE preview_path IS NOT NULL "
            "AND (status = 'downloaded' OR (status = 'skipped' AND error IS NULL))"
        )]

    def mark_failed(self, remote_path: str, error: str) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                UPDATE files
                   SET status = 'failed',
                       error = ?
                 WHERE remote_path = ?
                """,
                (error[:2000], remote_path),
            )

    def mark_deferred(self, remote_path: str, host: str, error: str,
                      preview_path: str | None = None) -> None:
        """Файл на молчащем сервере хранения: остаётся в очереди, попробуем в следующий раунд.

        preview_path — куда сохранено страховочное превью (если сохранено).
        """
        text = error if error.startswith(DEFERRED_MARKER) else DEFERRED_MARKER + error
        with self._tx() as conn:
            conn.execute(
                "UPDATE files SET status = 'pending', error = ?, storage_host = ?, "
                "preview_path = COALESCE(?, preview_path) WHERE remote_path = ?",
                (text[:2000], host or None, preview_path or None, remote_path),
            )

    def reset_failed_to_pending(self) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE files SET status='pending', error=NULL WHERE status='failed'"
            )
            return cur.rowcount

    def get_pending(self) -> Iterator[sqlite3.Row]:
        """pending-файлы от мелких к крупным, порциями по PENDING_CHUNK строк.

        Открытый SELECT нельзя держать всё скачивание: он держит снимок базы, и после
        записи другого процесса («Повторить ошибки», «Обновить список») каждая запись
        здесь падала бы с «database is locked», а журнал state.db-wal рос бы без предела.
        Поэтому сначала читаются номера строк (немного памяти и на сотни тысяч файлов),
        потом сами строки порциями — между порциями курсор закрыт. Строка, которая
        за это время перестала быть pending, пропускается.
        """
        conn = self._conn()
        ids = [r[0] for r in conn.execute("SELECT rowid FROM files WHERE status='pending' ORDER BY size ASC")]
        for start in range(0, len(ids), PENDING_CHUNK):
            chunk = ids[start:start + PENDING_CHUNK]
            rows = {r["rowid"]: r for r in conn.execute(
                "SELECT rowid, remote_path, size, md5, local_path, error, storage_host, preview_path, "
                "modified, created, downloaded_at, dated "
                f"FROM files WHERE status='pending' AND rowid IN ({','.join('?' * len(chunk))})",
                chunk,
            )}
            for rid in chunk:
                if rid in rows:
                    yield rows[rid]

    def dates_to_check(self) -> Iterator[list[DateRow]]:
        """Скачанные файлы, чью дату ещё не сверяли с Яндексом (file_dates), — порциями.

        Каждая порция — отдельный короткий запрос по возрастанию rowid: курсор не держит
        снимок базы весь проход, память не растёт с размером Диска, а строки «посмотреть
        в следующий раз» за один проход не читаются дважды. Сверенную строку помечает
        mark_dated; новая дата с Яндекса (сбор списка обновил modified) — повод сверить снова.
        """
        conn = self._conn()
        last = 0
        while True:
            rows = conn.execute(
                "SELECT rowid, remote_path, local_path, size, modified, created, downloaded_at FROM files "
                f"WHERE {_DATES_TO_CHECK} AND rowid > ? ORDER BY rowid LIMIT ?",
                (last, PENDING_CHUNK),
            ).fetchall()
            if not rows:
                return
            last = rows[-1]["rowid"]
            yield [DateRow(r["remote_path"], r["local_path"], r["size"], r["modified"],
                           r["downloaded_at"], r["created"])
                   for r in rows]

    def mark_dated(self, items: Iterable[tuple[float | None, str]]) -> None:
        """Дату копии сверили с Яндексом: items — (modified на момент сверки, remote_path)."""
        items = list(items)
        if not items:
            return
        with self._tx() as conn:
            conn.executemany("UPDATE files SET dated = ? WHERE remote_path = ?", items)

    # ── даты папок ────────────────────────────────────────────────────

    def save_folders_batch(self, items: Iterable[tuple[str, float | None, float | None]]) -> None:
        """Сохраняет (remote_path, created, modified) папок Диска. Уже известные не затирает NULL-ами."""
        rows = [(p.rstrip("/"), c, m) for p, c, m in items if p and p.rstrip("/") not in ("", "disk:")]
        if not rows:
            return
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO folders (remote_path, created, modified)
                VALUES (?, ?, ?)
                ON CONFLICT(remote_path) DO UPDATE SET
                    created = COALESCE(excluded.created, folders.created),
                    modified = COALESCE(excluded.modified, folders.modified)
                """,
                rows,
            )

    def get_folder_dates(self) -> dict[str, tuple[float | None, float | None]]:
        """Все сохранённые даты папок: remote_path → (created, modified)."""
        rows = self._conn().execute("SELECT remote_path, created, modified FROM folders").fetchall()
        return {r["remote_path"]: (r["created"], r["modified"]) for r in rows}

    def known_folder_paths(self) -> set[str]:
        """Папки, для которых в таблице folders уже известна хотя бы одна дата."""
        rows = self._conn().execute(
            "SELECT remote_path FROM folders WHERE created IS NOT NULL OR modified IS NOT NULL"
        ).fetchall()
        return {r[0] for r in rows}

    def unique_parent_folders(self) -> set[str]:
        """Все уникальные родительские папки из таблицы files (disk:/Фото, disk:/Фото/2023, ...)."""
        parents: set[str] = set()
        for (rpath,) in self._conn().execute("SELECT remote_path FROM files"):
            if not rpath:
                continue
            cur = rpath.rstrip("/")
            while True:
                idx = cur.rfind("/")
                if idx <= 5:  # 'disk:/' имеет длину 6
                    break
                cur = cur[:idx]
                if cur in parents:
                    break  # все предки cur уже добавлены
                parents.add(cur)
        return parents

    def derive_folder_dates_from_files(self) -> dict[str, tuple[float | None, float | None]]:
        """Запасной расчёт дат папок по файлам внутри них: (min created/modified, max modified)."""
        bounds: dict[str, list[float]] = {}
        for rpath, mod, cr in self._conn().execute(
            "SELECT remote_path, modified, created FROM files "
            "WHERE modified IS NOT NULL OR created IS NOT NULL"
        ):
            if not rpath:
                continue
            c_val = min(x for x in (cr, mod) if x is not None)
            m_val = mod if mod is not None else cr
            cur = rpath.rstrip("/")
            while True:
                idx = cur.rfind("/")
                if idx <= 5:
                    break
                cur = cur[:idx]
                b = bounds.get(cur)
                if b is None:
                    bounds[cur] = [c_val, m_val]
                else:
                    if c_val < b[0]:
                        b[0] = c_val
                    if m_val > b[1]:
                        b[1] = m_val
        return {k: (v[0], v[1]) for k, v in bounds.items()}

    def get_pending_stats(self) -> dict[str, int]:
        """Быстро возвращает количество и сумму байт pending файлов."""
        row = self._conn().execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS bytes FROM files WHERE status='pending'"
        ).fetchone()
        return {"count": int(row["n"] if row else 0), "bytes": int(row["bytes"] if row else 0)}

    def assign_local_paths(self, download_dir: str) -> None:
        """Детерминированно назначает и сохраняет local_path для pending/failed файлов.

        Учитывает существующие пути, санитизацию и коллизии регистра (Windows, macOS).
        Если пользователь сменил DOWNLOAD_DIR, старые назначения вне новой папки
        пересчитываются — иначе остаток очереди молча уехал бы в прежнюю папку.
        Пересчитываются и пути версий до 2.8 с именем длиннее, чем принимает файловая
        система (_never_writable): такой файл ни разу не записался и падал при каждом запуске.
        И назначения на место папки: «проект» рядом с папкой «Проект» на Windows и macOS — одно
        имя, и вся папка не создалась бы. Остальные назначенные пути внутри папки не
        пересчитываются; новые строки получают имена по правилу 2.3.1 (см. resolve_local_path).
        """
        root = path_key(os.path.abspath(download_dir)).rstrip("\\/")

        def under_root(path: str) -> bool:
            n = path_key(os.path.abspath(path))
            return n == root or n.startswith(root + os.sep)

        # Читаем состояние и считаем новые пути ВНЕ write-транзакции: на 300k файлов и
        # медленном диске файловые проверки не должны держать BEGIN IMMEDIATE для Web UI
        conn = self._conn()
        on_place: set[str] = {
            path_key(r["local_path"])
            for r in conn.execute(
                "SELECT local_path FROM files "
                "WHERE status IN ('downloaded', 'skipped') "
                "AND local_path IS NOT NULL AND local_path != ''"
            )
        }

        rows = conn.execute(
            "SELECT remote_path, local_path FROM files "
            "WHERE status IN ('pending', 'failed') ORDER BY remote_path ASC"
        ).fetchall()

        # Сначала регистрируем те, чьи назначения остаются в силе,
        # потом считаем новые — чтобы новые не столкнулись со старыми.
        kept: dict[str, str] = {}
        to_assign: list[str] = []
        for r in rows:
            lp = r["local_path"]
            # Путь занят копией другого файла (его переложила сюда сортировка) — назначаем новый
            if lp and under_root(lp) and not _never_writable(lp) and (key := path_key(lp)) not in on_place:
                kept[r["remote_path"]] = key
            else:
                to_assign.append(r["remote_path"])
        folders = _folders_of(on_place) | _folders_of(kept.values())
        if clash := {rp: key for rp, key in kept.items() if key in folders}:
            renamed = self._rename_files_in_place_of_folders(set(clash.values()))
            for rp in clash:
                if rp in renamed:
                    kept[rp] = path_key(renamed[rp])
                else:
                    del kept[rp]
                    to_assign.append(rp)

        assigned: list[str] = []
        if to_assign:
            assigned = self._assign_new_paths(download_dir, to_assign, on_place.union(kept.values()))
        # Папка нужна файлам из очереди, а её имя занял файл, скачанный раньше
        if blocked := on_place & (_folders_of(kept.values()) | _folders_of(map(path_key, assigned))):
            self._rename_files_in_place_of_folders(blocked)

    def _assign_new_paths(self, download_dir: str, to_assign: list[str], existing_paths: set[str]) -> list[str]:
        """Считает и записывает local_path файлов to_assign. existing_paths — занятые пути (path_key)."""
        # Имя папки файл не займёт: рядом с папкой «проект» файл «Проект» получит хеш
        for folder in self.unique_parent_folders():
            existing_paths.add(path_key(os.path.join(download_dir, *remote_parts(folder)[1])))

        # Сначала пути, которые не пришлось чистить: «a_b/x.txt» получит чистое имя,
        # а «a:b/x.txt» (после чистки тоже a_b/x.txt) — хеш. Сортировка устойчивая:
        # внутри групп порядок remote_path сохраняется.
        order = sorted(((not remote_path_is_clean(rp), rp) for rp in to_assign),
                       key=lambda t: t[0])
        dir_exists: dict[str, bool] = {}
        updates: list[tuple[str, str]] = []
        for dirty, rp in order:
            old = legacy_local_path(download_dir, rp) if dirty else None
            if old and path_key(old) not in existing_paths:
                folder = os.path.dirname(old)
                if folder not in dir_exists:
                    dir_exists[folder] = os.path.isdir(to_long_path(folder))
                # Файл уже лежит под именем до 2.3.1 (например, после «Забыть список
                # файлов») — оставляем это имя, а не качаем его второй раз под новым
                if dir_exists[folder] and os.path.isfile(to_long_path(old)):
                    existing_paths.add(path_key(old))
                    updates.append((old, rp))
                    continue
            updates.append((resolve_local_path(download_dir, rp, existing_paths), rp))

        chunk_size = 5000
        for start in range(0, len(updates), chunk_size):
            with self._tx() as tx:
                tx.executemany(
                    "UPDATE files SET local_path = ? WHERE remote_path = ?",
                    updates[start:start + chunk_size],
                )
        return [local for local, _rp in updates]

    def _rename_files_in_place_of_folders(self, blocked: set[str]) -> dict[str, str]:
        """Скачанный раньше файл занимает имя папки, которая теперь нужна, — даёт ему имя с хешем.

        Так складывали прежние версии: файл «проект» ложился на место папки «Проект», и все
        файлы этой папки потом падали при каждом запуске. blocked — занятые места (path_key).
        Переименовывается только нетронутая копия, которую скачала сама программа: тот же размер
        и та же дата. Всё остальное решает человек — что сделать, скажет текст ошибки.
        Возвращает переименованное: {remote_path: новый путь}.
        """
        renamed: dict[str, str] = {}
        rows = self._conn().execute(
            "SELECT remote_path, local_path, status, size, modified, dated, downloaded_at FROM files "
            "WHERE downloaded_at IS NOT NULL AND local_path IS NOT NULL AND local_path != ''"
        ).fetchall()
        for r in rows:
            old = r["local_path"]
            if path_key(old) not in blocked:
                continue
            folder, name = os.path.split(old)
            new = os.path.join(folder, name_with_tag(name, f"_{short_hash(r['remote_path'])}"))
            here, there = to_long_path(old), to_long_path(new)
            if os.path.isfile(here) and not os.path.islink(here):
                if r["status"] == "pending":
                    # Ждёт новой версии: размер и дата в базе уже новые, копию узнаём по прежней дате
                    ours = r["dated"] is not None and untouched_copy(old, r["dated"], None)
                else:
                    ours = r["size"] == file_size_safe(old) and (
                        untouched_copy(old, r["dated"], r["downloaded_at"]) or untouched_copy(old, r["modified"], None))
                if not ours or os.path.lexists(there):
                    continue
                try:
                    move_file(here, there)
                except OSError as e:
                    log.warning("Файл %s занимает имя папки, переименовать не вышло: %s", old, e)
                    continue
            elif os.path.lexists(here) and not os.path.isdir(here):
                continue  # ссылка — не наша
            elif r["size"] is None or file_size_safe(new) != r["size"]:
                # Файла на месте нет: значит, он уже переименован, а записать это в базу не успели, —
                # но только если рядом лежит файл с хешем и тем же размером
                continue
            with self._tx() as conn:
                conn.execute("UPDATE files SET local_path = ? WHERE remote_path = ? AND local_path = ?",
                             (new, r["remote_path"], old))
            renamed[r["remote_path"]] = new
            log.info("Файл %s занимал имя папки и теперь называется %s", old, os.path.basename(new))
        return renamed

    def part_named_paths(self) -> tuple[set[str], set[str]]:
        """Пути «….part», занятые файлами Диска: (ключи path_key их local_path, remote_path
        в нижнем регистре).

        Версии до 2.8 качали во временный «<файл>.part» рядом с файлом. Брошенный при остановке,
        он удаляется, только если такого пути нет у файла Диска — ни в папке, ни на Диске.
        """
        local: set[str] = set()
        remote: set[str] = set()
        for r in self._conn().execute(
            "SELECT remote_path, local_path FROM files "
            "WHERE remote_path LIKE '%.part' OR local_path LIKE '%.part'"
        ):
            if r["local_path"]:
                local.add(path_key(r["local_path"]))
            remote.add(r["remote_path"].lower())
        return local, remote

    def get_failed(self) -> Iterable[sqlite3.Row]:
        return self._conn().execute(
            "SELECT remote_path, size, md5, error FROM files WHERE status='failed'"
        )

    def get_gone_failed_paths(self) -> set[str]:
        """Упавшие файлы с пометкой «файла больше нет на Диске» — кандидаты на очистку после полного scan."""
        rows = self._conn().execute(
            "SELECT remote_path FROM files WHERE status = 'failed' "
            "AND (lower(substr(COALESCE(error, ''), 1, 40)) LIKE '%pathnotfound%' "
            "OR lower(substr(COALESCE(error, ''), 1, 6)) = 'gone |')"
        )
        return {str(r["remote_path"]) for r in rows}

    def prune_gone_failed(self, remote_paths: Iterable[str]) -> int:
        """Удаляет из БД упавшие с PathNotFound/gone строки, которых нет в свежем полном списке."""
        items = [(p,) for p in remote_paths if p]
        if not items:
            return 0
        removed = 0
        with self._tx() as conn:
            for start in range(0, len(items), 500):
                chunk = items[start:start + 500]
                cur = conn.executemany(
                    "DELETE FROM files WHERE remote_path = ? AND status = 'failed' "
                    "AND (lower(substr(COALESCE(error, ''), 1, 40)) LIKE '%pathnotfound%' "
                    "OR lower(substr(COALESCE(error, ''), 1, 6)) = 'gone |')",
                    chunk,
                )
                if cur.rowcount and cur.rowcount > 0:
                    removed += cur.rowcount
        return removed

    def get_all_downloaded(self) -> Iterable[sqlite3.Row]:
        """Файлы, которые лежат в папке: скачанные и найденные при докачке (skipped без маркера).

        Снятые выбором и дубликаты (skipped с пометкой в error) не скачивались — у них
        бывает назначенный local_path, но файла там нет и быть не должно. Порядок — по
        локальному пути: проверка читает файлы одной папки подряд.
        """
        return self._conn().execute(
            "SELECT remote_path, local_path, md5, size FROM files "
            "WHERE (status = 'downloaded' OR (status = 'skipped' AND error IS NULL)) "
            "AND local_path IS NOT NULL AND local_path != '' ORDER BY local_path"
        )

    def save_verify_problems(self, problems: Iterable[tuple[str, str]]) -> None:
        """Запоминает итог проверки скачанного: пары (remote_path, вид). Прошлый итог стирается."""
        with self._tx() as conn:
            conn.execute("DELETE FROM verify_problems")
            conn.executemany(
                "INSERT OR REPLACE INTO verify_problems (remote_path, kind) VALUES (?, ?)", problems
            )

    def get_verify_cache(self) -> dict[str, tuple[int, int, str]]:
        """Кэш проверенных MD5: path_key(local_path) → (size, mtime_ns, md5)."""
        rows = self._conn().execute(
            "SELECT local_path, size, mtime_ns, md5 FROM verify_cache"
        ).fetchall()
        return {path_key(r["local_path"]): (int(r["size"]), int(r["mtime_ns"]), str(r["md5"])) for r in rows}

    def save_verify_cache(self, entries: Iterable[tuple[str, int, int, str]]) -> None:
        """Сохраняет (local_path, size, mtime_ns, md5) для ускорения повторных проверок."""
        rows = [(path_key(lp), int(size), int(mtime_ns), str(md5)) for lp, size, mtime_ns, md5 in entries]
        if not rows:
            return
        with self._tx() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO verify_cache (local_path, size, mtime_ns, md5) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )

    def requeue_verify_problems(self, kinds: Iterable[str] = ("missing", "size", "md5"),
                                download_dir: str | None = None) -> tuple[int, int, int]:
        """«Скачать недостающие» и «Заменить повреждённые»: файлы этих видов из итога проверки —
        снова в очередь. Возвращает (вернулось в очередь, отложено старых копий, не удалось отложить).

        Испорченную копию не затираем: она уезжает в <папка скачивания>/_заменённые (utils.set_aside) —
        вдруг это правка самого человека, — и место для новой копии свободно. Копия, которую
        переложить не вышло (открыта в другой программе), остаётся в итоге проверки и в очередь
        не возвращается. Виды, которых не просили, остаются в итоге как были.
        """
        kinds = tuple(kinds)
        marks = ",".join("?" * len(kinds))
        downloaded = "(f.status = 'downloaded' OR (f.status = 'skipped' AND f.error IS NULL))"
        rows = self._conn().execute(
            f"SELECT p.remote_path, p.kind, f.local_path FROM verify_problems p "
            f"JOIN files f ON f.remote_path = p.remote_path WHERE p.kind IN ({marks}) AND {downloaded}", kinds
        ).fetchall()
        back: list[tuple[str]] = []
        moved = kept = 0
        for r in rows:
            local = r["local_path"]
            if r["kind"] != "missing" and download_dir and local:
                try:
                    if set_aside(download_dir, local):
                        moved += 1
                except OSError:
                    kept += 1
                    continue
            back.append((r["remote_path"],))
        with self._tx() as conn:
            conn.executemany(
                "UPDATE files SET status = 'pending', error = NULL, storage_host = NULL, downloaded_at = NULL "
                "WHERE remote_path = ?", back)
            conn.executemany("DELETE FROM verify_problems WHERE remote_path = ?", back)
            # Файлы этих видов, которые уже не скачаны (снова в очереди, сняты выбором), — из итога прочь
            conn.execute(
                f"DELETE FROM verify_problems WHERE kind IN ({marks}) AND remote_path NOT IN "
                f"(SELECT f.remote_path FROM files f WHERE {downloaded})", kinds)
        return len(back), moved, kept

    def get_stats(self) -> dict[str, int]:
        """Счётчики по статусам и объёмы. bytes_downloaded — только то, что лежит в папке:
        скачанное и найденное при докачке. Снятые выбором и дубли (skipped с пометкой) не в счёт."""
        rows = self._conn().execute(
            "SELECT status, COUNT(*) AS n, COALESCE(SUM(size), 0) AS bytes FROM files GROUP BY status"
        ).fetchall()
        stats: dict[str, int] = {
            "pending": 0,
            "downloaded": 0,
            "failed": 0,
            "skipped": 0,
            "total": 0,
            "bytes_total": 0,
            "bytes_downloaded": 0,
        }
        for r in rows:
            stats[r["status"]] = r["n"]
            stats["total"] += r["n"]
            stats["bytes_total"] += r["bytes"] or 0
            if r["status"] in ("downloaded", "skipped"):
                stats["bytes_downloaded"] += r["bytes"] or 0
        not_saved = self._conn().execute(
            "SELECT COALESCE(SUM(size), 0) FROM files WHERE status = 'skipped' AND error IS NOT NULL"
        ).fetchone()[0]
        stats["bytes_downloaded"] -= not_saved
        return stats

    def get_deferred_stats(self) -> dict[str, int]:
        """Отложенные файлы (их серверы хранения молчат): сколько, сколько байт, на скольких серверах.

        Это часть pending: get_stats() считает их вместе с ещё не пробованными файлами.
        """
        row = self._conn().execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS b, COUNT(DISTINCT storage_host) AS h "
            "FROM files WHERE status = 'pending' AND error LIKE ?",
            (DEFERRED_MARKER + "%",),
        ).fetchone()
        return {"files": int(row["n"]), "bytes": int(row["b"]), "hosts": int(row["h"])}

    def last_downloaded_at(self) -> str | None:
        """Когда последний раз скачался файл (UTC, как в колонке downloaded_at)."""
        row = self._conn().execute(
            "SELECT MAX(downloaded_at) AS at FROM files WHERE status = 'downloaded'"
        ).fetchone()
        return row["at"] if row else None

    def get_existing_remote_paths(self) -> set[str]:
        """Все уже зарегистрированные пути — для инкрементального scan."""
        return {
            row["remote_path"]
            for row in self._conn().execute("SELECT remote_path FROM files")
        }

    def __enter__(self) -> State:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        """Закрывает все соединения, открытые в любых потоках."""
        with self._all_conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._tls.conn = None
