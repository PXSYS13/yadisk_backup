"""Плюмбинг Web UI для «Режима спасения»: отложенные файлы, честная диагностика, быстрый стоп."""

import errno
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import state
import unlim_common
import webapp.access
import webapp.diagnostics
import webapp.queue_db
import webapp.tasks
import webui


@pytest.mark.parametrize(
    "cmd,kind",
    [
        (["main.py", "scan"], "disk_scan"),
        (["main.py", "download", "--workers", "4"], "disk_download"),
        (["main.py", "retry-failed"], "disk_download"),
        (["unlim_download.py", "--collect"], "unlim_collect"),
        (["unlim_worker.py", "--id", "1"], "unlim_worker"),
        (["organize.py", "--input", "x"], "organize"),
    ],
)
def test_task_kind(cmd, kind):
    assert webapp.tasks.task_kind(cmd) == kind


def test_db_stats_counts_deferred_files_and_hosts(tmp_path):
    db = tmp_path / "unlim_state.db"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE unlim_files (file_id TEXT PRIMARY KEY, name TEXT, size INTEGER,"
        " status TEXT, error TEXT, storage_host TEXT, downloaded_at TIMESTAMP);"
    )
    con.executemany(
        "INSERT INTO unlim_files (file_id, size, status, error, storage_host) VALUES (?, ?, ?, ?, ?)",
        [
            ("a", 10, "pending", "storage_down | молчит", "s1klg"),
            ("b", 20, "pending", "storage_down | молчит", "s1klg"),
            ("c", 30, "pending", "storage_down | молчит", "s2klg"),
            ("d", 40, "pending", None, None),
            ("e", 50, "downloaded", None, None),
        ],
    )
    con.commit()
    con.close()
    st = webapp.queue_db.db_stats(db, "unlim_files", "file_id")
    assert st["pending"] == 4  # отложенные — часть очереди
    assert st["deferred"] == 3 and st["bytes_deferred"] == 60
    assert st["deferred_hosts"] == 2


# (статус, ошибка, сервер, превью): всё, что бывает в базе, и статус, которого программа не знает
MARKS = (state.CATEGORY_SKIP_MARKER, state.FOLDER_SKIP_MARKER, state.USER_SKIP_MARKER)
KINDS = [("pending", None, None, None), ("pending", None, "s9klg", "_превью/a.jpg"),
         ("pending", "storage_down | молчит", "s1klg", None), ("pending", "storage_down | молчит", "s1klg", "b.jpg"),
         ("pending", "storage_down | молчит", "s2klg", None), ("pending", "storage_downX", "s3klg", None),
         ("in_progress", None, "s4klg", None), ("failed", "gone | нет", "s5klg", "c.jpg"),
         ("downloaded", None, "s6klg", "d.jpg"), ("downloaded", None, None, None),
         ("skipped", "found on disk", None, "e.jpg"), *(("skipped", m, "s7klg", "f.jpg") for m in MARKS),
         ("новый_статус", None, None, "g.jpg")]


@pytest.mark.parametrize("table,id_col", [("files", "remote_path"), ("unlim_files", "file_id")])
def test_db_stats_counts_every_kind_of_file(tmp_path, table, id_col):
    """Все счётчики берутся одним проходом по базе — каждый сверяем с отдельным простым запросом."""
    db = tmp_path / "база.db"
    con = sqlite3.connect(db)
    con.executescript(state.SCHEMA if table == "files" else unlim_common.UNLIM_SCHEMA)
    cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    for col in {"storage_host", "preview_path"} - cols:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
    con.executemany(f"INSERT INTO {table} ({id_col}, size, status, error, storage_host, preview_path) "
                    "VALUES (?, ?, ?, ?, ?, ?)", [(f"f{i}", 2**i, *k) for i, k in enumerate(KINDS)])
    con.commit()

    def one(what, where, *args):
        return con.execute(f"SELECT {what} FROM {table} WHERE {where}", args).fetchone()[0] or 0

    chosen_off = f"status='skipped' AND error IN {MARKS}" if table == "files" else "status='skipped'"
    here = f"status='downloaded' OR (status='skipped' AND NOT ({chosen_off}))"
    deferred = "status='pending' AND substr(error, 1, 14) = 'storage_down |'"
    out = webapp.queue_db.db_stats(db, table, id_col)
    for status in ("pending", "downloaded", "skipped", "failed", "in_progress", "новый_статус"):
        assert out[status] == one("COUNT(*)", "status = ?", status), status
    for key, where in (("bytes_total", "1"), ("bytes_pending", "status='pending'"), ("bytes_deferred", deferred),
                       ("bytes_in_progress", "status='in_progress'"), ("bytes_failed", "status='failed'"),
                       ("bytes_done_real", "status='downloaded'"), ("bytes_done", here),
                       ("category_skipped_bytes", chosen_off), ("bytes_selected_total", f"NOT ({chosen_off})")):
        assert out[key] == one("SUM(size)", where), key
    for key, where in (("total", "1"), ("deferred", deferred), ("category_skipped", chosen_off),
                       ("folder_skipped", f"error = '{state.FOLDER_SKIP_MARKER}'"),
                       ("user_skipped", f"error = '{state.USER_SKIP_MARKER}'"),
                       ("previews", f"preview_path IS NOT NULL AND NOT ({here})")):
        assert out[key] == one("COUNT(*)", where), key
    assert out["deferred_hosts"] == one("COUNT(DISTINCT storage_host)", deferred) == 2
    con.close()


def test_big_database_is_recounted_less_often_while_downloading(tmp_path, monkeypatch):
    """Подсчёт по сотням тысяч строк на каждый опрос грузил процессор всё время скачивания."""
    db = tmp_path / "state.db"
    monkeypatch.setattr(webapp.queue_db, "SLOW_COUNT_SEC", -1.0)  # любая база считается большой
    counted, count_all = [], webapp.queue_db._count_all
    monkeypatch.setattr(webapp.queue_db, "_count_all", lambda c, table: counted.append(table) or count_all(c, table))

    def stats(working):
        return webapp.queue_db.db_stats(db, "files", "remote_path", working=working)

    with state.State(str(db)) as st:
        st.mark_pending_batch([("disk:/a.jpg", 5, None), ("disk:/b.jpg", 7, None)])
        assert stats(True)["pending"] == 2
        st.mark_downloaded("disk:/a.jpg", "a.jpg", "")
        shown = stats(True)
        assert shown["pending"] == 2 and len(counted) == 1  # подсчёт по всей базе — прежний
        assert shown["bytes_10m"] == 5 and shown["recent"][0]["path"] == "disk:/a.jpg"  # остальное свежее
        assert shown["first_10m_at"] == shown["recent"][0]["at"]
        assert stats(False)["pending"] == 1 and len(counted) == 2  # спасение решает по точным цифрам
        st.mark_downloaded("disk:/b.jpg", "b.jpg", "")
        monkeypatch.setattr(webapp.queue_db, "FULL_COUNT_SEC", 0.0)  # прошло несколько секунд
        assert stats(True)["pending"] == 0


def test_damaged_database_is_not_left_open(tmp_path, monkeypatch):
    """Windows не удаляет открытый файл: «Забыть список файлов» не могло убрать повреждённую базу."""
    db = tmp_path / "state.db"
    db.write_bytes(b"not a sqlite database")
    opened, connect = [], sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: opened.append(connect(*a, **kw)) or opened[-1])
    assert webapp.queue_db.db_stats(db)["damaged"] is True
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")
    db.unlink()


class _Task:
    def __init__(self, lines, finished_ago=0.0, alive=False):
        import time
        self.log = list(lines)
        self.finished_at = None if alive else time.time() - finished_ago
        self._alive = alive

    def alive(self):
        return self._alive


def _diag(monkeypatch, tasks):
    monkeypatch.setattr(webapp.tasks.tm, "_tasks", tasks)
    return webapp.diagnostics.diagnose_tasks()


def test_single_refusal_does_not_claim_yandex_refuses(monkeypatch):
    diag = _diag(monkeypatch, {"unlim_w1": _Task(["[w1] ⏳ Файл a.jpg отложен", "refused | HTTP 403 на один файл"])})
    assert diag["kind"] != "bulk_disabled"
    three = ["refused | HTTP 403"] * 3
    assert _diag(monkeypatch, {"unlim_w1": _Task(three)})["kind"] == "bulk_disabled"
    strong = ["bulk_unavailable | Яндекс 5 раз подряд не отдал файл"]
    assert _diag(monkeypatch, {"unlim_w1": _Task(strong)})["kind"] == "bulk_disabled"


def test_sorting_file_names_do_not_become_yandex_banners(monkeypatch):
    """Сортировка печатает имена файлов: «timeout_2024.docx» — не таймаут Яндекса."""
    summary = ('organize_summary | {"folders": 2, "examples": [{"from": "Отчёты/timeout_2024.docx", '
               '"to": "Документы/timeout_2024.docx"}]}')
    sorting = _Task([summary, "  err: D:/YAD-bak/local_disk.txt: [Errno 13] Permission denied"], alive=True)
    assert _diag(monkeypatch, {webapp.tasks.SLOT_ORGANIZE: sorting})["kind"] is None


def test_file_names_in_failures_do_not_become_yandex_banners(monkeypatch):
    """«FAIL | http_error … | disk:/Видео/Timeout.mkv» — отказ на один файл, а не «Яндекс отвечает медленно»."""
    lines = ["FAIL | http_error | HTTP 404 при скачивании файла | 120 | disk:/Видео/Timeout.mkv",
             "FAIL | local_disk | OSError: [Errno 13] Permission denied: 'D:/Видео/Timeout 403 Forbidden.mkv'"]
    diag = _diag(monkeypatch, {"disk": _Task(lines, alive=True)})
    assert diag["kind"] == "local_disk" and diag["counts"]["timeout"] == 0 and diag["counts"]["auth_expired"] == 0
    real = _Task(["FAIL | download_timeout | ReadTimeout: read timed out | 30000 | disk:/a.jpg"], alive=True)
    assert _diag(monkeypatch, {"disk": real})["kind"] == "timeout"


def test_old_finished_tasks_do_not_keep_banners(monkeypatch):
    old = _Task(["auth_expired | КРИТИЧЕСКАЯ ОШИБКА"], finished_ago=webapp.tasks.DIAG_RECENT_SEC + 60)
    assert _diag(monkeypatch, {"unlim_w1": old})["kind"] is None
    live = _Task(["auth_expired | КРИТИЧЕСКАЯ ОШИБКА"], alive=True)
    assert _diag(monkeypatch, {"unlim_w1": live})["kind"] == "auth_expired"


def test_stop_matching_terminates_everyone_before_waiting(monkeypatch):
    events = []

    class T:
        def __init__(self, name):
            self.name = name
            self.running = True

        def alive(self):
            return self.running

        def terminate(self):
            events.append(f"terminate {self.name}")
            self.running = False

        def wait_or_kill(self, timeout=5.0):
            events.append(f"wait {self.name}")

    monkeypatch.setattr(webapp.tasks.tm, "_tasks", {"unlim_w1": T("w1"), "unlim_w2": T("w2"), "disk": T("disk")})
    stopped = webapp.tasks.tm.stop_matching("unlim_w")
    assert len(stopped) == 2
    assert events == ["terminate w1", "terminate w2", "wait w1", "wait w2"]


def test_status_exposes_exit_code_texts(monkeypatch):
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    codes = client.get("/api/status").json()["exit_codes"]
    assert set(codes) >= {"1", "2", "3", "4", "5"}
    assert "Яндекс" in codes["5"]


def test_disk_lines_never_claim_that_yandex_refuses_unlim(monkeypatch):
    """Отчёт пользователя: Безлимит не запускался, а баннер писал «Яндекс отказывает в
    скачивании безлимита» — из-за 29 строк Диска «превью …: refused | HTTP 434»."""
    preview = "10:39:55  2026-10-15 10:39:55 | WARNING | превью disk:/Photos/a.JPG: refused | HTTP 434"
    diag = _diag(monkeypatch, {"disk": _Task([preview] * 29 + ["refused | HTTP 403"] * 5, alive=True)})
    assert diag["kind"] != "bulk_disabled"
    assert diag["counts"]["bulk_disabled"] == 0
    # Превью не объясняет и сбои Яндекса: таймаут превью — не «Яндекс отвечает медленно»
    slow = "WARNING | превью disk:/a.JPG: не скачалось — Read timed out. (read timeout=15.0) server_50x"
    diag = _diag(monkeypatch, {"disk": _Task([slow] * 10, alive=True)})
    assert diag["kind"] is None
    # А у воркера безлимита те же отказы — по-прежнему повод для объяснения
    diag = _diag(monkeypatch, {"unlim_w1": _Task(["[w1] refused | HTTP 403"] * 3, alive=True)})
    assert diag["kind"] == "bulk_disabled"


def test_task_read_closes_stdout_wait_or_kill_reaps_and_redact_hides_input():
    """Task._read закрывает stdout в finally, wait_or_kill ждёт после kill, _redact_cmd маскирует --input."""
    import io
    import subprocess

    from fastapi import HTTPException

    class ClosedTrackingStream(io.StringIO):
        def __init__(self):
            super().__init__("hello\n")
            self.was_closed = False

        def close(self):
            self.was_closed = True
            super().close()

    class FakeProc:
        def __init__(self):
            self.stdout = ClosedTrackingStream()
            self.waits: list[float | None] = []
            self.killed = False

        def poll(self):
            return 0

        def wait(self, timeout=None):
            self.waits.append(timeout)
            if len(self.waits) == 1 and timeout == 0.01:
                raise subprocess.TimeoutExpired("cmd", timeout)
            return 0

        def kill(self):
            self.killed = True

    proc = FakeProc()
    task = webapp.tasks.Task("disk", proc, cmd=["organize.py", "--input", "/secret/dir", "--root=/secret/root"])
    task.thread.join(2)
    assert proc.stdout.was_closed is True

    proc2 = FakeProc()
    task2 = webapp.tasks.Task("disk", proc2)
    task2.thread.join(2)
    proc2.waits.clear()
    task2.wait_or_kill(timeout=0.01)
    assert proc2.killed is True and proc2.waits == [0.01, 2.0]

    redacted = webapp.tasks._redact_cmd(["organize.py", "--input", "C:/Users/me/photos", "--input=/secret/b", "--root", "D:/x"])
    assert "Users" not in redacted and "/secret/b" not in redacted and "D:/x" not in redacted
    assert redacted.count("<folder>") == 3

    tm = webapp.tasks.tm
    tm.freeze("идёт обновление")
    try:
        with pytest.raises(HTTPException) as exc:
            webapp.tasks.check_not_frozen()
        assert exc.value.status_code == 409
    finally:
        tm.unfreeze()


def test_task_manager_stop_and_start_join_outside_lock(monkeypatch):
    """TaskManager.stop() и start() вызывают join() вне self._lock, чтобы /api/status не висел."""
    tm = webapp.tasks.TaskManager()
    lock_free_on_join: list[bool] = []

    class FakeTask:
        def __init__(self, alive_val: bool):
            self._alive = alive_val

        def alive(self):
            return self._alive

        def terminate(self):
            self._alive = False

        def wait_or_kill(self, timeout=5.0):
            pass

        def join(self, timeout=2.0):
            acquired = tm._lock.acquire(blocking=False)
            if acquired:
                tm._lock.release()
            lock_free_on_join.append(acquired)

        def close(self):
            pass

    tm._tasks["disk"] = FakeTask(True)
    ok, _ = tm.stop("disk")
    assert ok is True and lock_free_on_join == [True]

    # Перезапуск слота после мёртвой задачи также делает join() вне self._lock
    lock_free_on_join.clear()
    tm._tasks["disk"] = FakeTask(False)
    monkeypatch.setattr(tm, "_spawn_locked", lambda slot, script, args: (True, "ok"))
    ok2, _ = tm.start("disk", "main.py", ["scan"])
    assert ok2 is True and lock_free_on_join == [True]


def test_env_set_many_verified_rolls_back_on_verify_failure(tmp_path, monkeypatch):
    """env_set_many_verified при провале проверки откатывает .env до прежних байт."""
    import webapp.config
    import webapp.paths

    env_file = tmp_path / ".env"
    env_file.write_text("GENTLE_MODE=0\n", encoding="utf-8")
    monkeypatch.setattr(webapp.paths, "ENV_FILE", env_file)
    monkeypatch.setenv("GENTLE_MODE", "0")

    # Вторая переменная содержит ${UNDEF} -> python-dotenv раскроет её в пустую строку и проверка упадёт
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        webapp.config.env_set_many_verified({"GENTLE_MODE": "1", "BAD_KEY": "${NONEXISTENT_VAR}"})
    assert exc.value.status_code == 500

    assert env_file.read_text(encoding="utf-8") == "GENTLE_MODE=0\n"
    assert webapp.config.get_settings()["gentle"] is False


@pytest.mark.parametrize("saved_before", [0, 1])
def test_full_disk_never_empties_the_env_file(tmp_path, monkeypatch, saved_before):
    """Место на диске кончилось посреди сохранения настроек. Возврат прежнего .env сначала обрезал
    его до нуля, а записать обратно было уже некуда: пропадали ключ и все настройки."""
    import webapp.config
    import webapp.paths

    env_file = tmp_path / ".env"
    before = "YA_DISK_TOKEN='y0_secret'\nGENTLE_MODE='0'\n"
    env_file.write_text(before, encoding="utf-8")
    monkeypatch.setattr(webapp.paths, "ENV_FILE", env_file)
    real_set_key, calls = webapp.config.set_key, []

    def set_key(*args, **kwargs):
        calls.append(args)
        if len(calls) > saved_before:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_set_key(*args, **kwargs)

    def write_bytes(self, data):  # как настоящая запись без места: файл уже обрезан, а дописать некуда
        open(self, "wb").close()
        raise OSError(errno.ENOSPC, "No space left on device")

    def atomic_write_bytes(path, data, *, mode=None):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(webapp.config, "set_key", set_key)
    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    monkeypatch.setattr(webapp.config, "atomic_write_bytes", atomic_write_bytes, raising=False)
    with pytest.raises(OSError):
        webapp.config.env_set_many_verified({"GENTLE_MODE": "1", "DOWNLOAD_DIR": "D:/photos"})
    after = env_file.read_text(encoding="utf-8")
    assert "YA_DISK_TOKEN='y0_secret'" in after
    if not saved_before:
        assert after == before


def test_queue_db_exact_prefix_corrupt_stats_and_pending_only_filter(tmp_path, monkeypatch):
    """Точный префикс без LIKE-подстановки '_', полный формат db_stats при ошибке, filter_to_categories только pending."""
    import webapp.paths

    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE files (remote_path TEXT PRIMARY KEY, size INTEGER, md5 TEXT,"
        " status TEXT NOT NULL DEFAULT 'pending', local_path TEXT, error TEXT, downloaded_at TIMESTAMP);"
        "INSERT INTO files (remote_path, size, status, error) VALUES "
        " ('disk:/real.jpg', 1, 'failed', 'local_disk | full'),"
        " ('disk:/fake.jpg', 1, 'failed', 'localXdisk | not a match'),"
        " ('disk:/done.pdf', 1, 'downloaded', NULL),"
        " ('disk:/pend.pdf', 1, 'pending', NULL);"
    )
    con.close()
    monkeypatch.setattr(webapp.paths, "DB_FILE", db)

    assert webapp.queue_db.reset_transient_disk_failures() == 1
    assert webapp.queue_db.filter_to_categories(db, "files", "remote_path", ["photos"]) == (1, 1)

    con = sqlite3.connect(db)
    rows = dict(con.execute("SELECT remote_path, status FROM files").fetchall())
    con.close()
    assert rows["disk:/real.jpg"] == "pending"
    assert rows["disk:/fake.jpg"] == "failed"  # '_' не сработал как wildcard!
    assert rows["disk:/done.pdf"] == "downloaded"  # downloaded не тронут
    assert rows["disk:/pend.pdf"] == "skipped"  # pending перешёл в skipped

    bad_db = tmp_path / "corrupt.db"
    bad_db.write_bytes(b"not a sqlite database")
    stats = webapp.queue_db.db_stats(bad_db)
    assert set(webapp.queue_db.empty_db_stats()) <= set(stats)
    assert stats["recent"] == [] and "error" in stats


def test_control_relist_and_retry_block_before_db_mutation_when_organizing(tmp_path, monkeypatch):
    """api_rescue_relist и api_rescue_retry_failed при активном переносе сортировки не трогают БД."""
    import webapp.control
    import webapp.paths

    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE files (remote_path TEXT PRIMARY KEY, status TEXT, error TEXT);"
        "INSERT INTO files VALUES ('disk:/a.jpg', 'failed', 'bad');"
    )
    con.close()
    monkeypatch.setattr(webapp.paths, "DB_FILE", db)
    monkeypatch.setattr(webapp.control, "organize_moving", lambda: True)
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})

    r1 = client.post("/api/rescue/relist", json={"source": "disk"}).json()
    r2 = client.post("/api/rescue/retry_failed", json={"source": "disk"}).json()
    assert r1["ok"] is False and "сортировк" in r1["msg"]
    assert r2["ok"] is False and "сортировк" in r2["msg"]
    con = sqlite3.connect(db)
    assert con.execute("SELECT status FROM files").fetchone()[0] == "failed"
    con.close()

    # Реэкспорты из вынесенных модулей сохранены на webapp.control
    for attr in ("verify_running", "clean_running", "busy_msg", "is_safe_organize_path", "VERIFY_TASKS"):
        assert hasattr(webapp.control, attr)


def test_people_sort_move_blocked_while_rescue_or_verify_and_invalid_merged_name(monkeypatch):
    """people.py: перенос файлов запрещён при активном rescue/verify; невалидное merged_name отбивается до слияния."""
    import webapp.control
    import webapp.people
    import webapp.rescue

    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    monkeypatch.setattr(webapp.rescue.rescue, "is_running", lambda: True)
    r = client.post("/api/people/sort/start", json={"allow_move": True, "mode": "move"})
    assert r.status_code == 409

    monkeypatch.setattr(webapp.rescue.rescue, "is_running", lambda: False)
    monkeypatch.setattr(webapp.control, "verify_running", lambda: True)
    r2 = client.post("/api/people/sort/start", json={"allow_move": True, "mode": "move"})
    assert r2.status_code == 409

    r3 = client.post(
        "/api/people/age-bridges/decision",
        json={"person_a_id": 1, "person_b_id": 2, "decision": "merge", "merged_name": "bad\x00name"},
    )
    assert r3.status_code == 400


def test_upload_unlim_read_endpoints_do_not_create_db_when_missing(tmp_path, monkeypatch):
    """GET /api/upload/files и /api/upload/export.csv не создают upload_unlim_state.db, если её нет."""
    from uploader import paths as up_paths

    missing = tmp_path / "missing_upload.db"
    monkeypatch.setattr(up_paths, "DB_FILE", missing)
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})

    r1 = client.get("/api/upload/files")
    assert r1.status_code == 200 and r1.json()["items"] == [] and r1.json()["total"] == 0
    r2 = client.get("/api/upload/export.csv")
    assert r2.status_code == 200 and "Относительный путь" in r2.text
    assert not missing.exists()


def test_webui_contracts_version_router_order_and_shutdown_cancels_update_timers(tmp_path, monkeypatch):
    """webui.APP_VERSION импортируется, порядок роутеров сохранён, shutdown отменяет таймеры selfupdate."""
    import webapp.selfupdate
    from uploader import paths as up_paths

    assert isinstance(webui.APP_VERSION, str) and webui.APP_VERSION
    monkeypatch.setattr(up_paths, "DB_FILE", tmp_path / "no_upload.db")
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    # Если бы file_list (/api/{source}/files) стоял раньше upload_unlim, /api/upload/files вернул бы 400
    assert client.get("/api/upload/files").status_code == 200
    assert client.get("/api/people/status").status_code in (200, 503)
    assert client.get("/api/unlim/thumb", params={"id": "missing"}).status_code == 404

    cancelled = []
    import webapp.rescue

    monkeypatch.setattr(webapp.selfupdate, "cancel_timers", lambda keep_exit=False: cancelled.append(keep_exit))
    monkeypatch.setattr(webapp.rescue.rescue, "stop", lambda: None)
    monkeypatch.setattr(webapp.tasks.tm, "stop_matching", lambda p: [])
    monkeypatch.setattr(webapp.diagnostics, "health_monitor", None)
    webui._shutdown_subsystems()
    assert cancelled == [False]


def test_mutual_exclusion_people_clean_organize_and_person_name_validation(monkeypatch, tmp_path):
    """Взаимоисключение people <-> clean/organize; валидация имени в PATCH и split."""
    import webapp.control
    import webapp.people

    client = TestClient(webui.app, headers={"Host": "localhost:8000"})

    # 1. clean_running блокирует /api/people/sort/start с allow_move=True
    monkeypatch.setattr(webapp.control, "clean_running", lambda: True)
    r_sort = client.post("/api/people/sort/start", json={"allow_move": True, "mode": "move"})
    assert r_sort.status_code == 409

    # 2. people_moving блокирует /api/organize (action="move") и /api/unlim/clean/start
    monkeypatch.setattr(webapp.control, "clean_running", lambda: False)
    monkeypatch.setattr(webapp.people, "people_moving", lambda: True)
    dl = tmp_path / "dl"
    dl.mkdir()
    r_org_move = client.post("/api/organize", json={"input": str(dl), "action": "move"}).json()
    assert r_org_move["ok"] is False and "людям" in r_org_move["msg"]

    r_clean = client.post("/api/unlim/clean/start", json={"all": True}).json()
    assert r_clean["ok"] is False and "людям" in r_clean["msg"]

    # 3. Валидация имени в PATCH и split (управляющие символы / длина > 200)
    monkeypatch.setattr(webapp.people, "people_moving", lambda: False)
    if webapp.people.PEOPLE_AVAILABLE:
        from sorter import paths as s_paths
        from sorter.state import SorterState

        monkeypatch.setattr(s_paths, "DB_FILE", tmp_path / "people.db")
        with SorterState(s_paths.DB_FILE) as st:
            pid = st.create_person(name="Исходное")
        bad_patch = client.patch(f"/api/people/persons/{pid}", json={"name": "плохо\x07имя"})
        assert bad_patch.status_code == 400
        long_patch = client.patch(f"/api/people/persons/{pid}", json={"name": "А" * 201})
        assert long_patch.status_code == 400

    bad_split = client.post("/api/people/persons/split", json={"face_ids": [1], "new_name": "a\nb"})
    assert bad_split.status_code == 400


def test_demo_isolation_clean_and_failed_routes(monkeypatch, tmp_path):
    """При demo=done & YADISK_DEMO=1 маршруты /api/unlim/clean и /api/*/failed не читают реальные БД."""
    unlim_db = tmp_path / "unlim.db"
    disk_db = tmp_path / "disk.db"
    con_u = sqlite3.connect(unlim_db)
    con_u.executescript(
        "CREATE TABLE unlim_files (file_id TEXT PRIMARY KEY, name TEXT, size INTEGER, status TEXT, error TEXT, trashed_at REAL);"
        "INSERT INTO unlim_files VALUES ('/photounlim/secret.jpg', 'secret.jpg', 123, 'failed', 'err', NULL);"
        "INSERT INTO unlim_files VALUES ('/photounlim/done.jpg', 'done.jpg', 456, 'downloaded', NULL, NULL);"
    )
    con_u.close()
    con_d = sqlite3.connect(disk_db)
    con_d.executescript(
        "CREATE TABLE files (remote_path TEXT PRIMARY KEY, size INTEGER, status TEXT, error TEXT);"
        "INSERT INTO files VALUES ('disk:/secret/fail.pdf', 789, 'failed', 'http_error | 500');"
    )
    con_d.close()

    monkeypatch.setattr(webapp.paths, "UNLIM_DB_FILE", unlim_db)
    monkeypatch.setattr(webapp.paths, "DB_FILE", disk_db)
    monkeypatch.setenv("YADISK_DEMO", "1")
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})

    clean_demo = client.get("/api/unlim/clean?demo=done").json()
    assert clean_demo == {"ok": True, "ready": 0, "ready_bytes": 0, "trashed": 0, "trashed_bytes": 0}
    disk_failed = client.get("/api/disk/failed?demo=done").json()
    assert disk_failed == {"items": [], "reasons": {}, "total": 0, "failed": 0, "gone": 0}
    unlim_failed = client.get("/api/unlim/failed?demo=done").json()
    assert unlim_failed == {"items": [], "reasons": {}, "total": 0, "failed": 0, "gone": 0}


def test_task_last_summary_and_local_disk_swr_and_gallery_long_path(monkeypatch, tmp_path):
    """Task сохраняет last_summary за пределами tail; local_disk SWR; gallery to_long_path."""
    import io
    import time

    import webapp.gallery
    import webapp.local_disk
    import webapp.status

    # 1. Task.log_lines + last_summary survive >300 lines
    summary_line = 'organize_summary | {"folders": 3}'
    stdout_lines = [summary_line + "\n"] + [f"moved file {i}\n" for i in range(320)]

    class _FakeProc:
        def __init__(self, lines):
            self.stdout = io.StringIO("".join(lines))

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    task = webapp.tasks.Task("organize", _FakeProc(stdout_lines))
    task.join(2.0)
    snap = task.snapshot()
    assert len(snap["log_tail"]) == 80
    assert snap["last_summary"] is not None and summary_line in snap["last_summary"]
    assert all(summary_line not in ln for ln in snap["log_tail"])

    # 2. local_disk SWR + status _unlim exclusion
    dl = tmp_path / "dl"
    (dl / "_unlim").mkdir(parents=True)
    (dl / "disk_file.bin").write_bytes(b"12345")
    (dl / "_unlim" / "u.bin").write_bytes(b"123")
    webapp.local_disk._local_size_cache.clear()
    monkeypatch.setattr(webapp.config, "get_config", lambda: {"token": "", "download_dir": str(dl), "max_workers": 4})
    monkeypatch.setattr(webapp.access, "token_snapshot", lambda _t: {"ok": False})
    monkeypatch.setattr(webapp.access, "check_cookies", lambda: {"ok": False})
    st = webapp.status.api_status()
    assert st["disk"]["local"]["bytes"] == 8 and st["unlim"]["local"]["bytes"] == 3

    # Запись протухшего кэша с sync=False сразу отдаёт stale без блокировки
    calls = []
    monkeypatch.setattr(webapp.local_disk, "_walk_size", lambda p, d, exclude_names=(): (calls.append(p) or (9, 99, False)))
    cache_key = (str(dl), ("_unlim",))
    # Час назад по тем же часам: на только что загруженной машине monotonic() меньше TTL, и at=0.0 был бы свежим
    stale_at = time.monotonic() - 3600
    webapp.local_disk._local_size_cache[cache_key] = {"at": stale_at, "data": {"files": 1, "bytes": 42, "partial": False}}
    stale = webapp.local_disk.local_size(str(dl), exclude_names=("_unlim",), sync=False)
    assert stale == {"files": 1, "bytes": 42, "partial": False}
    deadline = time.monotonic() + 2.0
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls

    # 3. gallery._local_file с to_long_path сохраняет проверку containment
    seen_long: list[str] = []
    orig_tlp = webapp.gallery.to_long_path

    def spy_tlp(p):
        res = orig_tlp(p)
        seen_long.append(res)
        return res

    monkeypatch.setattr(webapp.gallery, "to_long_path", spy_tlp)
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"x")
    udb = tmp_path / "unlim_gallery.db"
    con = sqlite3.connect(udb)
    con.execute("CREATE TABLE unlim_files (file_id TEXT PRIMARY KEY, local_path TEXT, status TEXT)")
    con.execute("INSERT INTO unlim_files VALUES ('/photounlim/out.jpg', ?, 'downloaded')", (str(outside),))
    con.commit()
    con.close()
    monkeypatch.setattr(webapp.paths, "UNLIM_DB_FILE", udb)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        webapp.gallery._local_file("/photounlim/out.jpg")
    assert exc.value.status_code == 404
    assert seen_long


def test_sorter_crop_quality_parity_person_stats_and_providers_cache(monkeypatch, tmp_path):
    """Качество кропа в ScrfdDetector совпадает с полноразмерным; get_person_with_stats и кеш ORT работают."""
    import math
    import sys
    import types

    import numpy as np
    from PIL import Image, ImageDraw

    from sorter.state import SorterState
    from sorter.vision.detector import compute_face_quality
    from sorter.vision.models import select_ort_providers

    # 1. Паритет compute_face_quality на кропе vs полном массиве
    img = Image.new("RGB", (320, 240), (90, 90, 90))
    draw = ImageDraw.Draw(img)
    draw.rectangle([100, 60, 180, 150], fill=(180, 170, 160), outline=(40, 40, 40))
    draw.ellipse([115, 85, 130, 100], fill=(20, 20, 20))
    draw.ellipse([150, 85, 165, 100], fill=(20, 20, 20))
    bbox = (100.2, 60.7, 180.4, 150.1)
    kps = [[122.5, 92.5], [157.5, 92.5], [140.0, 112.0], [125.0, 132.0], [155.0, 132.0]]
    full_q = compute_face_quality(np.asarray(img, dtype=np.uint8), bbox, kps, 0.92)
    ix1, iy1 = int(math.floor(bbox[0])), int(math.floor(bbox[1]))
    ix2, iy2 = int(math.ceil(bbox[2])), int(math.ceil(bbox[3]))
    crop_np = np.asarray(img.crop((ix1, iy1, ix2, iy2)), dtype=np.uint8)
    crop_q = compute_face_quality(
        crop_np,
        (bbox[0] - ix1, bbox[1] - iy1, bbox[2] - ix1, bbox[3] - iy1),
        [[px - ix1, py - iy1] for px, py in kps],
        0.92,
    )
    assert math.isclose(full_q, crop_q, rel_tol=1e-9, abs_tol=1e-9)

    # 2. select_ort_providers кешируется на объект get_available_providers
    calls = 0

    def _prov():
        nonlocal calls
        calls += 1
        return ["CPUExecutionProvider"]

    fake_ort = types.SimpleNamespace(get_available_providers=_prov)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    assert select_ort_providers(prefer_gpu=True) == ["CPUExecutionProvider"]
    assert select_ort_providers(prefer_gpu=True) == ["CPUExecutionProvider"]
    assert calls == 1

    # 3. get_person_with_stats совпадает с list_persons для одного профиля
    with SorterState(tmp_path / "sorter.db") as st:
        p1 = st.create_person(name="Анна", is_named=True)
        p2 = st.create_person(name="Борис", is_named=True)
        got1 = st.get_person_with_stats(p1)
        listed = {int(r["id"]): r for r in st.list_persons(include_ignored=True)}
        assert got1 == listed[p1] and got1["id"] != p2
        assert st.get_person_with_stats(999999) is None


