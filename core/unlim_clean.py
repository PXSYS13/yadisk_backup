"""Чистка Безлимита: скачанные файлы — в Корзину Яндекса, чтобы освободить место.

  uv run core/unlim_clean.py --all            # всё, что уже скачано на компьютер
  uv run core/unlim_clean.py --ids FILE       # выбранные: JSON-список file_id из unlim_state.db

В Корзину уходит только файл, который программа скачала и чья копия на компьютере сейчас та же,
что на Яндексе: совпадают размер и MD5. Нескачанное не трогается никогда. Поэтому чистка
начинается со свежего списка Безлимита (фото там могли заменить, а куки — оказаться от другого
аккаунта), а каждую копию читает целиком прямо перед отправкой, если её ещё не сверила проверка
скачанного. Удаляет так же, как кнопка «Удалить» в веб-версии Диска (mpfs/bulk-async-delete, по
40 файлов): из Корзины файл можно вернуть, пока Яндекс её не очистил.

В журнал: «clean_progress | {json}» по ходу и «clean_summary | {json}» в конце (их читает
Web UI). Пока читается список, в clean_progress есть stage="list" и found — сколько файлов уже
в списке. Коды: 0 — готово, 1 — часть файлов Яндекс не убрал, 2 — нужен новый вход,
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

import unlim_download  # noqa: E402
from storage_fetch import is_md5  # noqa: E402
from unlim_common import (  # noqa: E402
    LOG_DIR,
    UNLIM_DB_FILE,
    AuthExpiredError,
    CookiesFormatError,
    UnlimError,
    add_verify_problems,
    api_call,
    connect_unlim_db,
    ensure_unlim_schema,
    get_sk_uid,
    get_unlim_verify_cache,
    load_cookies,
    make_session,
    save_unlim_verify_cache,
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
    keep_awake,
    path_key,
    to_long_path,
)
from verify import (  # noqa: E402
    PROGRESS_EVERY_SEC,
    Item as VerifyItem,
    _md5,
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
# Почему файл не тронут: ключ в clean_summary.skipped → слова для журнала
SKIP_TEXT = {
    "missing": "нет на компьютере",
    "size": "на компьютере другой размер",
    "problem": "проверка нашла проблему, или на их месте другой файл",
    "not_downloaded": "ещё не скачаны",
    "changed": "на Яндексе лежит уже другая версия, она скачается заново",
    "not_listed": "нет в списке Безлимита (вход в другой аккаунт или файлы там удалены)",
    "trashed": "уже в Корзине",
    "unknown": "программа о них не знает",
}


class CleanError(UnlimError):
    """Яндекс ответил не так, как веб-версии Диска: дальше удалять вслепую нельзя."""


@dataclass(frozen=True)
class Target:
    file_id: str   # ключ строки в unlim_files
    remote: str    # путь для Яндекса: /photounlim/имя
    name: str
    size: int
    local: str     # копия на компьютере; перед отправкой пачки её сверяют ещё раз
    md5: str = ""  # MD5 оригинала; Яндекс его не сообщил — сверяется только размер


@dataclass
class Result:
    trashed: int = 0
    trashed_bytes: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)   # (имя, причина)
    unknown: list[str] = field(default_factory=list)              # Яндекс не сказал, чем кончилось
    vanished: int = 0   # копия пропала с компьютера, пока шла чистка (диск отключили, файлы перенесли)
    gone: int = 0       # оригинала на Безлимите уже нет (убран прошлой чисткой или вручную)
    differs: Counter = field(default_factory=Counter)  # копия не та, что на Яндексе: size, md5, unreadable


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


def _copy_problem(t: Target, cache: dict[str, tuple[int, int, str]], confirmed: list[tuple[str, int, int, str]],
                  tick: Callable[[int], None]) -> str:
    """Чем копия на компьютере отличается от оригинала: missing, size, md5, unreadable или "" — ничем.

    Одного размера мало: после сбоя питания на месте фото бывает файл той же длины из одних нулей.
    cache — что уже сверила проверка скачанного: не изменившийся с тех пор файл второй раз не
    читаем. Сверенное сейчас дописывается в confirmed: следующей проверке читать это не придётся.
    """
    try:
        st = os.lstat(to_long_path(t.local))
        if not stat.S_ISREG(st.st_mode):
            return "missing"
        if st.st_size != t.size:
            return "size"
        want = t.md5.lower()
        if not is_md5(want) or cache.get(path_key(t.local)) == (st.st_size, st.st_mtime_ns, want):
            return ""
        if _md5(t.local, tick) != want:
            return "md5"
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError as e:  # файл занят другой программой, нет прав — сверить не вышло
        log.warning("не прочитать копию: %s", e)
        return "unreadable"
    confirmed.append((t.local, st.st_size, st.st_mtime_ns, want))
    return ""


def pick(db_path: str, ids: list[str] | None, listed: set[str] | None = None) -> tuple[list[Target], Counter]:
    """Что можно убрать в Корзину и сколько пропущено по каким причинам.

    ids=None — всё скачанное (уже убранное не считается пропущенным); иначе только эти file_id.
    listed — пути из свежего списка Яндекса: чего в нём нет, того не трогаем и убранным не считаем.
    Причины: not_downloaded, trashed, missing (нет на компьютере), size (размер не тот),
    problem (проверка скачанного нашла проблему), not_listed (нет в свежем списке),
    unknown (такого файла в базе нет).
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
        losers = _not_owners(shared)
        problems |= {shared[i].key for i in losers}
        # На один файл указывает несколько записей, а чей он, решить нечем: он занят другой программой
        # или MD5 неизвестен, и владелец назван наугад. Такие не трогаем все
        keys = [path_key(it.local_path) for it in shared]
        claims = Counter(keys)
        left = Counter(k for i, k in enumerate(keys) if i not in losers)
        unclear = {it.key for it, k in zip(shared, keys, strict=True)
                   if claims[k] > 1 and (left[k] > 1 or not is_md5(it.md5))}
        cols = "SELECT file_id, name, status, local_path, size, md5, trashed_at FROM unlim_files"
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
        elif listed is not None and remote not in listed:
            skipped["not_listed"] += 1
        elif r["file_id"] in problems:
            skipped["problem"] += 1
        elif not r["local_path"] or (have := _local_size(r["local_path"])) is None:
            skipped["missing"] += 1
        elif r["size"] is None or have != int(r["size"]):
            skipped["size"] += 1
        elif r["file_id"] in unclear:
            skipped["problem"] += 1
        else:
            ready.append(Target(r["file_id"], remote, r["name"] or remote.rsplit("/", 1)[-1], int(r["size"]),
                                r["local_path"], r["md5"] or ""))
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

    Каждую копию сверяет с оригиналом прямо перед своей пачкой: чистка всего Безлимита идёт часами,
    а диск за это время могут отключить. Чья копия не совпала, тот остаётся на Безлимите и попадает
    в итог проверки скачанного: «Заменить повреждённые» скачает его заново. Готовые отмечаются сразу
    по ответу Яндекса. AuthExpiredError, RuntimeError (Яндекс не отвечает) и CleanError прерывают
    чистку: подтверждённое к этому моменту отмечено в базе и посчитано в res.
    """
    res = res if res is not None else Result()
    creds = [sk, uid]
    total = len(targets)
    cache = get_unlim_verify_cache(db_path)
    done = 0  # сколько файлов уже разобрано
    said_at = time.monotonic()

    def progress() -> None:
        nonlocal said_at
        said_at = time.monotonic()
        say("clean_progress | " + json.dumps({"done": done, "total": total, "trashed": res.trashed,
                                              "failed": len(res.failed) + len(res.unknown)}))

    def tick(_read: int = 0) -> None:
        # Сверка пачки больших видео идёт минутами: без этих строк чистка выглядела бы зависшей
        if time.monotonic() - said_at >= PROGRESS_EVERY_SEC:
            progress()

    for at in range(0, total, CHUNK):
        if at:
            time.sleep(CHUNK_PAUSE_SEC)
        chunk: list[Target] = []
        confirmed: list[tuple[str, int, int, str]] = []
        damaged: list[tuple[str, str]] = []
        for t in targets[at:at + CHUNK]:
            tick()
            problem = _copy_problem(t, cache, confirmed, tick)
            if not problem:
                chunk.append(t)
            elif problem == "missing":
                res.vanished += 1
            else:
                res.differs[problem] += 1
                if problem != "unreadable":
                    damaged.append((t.file_id, problem))
            done += 1
        add_verify_problems(damaged, db_path)
        if chunk:
            _trash_chunk(s, creds, chunk, db_path, res)
        try:
            save_unlim_verify_cache(confirmed, db_path)
        except sqlite3.Error as e:  # кэш лишь экономит время следующей проверки
            log.warning("не сохранил сверенные MD5: %s", e)
        say(f"Убрано в Корзину: {res.trashed} из {total}")
        progress()
    return res


def _fresh_list(s, sk: str, uid: str, total: int) -> set[str]:
    """Читает список Безлимита заново и возвращает пути всех файлов, которые там сейчас.

    Удаление идёт по одному пути, а под ним уже может лежать другое фото: его заменили на Яндексе
    или куки теперь от другого аккаунта. Сбор возвращает заменённые в очередь, об остальных скажет
    сам список. Он оборвался — ошибка наружу: по неполному списку не убираем ничего.
    """
    listed: set[str] = set()

    def on_page(files: list[dict]) -> None:
        listed.update(f.get("path") for f in files)
        print("clean_progress | " + json.dumps({"done": 0, "total": total, "trashed": 0, "failed": 0,
                                                "stage": "list", "found": len(listed)}), flush=True)

    try:
        unlim_download.collect_via_list(s, sk, uid, on_page)
    except unlim_download.ListBroken as e:
        if isinstance(e.cause, (AuthExpiredError, sqlite3.Error)):
            raise e.cause from e  # у этих причин свои слова и коды выхода
        raise
    finally:
        unlim_download.close_db()
    return listed


def _read_ids(path: str) -> list[str]:
    with open(path, encoding="utf-8") as f:
        ids = json.load(f)
    if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
        raise ValueError("ожидался список строк")
    return ids


def _summary(res: Result, skipped: Counter, started: float) -> str:
    why = skipped + res.differs + Counter(missing=res.vanished, gone=res.gone)
    return "clean_summary | " + json.dumps({
        "trashed": res.trashed,
        "trashed_bytes": res.trashed_bytes,
        "failed": len(res.failed) + len(res.unknown),
        "failed_examples": [{"name": n, "error": e} for n, e in res.failed[:EXAMPLES]] +
                           [{"name": n, "error": "Яндекс не сообщил, удалось ли"} for n in res.unknown[:EXAMPLES]],
        "skipped": dict(why),
        "seconds": round(time.monotonic() - started),
    }, ensure_ascii=False)


def _setup_logging() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    logging.basicConfig(filename=os.path.join(LOG_DIR, "unlim_clean.log"), level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s | %(levelname)s | %(message)s")


def _say_plan(ready: list[Target], skipped: Counter) -> None:
    if skipped:
        print(f"Не трогаю {files_text(sum(skipped.values()))}: "
              + "; ".join(f"{SKIP_TEXT.get(k, k)} — {n}" for k, n in skipped.items()) + ".", flush=True)
    if ready:
        print(f"Убираю в Корзину Яндекса {files_text(len(ready))} ({human_bytes(sum(t.size for t in ready))}). "
              f"Перед этим сверяю каждую копию с оригиналом (MD5), поэтому большие видео — не сразу.", flush=True)
    else:
        print("Убирать в Корзину нечего.", flush=True)


def _run(ids: list[str] | None, res: Result, skipped: Counter) -> int:
    ready, found = pick(DB_FILE, ids)
    skipped.update(found)
    if not ready:
        _say_plan(ready, skipped)
        return EXIT_OK
    print("Сначала читаю свежий список Безлимита: фото, которые на Яндексе заменили, вернутся в очередь, "
          "а не уйдут в Корзину. На большом Безлимите это несколько минут.", flush=True)
    # Сверка копий большого Безлимита идёт часами: компьютер не должен уснуть посреди неё
    with make_session(load_cookies()) as s, keep_awake():
        sk, uid = get_sk_uid(s)
        listed = _fresh_list(s, sk, uid, len(ready))
        ready, found = pick(DB_FILE, [t.file_id for t in ready], listed)
        # Минуту назад файл был скачанным, а теперь снова в очереди: на Яндексе лежит другая версия
        found["changed"] = found.pop("not_downloaded", 0)
        skipped.update(+found)
        _say_plan(ready, skipped)
        if not ready:
            return EXIT_OK
        trash(s, sk, uid, ready, DB_FILE, say=lambda line: print(line, flush=True), res=res)
    print(f"✓ В Корзине: {files_text(res.trashed)} ({human_bytes(res.trashed_bytes)}).", flush=True)
    if n := res.differs["md5"] + res.differs["size"]:
        print(f"⚠️ Не совпали с оригиналами: {files_text(n)}. Оригиналы остались на Безлимите. Чтобы скачать их "
              f"заново, запустите «Проверку скачанных файлов» и нажмите «Заменить повреждённые».", flush=True)
    if n := res.differs["unreadable"]:
        print(f"⚠️ Не удалось прочитать {files_text(n)} на компьютере (открыты в другой программе?) — "
              f"их оригиналы остались на Безлимите.", flush=True)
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
