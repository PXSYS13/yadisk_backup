"""Чистка Безлимита: скачанные файлы — в Корзину Яндекса, чтобы освободить место.

  uv run core/unlim_clean.py --all            # всё, что уже скачано на компьютер
  uv run core/unlim_clean.py --ids FILE       # выбранные: JSON-список file_id из unlim_state.db

В Корзину уходит только файл, который программа скачала и который сейчас лежит на компьютере
с тем же размером, что у Яндекса (MD5 сверялся при скачивании), и у которого проверка
скачанного не нашла проблем. Нескачанное не трогается никогда. Удаляет так же, как кнопка
«Удалить» в веб-версии Диска (mpfs/bulk-async-delete, по 40 файлов): из Корзины файл можно
вернуть, пока Яндекс её не очистил.

В журнал: «clean_progress | {json}» по ходу и «clean_summary | {json}» в конце (их читает
Web UI). Коды: 0 — готово, 1 — часть файлов Яндекс не убрал, 2 — нужен новый вход,
3 — Яндекс не отвечает или отказывает, 130 — остановлено.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import stat
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import requests

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.append(_PROJECT_ROOT)

from unlim_common import (  # noqa: E402
    LOG_DIR,
    UNLIM_DB_FILE,
    AuthExpiredError,
    CookiesFormatError,
    UnlimError,
    api_call,
    connect_unlim_db,
    ensure_unlim_schema,
    get_sk_uid,
    load_cookies,
    make_session,
    unlim_tx,
)
from utils import (  # noqa: E402
    EXIT_AUTH,
    EXIT_DISK_FULL,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_OUTAGE,
    EXIT_PARTIAL,
    ensure_utf8_stdio,
    files_text,
    human_bytes,
    is_sqlite_disk_error,
    to_long_path,
)
from verify import (  # noqa: E402
    Item as VerifyItem,
    _not_owners,
)

DB_FILE = UNLIM_DB_FILE
log = logging.getLogger("unlim_clean")

UNLIM_ROOT = "/photounlim"
CHUNK = 40              # столько файлов веб-версия Диска удаляет одним запросом (CHUNK_SIZE_OPERATION)
CHUNK_PAUSE_SEC = 0.5   # пауза между пачками, чтобы не упереться в лимит запросов
POLL_SEC = 1.5
POLL_TIMEOUT_SEC = 300  # дольше операция над пачкой не идёт; не дождались — файл не отмечаем
DONE_STATES = ("DONE", "COMPLETED")
FAILED_STATES = ("FAILED", "ERROR", "CONFLICT", "ABORTED", "CANCELLED")
EXAMPLES = 20


class CleanError(UnlimError):
    """Яндекс ответил не так, как веб-версии Диска: дальше удалять вслепую нельзя."""


@dataclass(frozen=True)
class Target:
    file_id: str   # ключ строки в unlim_files
    remote: str    # путь для Яндекса: /photounlim/имя
    name: str
    size: int
    local: str     # копия на компьютере; перед отправкой пачки её проверяют ещё раз


@dataclass
class Result:
    trashed: int = 0
    trashed_bytes: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)   # (имя, причина)
    unknown: list[str] = field(default_factory=list)              # Яндекс не сказал, чем кончилось
    vanished: int = 0   # копия пропала с компьютера, пока шла чистка (диск отключили, файлы перенесли)
    gone: int = 0       # оригинала на Безлимите уже нет (убран прошлой чисткой или вручную)


def remote_path(file_id: str) -> str | None:
    """Путь файла в Безлимите для mpfs; фотосрез звал те же файлы «photounlim:/имя»."""
    if file_id.startswith(UNLIM_ROOT + "/"):
        return file_id
    if file_id.startswith("photounlim:/"):
        return UNLIM_ROOT + file_id[len("photounlim:"):]
    return None


def _local_size(path: str) -> int | None:
    """Размер обычного файла; папка, ссылка или отсутствие — None (как verify._not_owners)."""
    try:
        st = os.lstat(to_long_path(path))
    except OSError:
        return None
    return st.st_size if stat.S_ISREG(st.st_mode) else None


def _still_here(t: Target) -> bool:
    return _local_size(t.local) == t.size


def pick(db_path: str, ids: list[str] | None) -> tuple[list[Target], Counter]:
    """Что можно убрать в Корзину и сколько пропущено по каким причинам.

    ids=None — всё скачанное (уже убранное не считается пропущенным); иначе только эти file_id.
    Причины: not_downloaded, trashed, missing (нет на компьютере), size (размер не тот),
    problem (проверка скачанного нашла проблему), unknown (такого файла в списке нет).
    """
    ensure_unlim_schema(db_path)
    c = connect_unlim_db(db_path)
    try:
        problems = {r[0] for r in c.execute("SELECT file_id FROM unlim_verify_problems")}
        # Безлимит кладёт фото на первое свободное имя: удалили «IMG_1.JPG» — туда ляжет другое
        # фото с тем же именем. Чужой файл не делает строку «скачанной»: владельца решает verify
        shared = [VerifyItem(r["file_id"], r["local_path"], r["size"] or None, r["md5"]) for r in c.execute(
            "SELECT file_id, local_path, size, md5 FROM unlim_files WHERE status = 'downloaded' "
            "AND local_path IS NOT NULL AND local_path <> ''")]
        problems |= {shared[i].key for i in _not_owners(shared)}
        cols = "SELECT file_id, name, status, local_path, size, trashed_at FROM unlim_files"
        if ids is None:
            rows = c.execute(f"{cols} WHERE status = 'downloaded' AND trashed_at IS NULL ORDER BY rowid").fetchall()
        else:
            unique_ids = list(dict.fromkeys(ids))
            by_id: dict[str, sqlite3.Row] = {}
            for i in range(0, len(unique_ids), 500):
                chunk = unique_ids[i:i + 500]
                ph = ",".join("?" for _ in chunk)
                for r in c.execute(f"{cols} WHERE file_id IN ({ph})", chunk):
                    by_id[r["file_id"]] = r
            rows = [by_id.get(fid) for fid in unique_ids]
    finally:
        c.close()
    ready: list[Target] = []
    skipped: Counter = Counter()
    for r in rows:
        remote = remote_path(r["file_id"]) if r is not None else None
        if remote is None:
            skipped["unknown"] += 1
        elif r["status"] != "downloaded":
            skipped["not_downloaded"] += 1
        elif r["trashed_at"] is not None:
            skipped["trashed"] += 1
        elif r["file_id"] in problems:
            skipped["problem"] += 1
        elif not r["local_path"] or (have := _local_size(r["local_path"])) is None:
            skipped["missing"] += 1
        elif r["size"] is None or have != int(r["size"]):
            skipped["size"] += 1
        else:
            ready.append(Target(r["file_id"], remote, r["name"] or remote.rsplit("/", 1)[-1], int(r["size"]),
                                r["local_path"]))
    return ready, skipped


def _err_text(err) -> str:
    if isinstance(err, dict):
        text = err.get("title") or err.get("message") or err.get("description")
        return str(text)[:200] if text else json.dumps(err, ensure_ascii=False)[:200]
    return str(err)[:200] or "Яндекс не убрал файл"


def _state(op: dict) -> str:
    # Веб-версия читает «status»; загрузчик в /photounlim — «state»: принимаем оба
    return str(op.get("status") or op.get("state") or "").upper()


def _is_gone(err) -> bool:
    """Яндекс говорит «такого файла нет» (mpfs code 71 / 404): оригинала на Безлимите уже нет."""
    return isinstance(err, dict) and (err.get("code") == 71 or err.get("statusCode") == 404)


def _mark(db_path: str, targets: list[Target], res: Result) -> None:
    """Отмечает trashed_at сразу, как Яндекс подтвердил: остановка чистки не теряет отметок."""
    if not targets:
        return
    now = time.time()
    with unlim_tx(db_path) as c:
        c.executemany("UPDATE unlim_files SET trashed_at = ? WHERE file_id = ?", [(now, t.file_id) for t in targets])
    res.trashed += len(targets)
    res.trashed_bytes += sum(t.size for t in targets)


def _call_with_refresh(s, creds: list[str], method: str, params: dict):
    """Вызов models-v2 с однократным обновлением протухшего sk при AuthExpiredError."""
    sk, uid = creds
    try:
        return api_call(s, sk, uid, method, params)
    except AuthExpiredError:
        new_sk, new_uid = get_sk_uid(s)
        if not new_sk or new_sk == sk:
            raise
        creds[0], creds[1] = new_sk, new_uid
        log.info("%s: обновил sk, повторяю запрос", method)
        return api_call(s, new_sk, new_uid, method, params)


def _wait(s, creds: list[str], waiting: dict[str, Target], db_path: str, res: Result) -> None:
    """Ждёт операции пачки и отмечает готовые по мере ответа; оставшиеся в waiting — без ответа."""
    deadline = time.monotonic() + POLL_TIMEOUT_SEC
    while waiting and time.monotonic() < deadline:
        time.sleep(POLL_SEC)
        data = _call_with_refresh(s, creds, "mpfs/bulk-operation-status", {"oids": list(waiting)})
        if not isinstance(data, dict):
            continue
        if data.get("error") and not any(oid in waiting for oid in data):
            raise CleanError(f"Яндекс вернул ошибку при проверке статуса удаления: {_err_text(data['error'])}")
        done: list[Target] = []
        for oid, op in data.items():
            if oid not in waiting or not isinstance(op, dict):
                continue
            state = _state(op)
            if state in DONE_STATES:
                done.append(waiting.pop(oid))
            elif op.get("error") or state in FAILED_STATES:
                res.failed.append((waiting.pop(oid).name, _err_text(op.get("error") or state)))
        _mark(db_path, done, res)


def _trash_chunk(s, creds: list[str], chunk: list[Target], db_path: str, res: Result) -> None:
    answer = _call_with_refresh(
        s, creds, "mpfs/bulk-async-delete", {"operations": [{"src": t.remote} for t in chunk]}
    )
    if not isinstance(answer, list) or len(answer) != len(chunk):
        raise CleanError(f"Яндекс ответил на удаление непривычно: {str(answer)[:200]}")
    done: list[Target] = []
    gone: list[Target] = []
    waiting: dict[str, Target] = {}
    for t, item in zip(chunk, answer, strict=True):
        if not isinstance(item, dict):
            res.failed.append((t.name, f"непривычный ответ Яндекса: {str(item)[:100]}"))
        elif item.get("error"):
            if _is_gone(item["error"]):
                gone.append(t)
            else:
                res.failed.append((t.name, _err_text(item["error"])))
        elif item.get("oid"):
            waiting[str(item["oid"])] = t
        else:
            done.append(t)  # так веб-версия понимает ответ без операции: уже сделано
    _mark(db_path, done, res)
    # Оригинала уже нет — в базе отмечаем, чтобы не предлагать снова, но «убранным» не считаем
    _mark(db_path, gone, Result())
    res.gone += len(gone)
    _wait(s, creds, waiting, db_path, res)
    res.unknown += [t.name for t in waiting.values()]
    log.info("пачка из %d: в Корзине всего %d, уже не было %d, без ответа %d",
             len(chunk), res.trashed, len(gone), len(waiting))


def trash(s, sk: str, uid: str, targets: list[Target], db_path: str, *,
          say: Callable[[str], None] = print, res: Result | None = None) -> Result:
    """Убирает файлы в Корзину пачками по CHUNK и отмечает trashed_at у тех, что ушли.

    Каждую копию проверяет ещё раз прямо перед своей пачкой: чистка всего Безлимита идёт часами,
    а диск за это время могут отключить. Готовые отмечаются сразу по ответу Яндекса.
    AuthExpiredError, RuntimeError (Яндекс не отвечает) и CleanError прерывают чистку:
    подтверждённое к этому моменту отмечено в базе и посчитано в res.
    """
    res = res if res is not None else Result()
    creds = [sk, uid]
    total = len(targets)
    for at in range(0, total, CHUNK):
        if at:
            time.sleep(CHUNK_PAUSE_SEC)
        chunk = [t for t in targets[at:at + CHUNK] if _still_here(t)]
        res.vanished += min(CHUNK, total - at) - len(chunk)
        if chunk:
            _trash_chunk(s, creds, chunk, db_path, res)
        say(f"Убрано в Корзину: {res.trashed} из {total}")
        say("clean_progress | " + json.dumps({"done": min(at + CHUNK, total), "total": total, "trashed": res.trashed,
                                              "failed": len(res.failed) + len(res.unknown)}))
    return res


def _read_ids(path: str) -> list[str]:
    with open(path, encoding="utf-8") as f:
        ids = json.load(f)
    if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
        raise ValueError("ожидался список строк")
    return ids


def _summary(res: Result, skipped: Counter, started: float) -> str:
    return "clean_summary | " + json.dumps({
        "trashed": res.trashed,
        "trashed_bytes": res.trashed_bytes,
        "failed": len(res.failed) + len(res.unknown),
        "failed_examples": [{"name": n, "error": e} for n, e in res.failed[:EXAMPLES]] +
                           [{"name": n, "error": "Яндекс не сообщил, удалось ли"} for n in res.unknown[:EXAMPLES]],
        "skipped": {**skipped, **({"missing": skipped.get("missing", 0) + res.vanished} if res.vanished else {}),
                     **({"gone": res.gone} if res.gone else {})},
        "seconds": round(time.monotonic() - started),
    }, ensure_ascii=False)


def _setup_logging() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    logging.basicConfig(filename=os.path.join(LOG_DIR, "unlim_clean.log"), level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s | %(levelname)s | %(message)s")


def _run(ids: list[str] | None, res: Result, skipped: Counter) -> int:
    ready, found = pick(DB_FILE, ids)
    skipped.update(found)
    if skipped:
        print(f"Не трогаю {files_text(sum(skipped.values()))} — нет на компьютере, не скачаны, "
              f"не совпали с Яндексом или уже в Корзине.", flush=True)
    if not ready:
        print("Убирать в Корзину нечего.", flush=True)
        return EXIT_OK
    print(f"Убираю в Корзину Яндекса {files_text(len(ready))} ({human_bytes(sum(t.size for t in ready))}).",
          flush=True)
    with make_session(load_cookies()) as s:
        sk, uid = get_sk_uid(s)
        trash(s, sk, uid, ready, DB_FILE, say=lambda line: print(line, flush=True), res=res)
    print(f"✓ В Корзине: {files_text(res.trashed)} ({human_bytes(res.trashed_bytes)}).", flush=True)
    if res.failed or res.unknown:
        print(f"⚠️ Яндекс не убрал {files_text(len(res.failed) + len(res.unknown))} — они остались на Безлимите.",
              flush=True)
        return EXIT_PARTIAL
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="Убрать скачанные файлы Безлимита в Корзину Яндекса")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--all", action="store_true", help="всё, что уже скачано на компьютер")
    mode.add_argument("--ids", metavar="FILE", help="JSON-список file_id выбранных файлов")
    args = ap.parse_args(argv)
    _setup_logging()
    started = time.monotonic()
    res = Result()
    skipped: Counter = Counter()
    try:
        ids = None if args.all else _read_ids(args.ids)
    except (OSError, ValueError) as e:
        print(f"Не прочитал список выбранных файлов: {e}", flush=True)
        return EXIT_PARTIAL
    if not os.path.exists(DB_FILE):
        print("Список файлов Безлимита ещё не собран — убирать нечего.", flush=True)
        return EXIT_OK
    try:
        return _run(ids, res, skipped)
    except (AuthExpiredError, CookiesFormatError) as e:
        print(f"auth_expired | Нужен новый вход в Безлимит: {e}", flush=True)
        return EXIT_AUTH
    except CleanError as e:
        log.error("%s", e)
        print(f"refused | {e}. Остальное не трогаю.", flush=True)
        return EXIT_OUTAGE
    except (RuntimeError, UnlimError, requests.RequestException) as e:
        log.error("Яндекс не отвечает: %s", e)
        print(f"server_50x | Яндекс не отвечает: {e}. Уже убранное отмечено, остальное — в следующий раз.",
              flush=True)
        return EXIT_OUTAGE
    except sqlite3.Error as e:
        log.error("Ошибка базы unlim_state.db: %s", e)
        if is_sqlite_disk_error(e):
            print(f"local_disk | Не получается записать базу unlim_state.db: {e}. "
                  f"Освободите место или проверьте, что диск подключён.", flush=True)
            return EXIT_DISK_FULL
        print(f"local_disk | Ошибка базы данных unlim_state.db: {e}.", flush=True)
        return EXIT_PARTIAL
    except KeyboardInterrupt:
        print("Остановлено.", flush=True)
        return EXIT_INTERRUPTED
    finally:
        print(_summary(res, skipped, started), flush=True)


if __name__ == "__main__":
    sys.exit(main())
