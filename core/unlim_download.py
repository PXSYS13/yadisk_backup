"""Сборка списка файлов безлимитного фото-хранилища через web API Диска.

Использует cookies.json (экспортированные из браузера расширением Cookie-Editor).
Запоминает все файлы в unlim_state.db со статусом 'pending'. Само скачивание —
в unlim_worker.py (можно запускать несколько параллельно).

Список берётся постранично из папки /photounlim (mpfs/list) — с размерами и MD5.
Фотосрез (photoslice) — запасной путь, когда mpfs/list не нашёл ни одного файла: с октября
2026 Яндекс отдаёт его пустым, а из того, что он отдаёт, берутся только файлы безлимита.

CLI:
  uv run core/unlim_download.py --collect       # собрать список безлимита
  uv run core/unlim_download.py --status        # показать статус БД
  uv run core/unlim_download.py --retry-failed  # вернуть упавшие и зависшие в очередь
  uv run core/unlim_download.py --verify        # все ли скачанные файлы на месте, размер и MD5
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from tqdm import tqdm

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.append(_PROJECT_ROOT)

from file_dates import plausible  # noqa: E402
from unlim_common import (  # noqa: E402
    DOWNLOAD_DIR,
    LOG_DIR,
    UNLIM_DB_FILE as DB_FILE,
    UNLIM_SCHEMA as SCHEMA,
    AuthExpiredError,
    CookiesFormatError,
    UnlimError,
    YandexUnavailableError,
    api_call,
    connect_unlim_db,
    ensure_attempts_column,
    get_sk_uid,
    get_unlim_verify_cache,
    load_cookies,
    make_session,
    reset_failed_files,
    save_unlim_verify_cache,
    save_verify_problems,
)
from utils import (  # noqa: E402
    EXIT_AUTH,
    EXIT_DISK_FULL,
    EXIT_OUTAGE,
    EXIT_PARTIAL,
    TELEGRAM_CHANNEL,
    ensure_utf8_stdio,
    files_text,
    human_bytes,
    is_sqlite_disk_error,
    remove_preview,
    sqlite_tx,
)
from verify import (  # noqa: E402
    Item as VerifyItem,
    run_check,
)

LOG_FILE = os.path.join(LOG_DIR, "unlim.log")
# Сколько кластеров (дней) запрашиваем одним вызовом API
CLUSTER_BATCH = 15
# Безлимит во внутреннем API Диска (mpfs); фотосрез называет те же файлы «photounlim:/имя»
UNLIM_ROOT = "/photounlim"
LIST_PAGE = 1000
# etime — когда снято фото или видео: эту дату получит скачанная копия (file_dates)
LIST_META = "size,md5,mimetype,mediatype,etime"
# Страница списка не пришла и после повторов api_call: ещё попытки через столько секунд.
# Иначе один сбой Яндекса посреди большого безлимита начинал весь сбор заново
LIST_PAGE_PAUSES = (30, 60)

log = logging.getLogger("unlim")


class ListBroken(UnlimError):
    """mpfs/list оборвался посреди списка. Прочитанные страницы уже в базе, seen — сколько в них файлов."""

    def __init__(self, seen: int, cause: BaseException):
        super().__init__(str(cause))
        self.seen = seen
        self.cause = cause


def is_unlim_id(file_id: str) -> bool:
    """Файл безлимита: путь mpfs «/photounlim/…» или имя фотосреза «photounlim:/…»."""
    return file_id.startswith((UNLIM_ROOT + "/", "photounlim:"))


def unlim_twin(file_id: str) -> str:
    """Тот же файл под другим именем: mpfs «/photounlim/имя» ↔ фотосрез «photounlim:/имя»."""
    if file_id.startswith("photounlim:"):
        return UNLIM_ROOT + file_id[len("photounlim:"):]
    return "photounlim:" + file_id[len(UNLIM_ROOT):]


def _setup_logging() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    logging.basicConfig(filename=LOG_FILE, level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s | %(levelname)s | %(message)s")


# ── DB ──────────────────────────────────────────────────────────────────────

_tls = threading.local()


def db() -> sqlite3.Connection:
    c = getattr(_tls, "c", None)
    if c is None:
        c = sqlite3.connect(DB_FILE, timeout=30, isolation_level=None,
                            check_same_thread=False)
        try:
            c.execute("PRAGMA journal_mode=WAL;")
            c.execute("PRAGMA synchronous=NORMAL;")
            c.row_factory = sqlite3.Row
        except BaseException:
            c.close()
            raise
        _tls.c = c
    return c


def close_db() -> None:
    """Закрывает соединение SQLite текущего потока (если открыто)."""
    c = getattr(_tls, "c", None)
    if c is not None:
        _tls.c = None
        try:
            c.close()
        except sqlite3.Error:
            pass


def db_init():
    c = db()
    c.executescript(SCHEMA)
    ensure_attempts_column(DB_FILE)


def status_counts() -> dict[str, int]:
    return {r["status"]: r["n"] for r in db().execute(
        "SELECT status, COUNT(*) AS n FROM unlim_files GROUP BY status"
    )}


# ── Сбор через mpfs/list ────────────────────────────────────────────────────


def list_unlim_page(s, sk, uid, offset: int, amount: int = LIST_PAGE) -> list[dict]:
    """Одна страница /photounlim. Первый элемент ответа — сама папка."""
    data = api_call(s, sk, uid, "mpfs/list",
                    {"path": UNLIM_ROOT, "amount": amount, "offset": offset, "meta": LIST_META})
    if not isinstance(data, list):
        raise RuntimeError(f"mpfs/list: ожидался список, пришёл {type(data).__name__}: {str(data)[:200]}")
    return data


def listed_time(item: dict) -> float | None:
    """Дата для скачанной копии: когда снято (etime), а без неё — когда загружено или менялось (mtime).

    По дате съёмки Яндекс сам раскладывает фото и видео в «Фото»; загружают их в Безлимит
    часто годы спустя. Других дат mpfs не знает: исходной даты с телефона у Яндекса нет.
    """
    meta = item.get("meta") or {}
    return plausible(item.get("etime") or meta.get("etime")) or plausible(item.get("mtime"))


def save_listed_files(items: list[dict]) -> int:
    """Добавляет файлы из mpfs/list, возвращает число новых.

    Уже известный файл (в том числе собранный фотосрезом как 'photounlim:/имя') не
    дублируется — ему только записываются размер, MD5 и дата из mpfs, они точнее. Скачанный
    файл, чей MD5 на Диске изменился, возвращается в очередь: бэкап догоняет новую версию.
    """
    valid: list[tuple[dict, str, str]] = []
    candidates: list[str] = []
    seen_cand: set[str] = set()
    for f in items:
        path = f.get("path") or ""
        if not path.startswith(UNLIM_ROOT + "/"):
            continue
        alt = unlim_twin(path)
        valid.append((f, path, alt))
        for fid in (path, alt):
            if fid not in seen_cand:
                seen_cand.add(fid)
                candidates.append(fid)
    if not valid:
        return 0

    added = 0
    with sqlite_tx(db()) as c:
        existing: dict[str, str | None] = {}
        for start in range(0, len(candidates), 500):
            chunk = candidates[start:start + 500]
            marks = ",".join("?" * len(chunk))
            for fid, md5_val in c.execute(
                f"SELECT file_id, md5 FROM unlim_files WHERE file_id IN ({marks})",
                chunk,
            ):
                existing[fid] = md5_val

        inserts: list[tuple] = []
        updates: list[dict] = []
        for f, path, alt in valid:
            meta = f.get("meta") or {}
            size = int(meta.get("size") or 0)
            md5 = meta.get("md5") or None
            mime = meta.get("mimetype") or meta.get("mediatype")
            when = listed_time(f)
            matched = [fid for fid in (path, alt) if fid in existing]
            if matched:
                for fid in matched:
                    updates.append({"id": fid, "size": size, "md5": md5, "mime": mime, "date": when})
                continue
            inserts.append((path, f.get("name") or path.rsplit("/", 1)[-1], size, md5, mime, when))
            existing[path] = md5
            added += 1

        if inserts:
            c.executemany(
                "INSERT INTO unlim_files (file_id, name, size, md5, mime, file_time, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending')",
                inserts,
            )
        if updates:
            c.executemany(
                "UPDATE unlim_files SET "
                "status = CASE WHEN status = 'downloaded' AND :md5 IS NOT NULL AND md5 IS NOT NULL "
                "AND md5 <> :md5 THEN 'pending' ELSE status END, "
                "size = COALESCE(NULLIF(:size, 0), size), md5 = COALESCE(:md5, md5), "
                "mime = COALESCE(mime, :mime), file_time = COALESCE(:date, file_time), "
                # Файл снова в Безлимите (вернули из Корзины) — отметка чистки устарела
                "trashed_at = NULL WHERE file_id = :id "
                # Строки, где ничего не изменилось, не переписываем: при повторном сборе это почти
                # все, а на 250 000 файлов — гигабайты записи и воркеры, ждущие базу
                "AND (size IS NOT COALESCE(NULLIF(:size, 0), size) OR md5 IS NOT COALESCE(:md5, md5) "
                "OR mime IS NOT COALESCE(mime, :mime) OR file_time IS NOT COALESCE(:date, file_time) "
                "OR trashed_at IS NOT NULL)",
                updates,
            )
    return added


def drop_rows_outside_unlim() -> int:
    """Убирает из очереди строки старого списка, которые лежат не в безлимите. Сколько убрано.

    До октября 2026 список собирал фотосрез, а он отдаёт все фото аккаунта — и с обычного
    Диска тоже. Такие файлы скачивает ветка Диска; отсюда они ушли бы второй копией в
    _unlim. Зовётся только после полного списка mpfs/list: тогда известно, что безлимит —
    это /photounlim (фотосрез называл те же файлы «photounlim:/имя»). Скачанное не трогаем.
    """
    c = db()
    rows = c.execute(
        "SELECT file_id, preview_path FROM unlim_files WHERE status IN ('pending', 'failed') "
        "AND substr(file_id, 1, ?) != ? AND substr(file_id, 1, ?) != ?",
        (len(UNLIM_ROOT) + 1, UNLIM_ROOT + "/", len("photounlim:"), "photounlim:"),
    ).fetchall()
    if not rows:
        return 0
    # Превью таких строк — копии фото Диска; у Диска свои превью
    for r in rows:
        remove_preview(r["preview_path"], DOWNLOAD_DIR)
    with sqlite_tx(c):
        c.executemany("DELETE FROM unlim_files WHERE file_id=? AND status IN ('pending', 'failed')",
                      [(r["file_id"],) for r in rows])
    log.info("убрано строк старого списка вне безлимита: %d", len(rows))
    return len(rows)


def prune_gone_failed_unlim(seen_paths: set[str]) -> int:
    """Убирает из unlim_files упавшие с gone/PathNotFound строки, которых нет в полном списке mpfs/list."""
    c = db()
    rows = c.execute(
        "SELECT file_id FROM unlim_files WHERE status = 'failed' "
        "AND (lower(substr(COALESCE(error, ''), 1, 6)) = 'gone |' "
        "OR lower(substr(COALESCE(error, ''), 1, 40)) LIKE '%pathnotfound%')"
    ).fetchall()
    stale = [
        (str(r["file_id"]),)
        for r in rows
        if is_unlim_id(str(r["file_id"]))
        and str(r["file_id"]) not in seen_paths
        and unlim_twin(str(r["file_id"])) not in seen_paths
    ]
    if not stale:
        return 0
    with sqlite_tx(c):
        c.executemany(
            "DELETE FROM unlim_files WHERE file_id = ? AND status = 'failed' "
            "AND (lower(substr(COALESCE(error, ''), 1, 6)) = 'gone |' "
            "OR lower(substr(COALESCE(error, ''), 1, 40)) LIKE '%pathnotfound%')",
            stale,
        )
    log.info("mpfs/list: убраны пропавшие failed-строки безлимита: %d", len(stale))
    return len(stale)


def _list_page_patiently(s, sk, uid, offset: int) -> list[dict]:
    """Страница списка; не пришла — ещё попытки с паузами LIST_PAGE_PAUSES. Отказ во входе — сразу наружу."""
    for pause in LIST_PAGE_PAUSES:
        try:
            return list_unlim_page(s, sk, uid, offset)
        except AuthExpiredError:
            raise
        except Exception as e:
            log.warning("mpfs/list offset=%d: %s — повтор через %d с", offset, e, pause)
            print(f"  Яндекс не отдал часть списка — пробую ещё раз через {pause} с", flush=True)
            time.sleep(pause)
    return list_unlim_page(s, sk, uid, offset)


def collect_via_list(s, sk, uid, on_page: Callable[[list[dict]], None] | None = None) -> int:
    """Весь безлимит постранично. Возвращает, сколько файлов увидели.

    Первая страница не пришла — её исключение наружу: mpfs/list недоступен. Оборвался дальше —
    ListBroken: прочитанные страницы уже в базе. on_page получает файлы каждой записанной страницы.
    """
    print("\nЧитаю список безлимита (mpfs/list)...", flush=True)
    seen = added = 0
    total_bytes = 0
    dirs: list[str] = []
    offset = 0
    # Пути, уже присланные в этом сборе. Полная страница без единого нового значит, что Яндекс
    # повторяет страницы: без этой проверки сбор шёл бы бесконечно, а «Найдено» всё росло
    known: set[str] = set()
    while True:
        try:
            # Терпеливо — только посреди списка: там сбой стоил бы всего уже прочитанного
            page = _list_page_patiently(s, sk, uid, offset) if offset else list_unlim_page(s, sk, uid, offset)
        except AuthExpiredError as e:
            # sk живёт несколько часов: при долгом сборе обновляем его и повторяем текущую страницу 1 раз
            try:
                new_sk, new_uid = get_sk_uid(s)
            except Exception:
                new_sk, new_uid = sk, uid
            if new_sk and new_sk != sk:
                sk, uid = new_sk, new_uid
                log.info("mpfs/list: обновил sk на offset=%d, повторяю страницу", offset)
                try:
                    page = _list_page_patiently(s, sk, uid, offset) if offset else list_unlim_page(s, sk, uid, offset)
                except Exception as e2:
                    if not offset:
                        raise
                    raise ListBroken(seen, e2) from e2
            else:
                if not offset:
                    raise
                raise ListBroken(seen, e) from e
        except Exception as e:
            if not offset:
                raise
            raise ListBroken(seen, e) from e
        children = [x for x in page if (x.get("path") or "").rstrip("/") != UNLIM_ROOT]
        fresh = []
        for x in children:
            if x.get("path") not in known:
                known.add(x.get("path"))
                fresh.append(x)
        full = len(children) >= LIST_PAGE
        if full and not fresh:
            raise ListBroken(seen, RuntimeError(
                f"Яндекс повторяет уже присланные страницы списка (с {offset}-го файла)"))
        files = [x for x in fresh if x.get("type") == "file"]
        dirs += [str(x.get("path") or "") for x in fresh if x.get("type") != "file"]
        try:
            added += save_listed_files(files)
        except Exception as e:  # база не записалась (место?) — прочитанное раньше уже в ней
            raise ListBroken(seen, e) from e
        seen += len(files)
        total_bytes += sum(int((x.get("meta") or {}).get("size") or 0) for x in files)
        print(f"  Найдено: {seen} файлов ({human_bytes(total_bytes)}), новых {added}", flush=True)
        if on_page is not None:
            on_page(files)
        if not full:
            break
        offset += len(children)
    if dirs:
        log.warning("mpfs/list: в %s есть вложенные папки (%d) — их содержимое не собрано", UNLIM_ROOT, len(dirs))
        # Эту строку читает Rescue: Главная скажет о папках человеку и не напишет «все файлы сохранены»
        print("nested_folders | " + json.dumps({"count": len(dirs), "examples": dirs[:3]}, ensure_ascii=False),
              flush=True)
        print(f"  ⚠️ В безлимите есть вложенные папки ({len(dirs)}): файлы внутри них программа пока не "
              f"скачивает. Если они вам нужны, напишите нам: {TELEGRAM_CHANNEL}", flush=True)
    else:
        pruned = prune_gone_failed_unlim(known)
        if pruned:
            print(f"  ↷ Убрал из списка пропавшие файлы безлимита: {files_text(pruned)}", flush=True)
    log.info("mpfs/list: %d файлов, %s, новых %d", seen, human_bytes(total_bytes), added)
    return seen


# ── Логика сбора photoslice ─────────────────────────────────────────────────


def init_snapshot(s, sk, uid) -> str:
    d = api_call(s, sk, uid, "intapi/photo-init-snapshot")
    psid = d.get("photoslice_id")
    if not psid:
        raise RuntimeError(f"no photoslice_id in {d}")
    return psid


def get_all_clusters(s, sk, uid, psid, batch_size: int = 5000) -> list[dict]:
    """Получаем плоский список всех кластеров (дни) с поддержкой пагинации."""
    all_items: list[dict] = []
    offset = 0
    while True:
        snap = api_call(
            s, sk, uid, "intapi/photo-get-snapshot",
            {"id": psid, "locale": "ru", "amount": batch_size, "offset": offset},
        )
        items = snap.get("items", []) if isinstance(snap, dict) else []
        if not items:
            break
        all_items.extend(items)
        if len(items) < batch_size:
            break
        offset += len(items)
    return all_items


def save_clusters(items: list[dict]):
    """Сохраняет кластеры (дни). Если в известном дне стало больше файлов —
    он перезапрашивается: иначе новые фото в старых днях никогда не попадут в бэкап.
    """
    with sqlite_tx(db()) as c:
        c.executemany(
            """INSERT INTO unlim_clusters (cluster_id, size) VALUES (?, ?)
               ON CONFLICT(cluster_id) DO UPDATE SET
                   fetched = CASE WHEN excluded.size <> unlim_clusters.size THEN 0 ELSE fetched END,
                   size = excluded.size""",
            [(it.get("id"), int(it.get("size", 0) or 0)) for it in items],
        )


def fetch_cluster_resources(s, sk, uid, psid, cluster_rows: list[dict]) -> int:
    """Запрашивает файлы для пачки кластеров."""
    clusters_map = {}
    for row in cluster_rows:
        size = max(int(row["size"] or 0), 1)
        clusters_map[row["cluster_id"]] = {"range": [0, max(size - 1, 0)]}
    res = api_call(s, sk, uid, "intapi/photo-get-clusters-with-resources", {
        "photosliceId": psid,
        "clusters": clusters_map,
        "hideScreenshots": False,
    })
    fetched = (res.get("clusters") or {}).get("fetched") or []
    added = 0
    with sqlite_tx(db()) as c:
        for cl in fetched:
            cid = cl.get("id")
            for f in cl.get("items", []) or []:
                fid = f.get("id") or f.get("resource_id")
                # Фотосрез отдаёт все фото аккаунта: и обычного Диска (их качает ветка Диска,
                # отсюда они ушли бы второй копией в _unlim), и корзины (их не скачать). Берём
                # только безлимит
                if not fid or not is_unlim_id(fid):
                    continue
                name = f.get("name") or fid.rsplit("/", 1)[-1]
                size = int(f.get("size", 0) or 0)
                md5 = f.get("md5") or f.get("etag")
                mime = f.get("mimetype") or f.get("type")
                # Файл, который mpfs/list уже записал как «/photounlim/имя», второй строкой не нужен
                added += c.execute(
                    """INSERT INTO unlim_files
                       (file_id, cluster_id, name, size, md5, mime, status)
                       SELECT ?, ?, ?, ?, ?, ?, 'pending'
                       WHERE NOT EXISTS (SELECT 1 FROM unlim_files WHERE file_id IN (?, ?))""",
                    (fid, cid, name, size, md5, mime, fid, unlim_twin(fid)),
                ).rowcount
            c.execute("UPDATE unlim_clusters SET fetched=1 WHERE cluster_id=?",
                      (cid,))
    return added


# ── CLI ─────────────────────────────────────────────────────────────────────


def collect_via_photoslice(s, sk, uid) -> int | None:
    """Запасной сбор через фотосрез. Возвращает 2, если куки протухли."""
    psid = init_snapshot(s, sk, uid)
    print("  ✓ photoslice_id получен")

    clusters = get_all_clusters(s, sk, uid, psid)
    print(f"  ✓ кластеров (дней с фото): {len(clusters)}")
    save_clusters(clusters)

    todo = [dict(r) for r in db().execute(
        "SELECT cluster_id, size FROM unlim_clusters WHERE fetched=0"
    )]
    print(f"\nЗапрашиваю файлы для {len(todo)} кластеров...")
    bar = tqdm(total=len(todo), unit="cluster", disable=not sys.stderr.isatty())
    added_total = 0
    failed_batches = 0
    try:
        for i in range(0, len(todo), CLUSTER_BATCH):
            batch = todo[i:i + CLUSTER_BATCH]
            try:
                added_total += fetch_cluster_resources(s, sk, uid, psid, batch)
            except AuthExpiredError as e:
                # Куки протухли посреди сбора — дальше бессмысленно, и это не «успех»
                print(f"\n❌ auth_expired | Ошибка авторизации: {e}")
                print("   Обновите cookies.json в Web UI или браузере и запустите сбор заново.")
                return EXIT_AUTH
            except Exception as e:
                if isinstance(e, sqlite3.Error):
                    raise  # ошибка БД — следующие пачки не запишутся тоже
                failed_batches += 1
                log.error(f"batch {i}: {e}")
                time.sleep(2)
            bar.update(len(batch))
            bar.set_postfix(files=added_total)
    finally:
        bar.close()
    if failed_batches > 0:
        return EXIT_OUTAGE
    return None


def _session_alive(s) -> bool:
    """True, если Яндекс по-прежнему пускает по этим кукам (сбой связи — не повод их менять)."""
    try:
        get_sk_uid(s)
        return True
    except AuthExpiredError:
        return False
    except Exception:
        return True


def _db_disk_full(e: BaseException) -> int:
    """База не записалась: место кончилось или диск отключён — это код 4, а не «Яндекс не отвечает»."""
    print(f"❌ local_disk | Не получается записать базу unlim_state.db: {e}. "
          f"Освободите место или проверьте, что диск подключён.")
    return EXIT_DISK_FULL


def _db_error(e: BaseException) -> int:
    """Локальная ошибка SQLite (нехватка места проверяется отдельно) — не сбой Яндекса."""
    log.error("ошибка локальной БД unlim_state.db: %s", e)
    print(f"❌ Ошибка локальной базы unlim_state.db: {e}.", flush=True)
    return EXIT_PARTIAL


def cmd_collect():
    try:
        return _collect()
    except sqlite3.Error as e:
        if is_sqlite_disk_error(e):
            return _db_disk_full(e)
        return _db_error(e)
    finally:
        close_db()


def _collect():
    db_init()
    try:
        s = make_session(load_cookies())
    except CookiesFormatError as e:
        print(f"❌ auth_expired | {e}")
        return EXIT_AUTH
    except (ValueError, OSError) as e:  # битый JSON, не тот файл, нет прав на чтение
        print(f"❌ auth_expired | Не получается прочитать cookies.json ({e}). "
              f"Обновите доступ к Безлимиту в «Настройках».")
        return EXIT_AUTH
    try:
        try:
            sk, uid = get_sk_uid(s)
        except AuthExpiredError as e:
            print(f"❌ auth_expired | Ошибка авторизации: {e}")
            print("   Обновите cookies.json в Web UI или браузере.")
            return EXIT_AUTH
        except YandexUnavailableError as e:
            print(f"❌ server_50x | Яндекс не отвечает: {e}. Список соберу при следующей попытке.")
            return EXIT_OUTAGE
        except UnlimError as e:
            # Страница пришла, но без sk/uid: капча или новая вёрстка — повторим позже,
            # это не повод ни менять куки, ни считать список собранным
            print(f"❌ server_50x | Не удалось войти в веб-версию Диска: {e}. Повторю позже.")
            return EXIT_OUTAGE
        print(f"  ✓ uid={uid}, sk OK")

        list_error = None
        try:
            listed = collect_via_list(s, sk, uid)
        except Exception as e:  # noqa: BLE001 — разбираем ниже
            listed = e.seen if isinstance(e, ListBroken) else 0
            cause = e.cause if isinstance(e, ListBroken) else e
            if is_sqlite_disk_error(cause):
                return _db_disk_full(cause)
            if isinstance(cause, sqlite3.Error):
                return _db_error(cause)
            if isinstance(cause, AuthExpiredError):
                # 401/403 на внутренний метод бывает и при живых куках — перепроверяем вход
                if not _session_alive(s):
                    print(f"\n❌ auth_expired | Ошибка авторизации: {cause}")
                    print("   Обновите cookies.json в Web UI или браузере и запустите сбор заново.")
                    return EXIT_AUTH
                list_error = f"Яндекс отклонил запрос списка ({cause}), хотя вход действует"
            else:
                list_error = str(cause)
            log.error(f"mpfs/list: {list_error}")
        if listed and list_error:
            print(f"  ⚠️ Список безлимита оборвался ({list_error}). Уже найденное сохранено: {files_text(listed)}")
        # Фотосрез — только когда mpfs/list не нашёл ни одного файла: после части списка он
        # ничего не добавил бы, кроме риска вторых копий
        if not listed:
            if list_error:
                print(f"  ⚠️ Список через mpfs/list не получен ({list_error}) — пробую фотосрез")
            try:
                code = collect_via_photoslice(s, sk, uid)
            except AuthExpiredError as e:
                if not _session_alive(s):
                    print(f"\n❌ auth_expired | Ошибка авторизации: {e}")
                    print("   Обновите cookies.json в Web UI или браузере и запустите сбор заново.")
                    return EXIT_AUTH
                list_error = list_error or str(e)
                code = None
            except Exception as e:  # noqa: BLE001 — запасной путь не должен ронять сбор
                if is_sqlite_disk_error(e):
                    return _db_disk_full(e)
                if isinstance(e, sqlite3.Error):
                    return _db_error(e)
                log.error(f"photoslice: {e}")
                list_error = list_error or str(e)
                code = None
            if code:
                return code
        if not list_error:
            dropped = drop_rows_outside_unlim()
            if dropped:
                print(f"  ↷ Убрал из очереди {dropped} файлов старого списка: они лежат на обычном Диске, "
                      f"их скачивает Диск")

        stats = status_counts()
        if not stats and list_error:
            print(f"❌ server_50x | Яндекс не отдал список файлов безлимита: {list_error}. "
                  f"Повторю позже — уже собранное не теряется.")
            return EXIT_OUTAGE
        print(f"\n  ✓ Файлов в БД: {sum(stats.values())}")
        for k, v in stats.items():
            print(f"     {k}: {v}")
        if not stats:
            print("  ⚠️ Яндекс не вернул ни одного файла безлимита. Если в веб-версии Диска фото есть — "
                  "обновите cookies.json и запустите сбор ещё раз.")
        if list_error:
            # Часть страниц прочитать не удалось: собранное сохранено, но список неполный —
            # код 3, чтобы Web UI не запомнил его как полный на 6 часов
            print(f"❌ server_50x | Список безлимита получен не полностью: {list_error}. "
                  f"Уже собранное не теряется — дособеру при следующей попытке.")
            return EXIT_OUTAGE
    finally:
        try:
            s.close()
        except Exception:
            pass


def cmd_status():
    if not os.path.exists(DB_FILE):
        print("БД пуста — запусти --collect")
        return
    try:
        db_init()
        stats = status_counts()
        print(f"Всего файлов в безлимите: {sum(stats.values())}")
        for k, v in stats.items():
            print(f"  {k}: {v}")
    finally:
        close_db()


def cmd_retry_failed():
    """Возвращает failed-файлы и зависшие in_progress в очередь (сбрасывает счётчик попыток)."""
    if not os.path.exists(DB_FILE):
        print("БД пуста — запусти --collect")
        return
    try:
        db_init()
        n = reset_failed_files(DB_FILE, include_in_progress=True)
        print(f"Возвращено в очередь: {n}")
    finally:
        close_db()


def cmd_verify(full: bool = False) -> int:
    """Проверяет скачанное из безлимита: файлы на месте, размер и MD5 совпадают с Яндексом.

    Что не нашлось или испорчено, запоминается в unlim_state.db (unlim_verify_problems):
    в Web UI кнопки «Скачать недостающие» и «Заменить повреждённые» вернут эти файлы
    в очередь. Код 0 — всё в порядке.
    """
    items: list[VerifyItem] = []
    if os.path.exists(DB_FILE):
        c = connect_unlim_db(DB_FILE)
        try:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='unlim_files'").fetchone():
                # Размер 0 у безлимита — «Яндекс не сообщил», а не пустой файл
                items = [VerifyItem(r["file_id"], r["local_path"], r["size"] or None, r["md5"])
                         for r in c.execute("SELECT file_id, local_path, size, md5 FROM unlim_files "
                                            "WHERE status='downloaded' ORDER BY local_path")]
        finally:
            c.close()

    cache = None if full else get_unlim_verify_cache(DB_FILE)

    def save(problems: list[tuple[str, str]]) -> None:
        if os.path.exists(DB_FILE):
            save_verify_problems(problems, DB_FILE)

    def save_cache(entries: list[tuple[str, int, int, str]]) -> None:
        if os.path.exists(DB_FILE):
            save_unlim_verify_cache(entries, DB_FILE)

    return run_check(items, save, cache=cache, save_cache=save_cache)


def cmd_export(out_path: str | None = None, status: str = "not_downloaded", fmt: str = "csv") -> int:
    """Выгружает список скачанных / нескачанных файлов безлимита в CSV или TXT (без cookies)."""
    from pathlib import Path

    from webapp.file_list import VALID_STATUSES, export_to_file

    status = (status or "not_downloaded").replace("-", "_")
    if status not in VALID_STATUSES:
        print(f"Неизвестный статус: {status}. Доступны: {', '.join(VALID_STATUSES)}", file=sys.stderr)
        return 2
    if not os.path.exists(DB_FILE):
        print("БД пуста — запусти --collect")
        return 1
    fmt = "txt" if fmt == "txt" else "csv"
    target = out_path or f"yadisk-unlim-{status}.{fmt}"
    n = export_to_file("unlim", target, status=status, fmt=fmt, db_file=Path(DB_FILE))
    print(f"Список сохранён: {target} ({files_text(n)})")
    return 0


def main(argv: list[str] | None = None):
    ensure_utf8_stdio()

    ap = argparse.ArgumentParser()
    ap.add_argument("--collect", action="store_true",
                    help="Собрать список файлов безлимита")
    ap.add_argument("--status", action="store_true",
                    help="Показать статус БД")
    ap.add_argument("--retry-failed", action="store_true",
                    help="Вернуть упавшие и зависшие файлы в очередь")
    ap.add_argument("--verify", action="store_true",
                    help="Проверить, что скачанные файлы на месте: размер и MD5")
    ap.add_argument("--full", action="store_true",
                    help="С --verify: пересчитать MD5 всех файлов с диска, игнорируя кэш")
    ap.add_argument("--export", nargs="?", const="", default=None, metavar="PATH",
                    help="Выгрузить список файлов безлимита (CSV/TXT)")
    ap.add_argument("--export-status", default="not_downloaded",
                    help="Статус для --export: downloaded, not_downloaded, all, queued, deferred, failed, excluded")
    ap.add_argument("--export-format", choices=("csv", "txt"), default="csv",
                    help="Формат для --export: csv или txt")
    args = ap.parse_args(argv)
    _setup_logging()
    try:
        if args.collect:
            return cmd_collect()
        elif args.status:
            cmd_status()
        elif args.retry_failed:
            cmd_retry_failed()
        elif args.verify:
            return cmd_verify(full=args.full)
        elif args.export is not None:
            return cmd_export(args.export or None, status=args.export_status, fmt=args.export_format)
        else:
            ap.print_help()
    finally:
        close_db()


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        sys.exit(130)
