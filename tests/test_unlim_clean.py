"""Тесты чистки Безлимита (unlim_clean.py): какие файлы уходят в Корзину и как идут запросы."""

import contextlib
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

import unlim_clean as ucl
import unlim_common as uc
import unlim_download as ud
import verify
from utils import EXIT_AUTH, EXIT_OK, EXIT_OUTAGE, EXIT_PARTIAL


def _db(tmp_path, rows):
    """unlim_state.db с файлами: (file_id, status, local_path, size)."""
    db = tmp_path / "unlim_state.db"
    c = sqlite3.connect(db)
    c.executescript(uc.UNLIM_SCHEMA)
    c.executemany("INSERT INTO unlim_files (file_id, name, status, local_path, size) VALUES (?, ?, ?, ?, ?)",
                  [(fid, fid.rsplit("/", 1)[-1], st, lp, size) for fid, st, lp, size in rows])
    c.commit()
    c.close()
    uc.ensure_unlim_schema(str(db))
    return str(db)


def _file(tmp_path, name, data=b"12345"):
    p = tmp_path / name
    p.write_bytes(data)
    return str(p)


def _many(tmp_path, n):
    """n скачанных файлов, у каждого свой файл на диске."""
    return [(f"/photounlim/{i}.jpg", "downloaded", _file(tmp_path, f"{i}.jpg"), 5) for i in range(n)]


def _trashed(db):
    c = sqlite3.connect(db)
    try:
        return {r[0] for r in c.execute("SELECT file_id FROM unlim_files WHERE trashed_at IS NOT NULL")}
    finally:
        c.close()


def test_pick_only_downloaded_files_that_are_on_disk(tmp_path):
    ok = _file(tmp_path, "a.jpg")
    short = _file(tmp_path, "b.jpg", b"12")
    bad = _file(tmp_path, "c.jpg")
    db = _db(tmp_path, [
        ("/photounlim/a.jpg", "downloaded", ok, 5),
        ("/photounlim/b.jpg", "downloaded", short, 5),          # другой размер
        ("/photounlim/c.jpg", "downloaded", bad, 5),            # проверка нашла проблему
        ("/photounlim/d.jpg", "downloaded", str(tmp_path / "нет.jpg"), 5),  # нет на диске
        ("/photounlim/e.jpg", "pending", None, 5),              # не скачан
        ("/photounlim/f.jpg", "downloaded", "", 5),             # неизвестно, где лежит
        ("photounlim:/g.jpg", "downloaded", _file(tmp_path, "g.jpg"), 5),  # имя фотосреза
    ])
    c = sqlite3.connect(db)
    c.execute("INSERT INTO unlim_verify_problems VALUES ('/photounlim/c.jpg', 'md5')")
    c.commit()
    c.close()

    ready, skipped = ucl.pick(db, None)

    assert [t.file_id for t in ready] == ["/photounlim/a.jpg", "photounlim:/g.jpg"]
    assert [t.remote for t in ready] == ["/photounlim/a.jpg", "/photounlim/g.jpg"]
    assert skipped == {"size": 1, "problem": 1, "missing": 2}


def test_pick_gives_a_shared_file_only_to_its_owner(tmp_path):
    """Фото A удалили с компьютера, на его имя легло фото B того же размера: в Корзину — только B."""
    import hashlib
    path = _file(tmp_path, "IMG_1.JPG", b"BBBBB")
    db = _db(tmp_path, [("/photounlim/a/IMG_1.JPG", "downloaded", path, 5),
                        ("/photounlim/b/IMG_1.JPG", "downloaded", path, 5)])
    c = sqlite3.connect(db)
    c.execute("UPDATE unlim_files SET md5 = ? WHERE file_id LIKE '%/a/%'", (hashlib.md5(b"AAAAA").hexdigest(),))
    c.execute("UPDATE unlim_files SET md5 = ? WHERE file_id LIKE '%/b/%'", (hashlib.md5(b"BBBBB").hexdigest(),))
    c.commit()
    c.close()
    ready, skipped = ucl.pick(db, None)
    assert [t.file_id for t in ready] == ["/photounlim/b/IMG_1.JPG"]
    assert skipped == {"problem": 1}


def test_pick_selected_ids_and_report_the_rest(tmp_path):
    ok = _file(tmp_path, "a.jpg")
    db = _db(tmp_path, [
        ("/photounlim/a.jpg", "downloaded", ok, 5),
        ("/photounlim/b.jpg", "downloaded", _file(tmp_path, "b.jpg"), 5),
        ("/photounlim/e.jpg", "pending", None, 5),
    ])
    ready, skipped = ucl.pick(db, ["/photounlim/a.jpg", "/photounlim/e.jpg", "/photounlim/zzz.jpg", "/disk/x.jpg"])
    assert [t.file_id for t in ready] == ["/photounlim/a.jpg"]
    assert skipped == {"not_downloaded": 1, "unknown": 2}


def test_pick_skips_already_trashed(tmp_path):
    ok = _file(tmp_path, "a.jpg")
    db = _db(tmp_path, [("/photounlim/a.jpg", "downloaded", ok, 5)])
    c = sqlite3.connect(db)
    c.execute("UPDATE unlim_files SET trashed_at = 1")
    c.commit()
    c.close()
    ready, skipped = ucl.pick(db, None)
    assert ready == [] and skipped == {}
    ready, skipped = ucl.pick(db, ["/photounlim/a.jpg"])
    assert ready == [] and skipped == {"trashed": 1}


class FakeApi:
    """models-v2: bulk-async-delete отвечает списком по операциям, статус — словарём oid → статус.

    cloud — что лежит на Безлимите: путь → (размер, MD5). Не задано — то же, что записано в базе.
    """

    def __init__(self, delete_answer=None, statuses=None, fail_with=None, cloud=None):
        self.calls = []
        self.delete_answer = delete_answer
        self.statuses = list(statuses or [])
        self.fail_with = fail_with
        self.cloud = cloud

    def __call__(self, s, sk, uid, method, params=None, retries=3):
        self.calls.append((method, params))
        if self.fail_with:
            raise self.fail_with
        if method == "mpfs/list":
            page = list(self.cloud.items())[params["offset"]:params["offset"] + ud.LIST_PAGE]
            return [{"type": "dir", "path": "/photounlim"}] + [
                {"type": "file", "path": path, "name": path.rsplit("/", 1)[-1], "meta": {"size": size, "md5": md5}}
                for path, (size, md5) in page]
        if method == "mpfs/bulk-async-delete":
            ops = params["operations"]
            if self.delete_answer is not None:
                return self.delete_answer(ops)
            return [{"oid": f"oid{i}"} for i, _ in enumerate(ops)]
        if method == "mpfs/bulk-operation-status":
            if self.statuses:
                return self.statuses.pop(0)
            return {oid: {"status": "DONE"} for oid in params["oids"]}
        raise AssertionError(method)


def test_trash_sends_chunks_of_40_and_marks_rows(tmp_path, monkeypatch):
    db = _db(tmp_path, _many(tmp_path, 85))
    api = FakeApi()
    monkeypatch.setattr(ucl, "api_call", api)
    monkeypatch.setattr(ucl.time, "sleep", lambda s: None)
    ready, _ = ucl.pick(db, None)

    res = ucl.trash(None, "sk", "uid", ready, db, say=lambda line: None)

    deletes = [p for m, p in api.calls if m == "mpfs/bulk-async-delete"]
    assert [len(p["operations"]) for p in deletes] == [40, 40, 5]
    assert deletes[0]["operations"][0] == {"src": ready[0].remote}
    assert res.trashed == 85 and res.failed == []
    assert len(_trashed(db)) == 85


def test_trash_waits_for_operation_and_keeps_failed(tmp_path, monkeypatch):
    db = _db(tmp_path, _many(tmp_path, 4))
    # 0 — ждём операцию, 1 — ошибка сразу, 2 — готово без операции, 3 — операция упала
    answer = lambda ops: [{"oid": "a"}, {"error": {"code": 77, "title": "нельзя"}}, {}, {"oid": "b"}]  # noqa: E731
    statuses = [{"a": {"status": "EXECUTING"}, "b": {"status": "WAITING"}},
                {"a": {"status": "DONE"}, "b": {"status": "FAILED", "error": "сбой"}}]
    api = FakeApi(delete_answer=answer, statuses=statuses)
    monkeypatch.setattr(ucl, "api_call", api)
    monkeypatch.setattr(ucl.time, "sleep", lambda s: None)
    ready, _ = ucl.pick(db, None)

    res = ucl.trash(None, "sk", "uid", ready, db, say=lambda line: None)

    assert _trashed(db) == {"/photounlim/0.jpg", "/photounlim/2.jpg"}
    assert res.trashed == 2
    assert [name for name, _ in res.failed] == ["1.jpg", "3.jpg"]
    polls = [p for m, p in api.calls if m == "mpfs/bulk-operation-status"]
    assert polls[0] == {"oids": ["a", "b"]} and polls[1] == {"oids": ["a", "b"]}


def test_trash_accepts_state_field_and_gives_up_after_timeout(tmp_path, monkeypatch):
    db = _db(tmp_path, _many(tmp_path, 2))
    api = FakeApi(delete_answer=lambda ops: [{"oid": "a"}, {"oid": "b"}])
    api.statuses = [{"a": {"state": "COMPLETED"}, "b": {"status": "EXECUTING"}}] + \
        [{"b": {"status": "EXECUTING"}}] * 1000
    monkeypatch.setattr(ucl, "api_call", api)
    clock = iter(range(0, 100000, 5))
    monkeypatch.setattr(ucl.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(ucl.time, "sleep", lambda s: None)
    ready, _ = ucl.pick(db, None)

    res = ucl.trash(None, "sk", "uid", ready, db, say=lambda line: None)

    assert _trashed(db) == {"/photounlim/0.jpg"}
    assert res.trashed == 1 and res.unknown == ["1.jpg"]


def test_trash_rejects_odd_answer_without_marking(tmp_path, monkeypatch):
    ok = _file(tmp_path, "a.jpg")
    db = _db(tmp_path, [("/photounlim/0.jpg", "downloaded", ok, 5)])
    api = FakeApi(delete_answer=lambda ops: {"error": {"code": 500}})
    monkeypatch.setattr(ucl, "api_call", api)
    ready, _ = ucl.pick(db, None)
    with pytest.raises(ucl.CleanError):
        ucl.trash(None, "sk", "uid", ready, db, say=lambda line: None)
    assert _trashed(db) == set()


def _plug(monkeypatch, api):
    """Поддельный Яндекс — и чистке, и сбору списка, с которого она начинается."""
    if api.cloud is None:
        c = sqlite3.connect(ucl.DB_FILE)
        api.cloud = {ucl.remote_path(fid): (size, md5)
                     for fid, size, md5 in c.execute("SELECT file_id, size, md5 FROM unlim_files")}
        c.close()
    monkeypatch.setattr(ud, "DB_FILE", ucl.DB_FILE)
    for module in (ucl, ud):
        monkeypatch.setattr(module, "api_call", api)
        monkeypatch.setattr(module, "get_sk_uid", lambda s: ("sk", "uid"))
    monkeypatch.setattr(ucl, "load_cookies", lambda: {})
    monkeypatch.setattr(ucl.time, "sleep", lambda s: None)


def _run_main(monkeypatch, argv, api, capsys):
    import webapp.paths
    monkeypatch.setattr(ucl, "LOG_DIR", str(webapp.paths.LOG_DIR))  # не создавать logs/ в проекте
    _plug(monkeypatch, api)
    monkeypatch.setattr(ucl, "make_session", lambda cookies: contextlib.nullcontext())
    code = ucl.main(argv)
    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if x.startswith("clean_summary | "))
    return code, json.loads(line[len("clean_summary | "):]), out


def test_main_all_prints_summary(tmp_path, monkeypatch, capsys):
    ok = _file(tmp_path, "a.jpg")
    db = _db(tmp_path, [("/photounlim/0.jpg", "downloaded", ok, 5), ("/photounlim/1.jpg", "pending", None, 5)])
    monkeypatch.setattr(ucl, "DB_FILE", db)
    code, summary, _ = _run_main(monkeypatch, ["--all"], FakeApi(), capsys)
    assert code == EXIT_OK
    assert summary["trashed"] == 1 and summary["trashed_bytes"] == 5 and summary["failed"] == 0
    assert summary["skipped"] == {}


def test_main_ids_file_and_partial_failure(tmp_path, monkeypatch, capsys):
    db = _db(tmp_path, _many(tmp_path, 2))
    monkeypatch.setattr(ucl, "DB_FILE", db)
    ids = tmp_path / "ids.json"
    ids.write_text(json.dumps(["/photounlim/0.jpg", "/photounlim/1.jpg", "/photounlim/2.jpg"]), encoding="utf-8")
    api = FakeApi(delete_answer=lambda ops: [{}, {"error": {"title": "нельзя"}}])
    code, summary, _ = _run_main(monkeypatch, ["--ids", str(ids)], api, capsys)
    assert code == EXIT_PARTIAL
    assert summary["trashed"] == 1 and summary["failed"] == 1
    assert summary["skipped"] == {"unknown": 1}
    assert summary["failed_examples"][0]["name"] == "1.jpg"


def test_main_auth_and_outage_codes(tmp_path, monkeypatch, capsys):
    ok = _file(tmp_path, "a.jpg")
    db = _db(tmp_path, [("/photounlim/0.jpg", "downloaded", ok, 5)])
    monkeypatch.setattr(ucl, "DB_FILE", db)
    code, _, out = _run_main(monkeypatch, ["--all"], FakeApi(fail_with=uc.AuthExpiredError("x")), capsys)
    assert code == EXIT_AUTH and "auth_expired | " in out
    code, _, out = _run_main(monkeypatch, ["--all"], FakeApi(fail_with=RuntimeError("HTTP 502")), capsys)
    assert code == EXIT_OUTAGE and "server_50x | " in out
    assert _trashed(db) == set()


def test_main_nothing_to_do_does_not_touch_yandex(tmp_path, monkeypatch, capsys):
    db = _db(tmp_path, [("/photounlim/1.jpg", "pending", None, 5)])
    monkeypatch.setattr(ucl, "DB_FILE", db)
    api = FakeApi()
    code, summary, _ = _run_main(monkeypatch, ["--all"], api, capsys)
    assert code == EXIT_OK and summary["trashed"] == 0 and api.calls == []


# ── Адреса Web UI: /api/unlim/clean, /api/unlim/clean/start|stop ──

from fastapi.testclient import TestClient  # noqa: E402

import webapp.paths  # noqa: E402
import webapp.rescue  # noqa: E402
import webapp.tasks  # noqa: E402
import webui  # noqa: E402


class _Proc:
    stdout: list = []

    def __init__(self):
        self.running = True

    def poll(self):
        return None if self.running else 0

    def terminate(self):
        self.running = False

    def wait(self, timeout=None):
        return 0


def _task(slot, cmd):
    t = webapp.tasks.Task(slot, _Proc(), cmd=cmd)
    t.thread.join(1)
    return t


@pytest.fixture()
def client():
    return TestClient(webui.app, headers={"Host": "localhost:8000"})


@pytest.fixture()
def started(monkeypatch):
    calls = []
    monkeypatch.setattr(webapp.tasks.tm, "start",
                        lambda slot, script, args: (calls.append((slot, script, args)), (True, "Запущено"))[1])
    return calls


def test_clean_start_needs_a_list_and_a_quiet_program(client, started, monkeypatch, tmp_path):
    assert client.post("/api/unlim/clean/start", json={"all": True}).json()["ok"] is False  # базы нет
    _db_at(webapp.paths.UNLIM_DB_FILE, tmp_path)
    assert client.post("/api/unlim/clean/start", json={}).json()["msg"] == "Отметьте файлы, которые нужно убрать в Корзину"
    assert client.post("/api/unlim/clean/start", json={"ids": ["/disk/a.jpg"]}).status_code == 422
    monkeypatch.setattr(webapp.rescue.rescue, "is_running", lambda: True)
    res = client.post("/api/unlim/clean/start", json={"all": True}).json()
    assert res["ok"] is False and "скачивание остановлено" in res["msg"]
    monkeypatch.setattr(webapp.rescue.rescue, "is_running", lambda: False)
    monkeypatch.setitem(webapp.tasks.tm._tasks, "unlim_collect", _task("unlim_collect", ["unlim_download.py", "--collect"]))
    assert "собирается список" in client.post("/api/unlim/clean/start", json={"all": True}).json()["msg"]
    assert started == []


def _db_at(path, tmp_path):
    db = _db(tmp_path, [("/photounlim/0.jpg", "downloaded", _file(tmp_path, "0.jpg"), 5),
                        ("/photounlim/1.jpg", "downloaded", _file(tmp_path, "1.jpg"), 7)])
    if str(path) != db:
        import shutil
        shutil.copy(db, path)
    return str(path)


def test_clean_start_runs_the_script(client, started, tmp_path):
    _db_at(webapp.paths.UNLIM_DB_FILE, tmp_path)
    assert client.post("/api/unlim/clean/start", json={"all": True}).json()["ok"] is True
    ids = ["/photounlim/0.jpg", "photounlim:/x.jpg"]
    assert client.post("/api/unlim/clean/start", json={"ids": ids}).json()["ok"] is True
    assert started[0] == ("unlim_collect", "unlim_clean.py", ["--all"])
    slot, script, args = started[1]
    assert args[0] == "--ids" and json.loads(Path(args[1]).read_text(encoding="utf-8")) == ids


def test_running_clean_blocks_downloads_and_is_stoppable(client, monkeypatch, tmp_path):
    _db_at(webapp.paths.UNLIM_DB_FILE, tmp_path)
    task = _task("unlim_collect", ["unlim_clean.py", "--all"])
    assert task.kind == "unlim_clean"
    monkeypatch.setitem(webapp.tasks.tm._tasks, "unlim_collect", task)
    monkeypatch.setattr(webapp.rescue.rescue, "start", lambda **kw: pytest.fail("скачивание поверх чистки"))
    for url, body in (("/api/rescue/start", None), ("/api/rescue/retry_failed", {"source": "all"}),
                      ("/api/rescue/relist", {"source": "all"})):
        res = client.post(url, json=body or {}).json()
        assert res["ok"] is False and "убираются в Корзину" in res["msg"], url
    assert client.post("/api/unlim/clean/start", json={"all": True}).json()["msg"] == "Чистка уже идёт"
    assert client.post("/api/unlim/clean/stop").json() == {"ok": True, "msg": "Чистка остановлена"}
    assert client.post("/api/unlim/clean/stop").json()["ok"] is False


def test_clean_counts(client, tmp_path):
    assert client.get("/api/unlim/clean").json()["ready"] == 0
    db = _db_at(webapp.paths.UNLIM_DB_FILE, tmp_path)
    c = sqlite3.connect(db)
    c.execute("UPDATE unlim_files SET trashed_at = 1 WHERE file_id = '/photounlim/1.jpg'")
    c.commit()
    c.close()
    res = client.get("/api/unlim/clean").json()
    assert (res["ready"], res["ready_bytes"], res["trashed"], res["trashed_bytes"]) == (1, 5, 1, 7)


# ── Находки ревью: перепроверка копии, отметки по ходу, странные ответы ──


def test_trash_rechecks_each_copy_right_before_its_chunk(tmp_path, monkeypatch):
    """Чистка всего Безлимита идёт часами: копию, пропавшую по ходу, не отправляем."""
    db = _db(tmp_path, _many(tmp_path, 2))
    api = FakeApi(delete_answer=lambda ops: [{} for _ in ops])
    monkeypatch.setattr(ucl, "api_call", api)
    ready, _ = ucl.pick(db, None)
    (tmp_path / "1.jpg").unlink()  # диск отключили / файл перенесли после старта
    res = ucl.trash(None, "sk", "uid", ready, db, say=lambda line: None)
    sent = [op["src"] for m, p in api.calls if m == "mpfs/bulk-async-delete" for op in p["operations"]]
    assert sent == ["/photounlim/0.jpg"]
    assert res.trashed == 1 and res.vanished == 1
    assert _trashed(db) == {"/photounlim/0.jpg"}


def test_trash_marks_confirmed_files_before_a_later_failure(tmp_path, monkeypatch):
    db = _db(tmp_path, _many(tmp_path, 2))

    def api(s, sk, uid, method, params=None, retries=3):
        if method == "mpfs/bulk-async-delete":
            return [{}, {"oid": "a"}]
        raise RuntimeError("HTTP 502")

    monkeypatch.setattr(ucl, "api_call", api)
    monkeypatch.setattr(ucl.time, "sleep", lambda s: None)
    ready, _ = ucl.pick(db, None)
    res = ucl.Result()
    with pytest.raises(RuntimeError):
        ucl.trash(None, "sk", "uid", ready, db, say=lambda line: None, res=res)
    assert _trashed(db) == {"/photounlim/0.jpg"} and res.trashed == 1


def test_trash_never_counts_an_odd_item_as_done(tmp_path, monkeypatch):
    db = _db(tmp_path, _many(tmp_path, 2))
    monkeypatch.setattr(ucl, "api_call", FakeApi(delete_answer=lambda ops: [None, "ошибка"]))
    ready, _ = ucl.pick(db, None)
    res = ucl.trash(None, "sk", "uid", ready, db, say=lambda line: None)
    assert res.trashed == 0 and len(res.failed) == 2 and _trashed(db) == set()


def test_trash_marks_files_already_gone_from_unlim(tmp_path, monkeypatch):
    """Повтор после обрыва: Яндекс отвечает «такого файла нет» — оригинала уже нет, не ошибка."""
    db = _db(tmp_path, _many(tmp_path, 1))
    gone = {"type": "mpfs", "statusCode": 404, "code": 71, "title": "resource not found"}
    monkeypatch.setattr(ucl, "api_call", FakeApi(delete_answer=lambda ops: [{"error": gone}]))
    ready, _ = ucl.pick(db, None)
    res = ucl.trash(None, "sk", "uid", ready, db, say=lambda line: None)
    assert (res.trashed, res.gone, res.failed) == (0, 1, [])
    assert _trashed(db) == {"/photounlim/0.jpg"}


def test_pick_skips_folders_named_like_the_copy(tmp_path):
    (tmp_path / "IMG.JPG").mkdir()
    db = _db(tmp_path, [("/photounlim/IMG.JPG", "downloaded", str(tmp_path / "IMG.JPG"), 0)])
    ready, skipped = ucl.pick(db, None)
    assert ready == [] and skipped == {"missing": 1}


def test_requeue_leaves_files_whose_original_is_in_trash(tmp_path):
    """Копию потеряли после чистки: в очередь её не ставим — оригинал только в Корзине Яндекса."""
    db = _db(tmp_path, [("/photounlim/a.jpg", "downloaded", str(tmp_path / "a.jpg"), 5),
                        ("/photounlim/b.jpg", "downloaded", str(tmp_path / "b.jpg"), 5)])
    c = sqlite3.connect(db)
    c.execute("UPDATE unlim_files SET trashed_at = 1 WHERE file_id = '/photounlim/a.jpg'")
    c.executemany("INSERT INTO unlim_verify_problems VALUES (?, 'missing')", [("/photounlim/a.jpg",), ("/photounlim/b.jpg",)])
    c.commit()
    c.close()
    assert uc.requeue_verify_problems(db, ("missing",), str(tmp_path))[0] == 1
    c = sqlite3.connect(db)
    rows = dict(c.execute("SELECT file_id, status FROM unlim_files"))
    left = {r[0] for r in c.execute("SELECT file_id FROM unlim_verify_problems")}
    c.close()
    assert rows == {"/photounlim/a.jpg": "downloaded", "/photounlim/b.jpg": "pending"}
    assert left == {"/photounlim/a.jpg"}


def test_run_closes_session_even_on_error(tmp_path, monkeypatch):
    ok = _file(tmp_path, "a.jpg")
    db = _db(tmp_path, [("/photounlim/0.jpg", "downloaded", ok, 5)])
    monkeypatch.setattr(ucl, "DB_FILE", db)
    exited = []

    class TrackedSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            exited.append(1)
            return False

    _plug(monkeypatch, FakeApi())
    monkeypatch.setattr(ucl, "make_session", lambda cookies: TrackedSession())
    monkeypatch.setattr(ucl, "trash", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        ucl._run(None, ucl.Result(), ucl.Counter())
    assert exited == [1]


def test_trash_refreshes_sk_once_on_auth_expired_and_reuses_it(tmp_path, monkeypatch):
    db = _db(tmp_path, _many(tmp_path, 2))
    seen_sks = []

    def flaky_api(s, sk, uid, method, params=None, retries=3):
        seen_sks.append((method, sk))
        if method == "mpfs/bulk-async-delete":
            if sk == "old_sk":
                raise uc.AuthExpiredError("bad_sk")
            return [{"oid": "o1"}, {"oid": "o2"}]
        if method == "mpfs/bulk-operation-status":
            if sk == "fresh_sk":
                raise uc.AuthExpiredError("bad_sk_2")
            return {"o1": {"status": "DONE"}, "o2": {"status": "DONE"}}
        raise AssertionError(method)

    refreshes = iter([("fresh_sk", "uid"), ("fresh_sk_2", "uid")])
    monkeypatch.setattr(ucl, "api_call", flaky_api)
    monkeypatch.setattr(ucl, "get_sk_uid", lambda s: next(refreshes))
    monkeypatch.setattr(ucl.time, "sleep", lambda _: None)
    ready, _ = ucl.pick(db, None)

    res = ucl.trash(object(), "old_sk", "uid", ready, db, say=lambda _: None)
    assert res.trashed == 2
    assert seen_sks == [
        ("mpfs/bulk-async-delete", "old_sk"),
        ("mpfs/bulk-async-delete", "fresh_sk"),
        ("mpfs/bulk-operation-status", "fresh_sk"),
        ("mpfs/bulk-operation-status", "fresh_sk_2"),
    ]


def test_wait_raises_clean_error_on_top_level_error_dict(tmp_path, monkeypatch):
    db = _db(tmp_path, _many(tmp_path, 1))
    api = FakeApi(delete_answer=lambda ops: [{"oid": "o1"}], statuses=[{"error": {"code": 500, "title": "fail"}}])
    monkeypatch.setattr(ucl, "api_call", api)
    monkeypatch.setattr(ucl.time, "sleep", lambda _: None)
    ready, _ = ucl.pick(db, None)

    with pytest.raises(ucl.CleanError, match="fail"):
        ucl.trash(None, "sk", "uid", ready, db, say=lambda _: None)
    polls = [p for m, p in api.calls if m == "mpfs/bulk-operation-status"]
    assert len(polls) == 1  # остановился сразу, не крутился до таймаута


# ── Копия на компьютере должна быть той же, что на Яндексе ──────────────────


def _md5(data):
    return hashlib.md5(data).hexdigest()


def _photos(tmp_path, monkeypatch, on_yandex, on_disk=None):
    """Скачанные фото: имя → байты оригинала; on_disk — что на самом деле лежит на компьютере."""
    db = _db(tmp_path, [(f"/photounlim/{name}", "downloaded",
                         _file(tmp_path, name, (on_disk or {}).get(name, data)), len(data))
                        for name, data in on_yandex.items()])
    c = sqlite3.connect(db)
    c.executemany("UPDATE unlim_files SET md5 = ? WHERE file_id = ?",
                  [(_md5(data), f"/photounlim/{name}") for name, data in on_yandex.items()])
    c.commit()
    c.close()
    monkeypatch.setattr(ucl, "DB_FILE", db)
    return db


def _sent(api):
    return [op["src"] for m, p in api.calls if m == "mpfs/bulk-async-delete" for op in p["operations"]]


def _rows(db, sql):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def _check(db):
    """То же, что считает «Проверить скачанные файлы» для Безлимита."""
    items = [verify.Item(*r) for r in _rows(db, "SELECT file_id, local_path, size, md5 FROM unlim_files "
                                                "WHERE status = 'downloaded'")]
    return verify.check_files(items, cache=uc.get_unlim_verify_cache(db))


def test_photo_replaced_on_yandex_goes_back_to_the_queue_not_to_trash(tmp_path, monkeypatch, capsys):
    """Список в базе устарел: под тем же путём на Яндексе уже другое фото, а копии его у человека нет."""
    db = _photos(tmp_path, monkeypatch, {"a.jpg": b"old photo", "b.jpg": b"b"})
    api = FakeApi(cloud={"/photounlim/a.jpg": (9, _md5(b"NEW photo")), "/photounlim/b.jpg": (1, _md5(b"b"))})
    code, summary, out = _run_main(monkeypatch, ["--all"], api, capsys)
    assert code == EXIT_OK and _sent(api) == ["/photounlim/b.jpg"]
    assert summary["trashed"] == 1 and summary["skipped"] == {"changed": 1}
    assert _rows(db, "SELECT status, trashed_at FROM unlim_files WHERE name = 'a.jpg'") == [("pending", None)]
    assert "читаю свежий список Безлимита" in out


def test_files_absent_from_the_fresh_list_are_left_alone(tmp_path, monkeypatch, capsys):
    """Куки от другого аккаунта: строки первого не отправляем и убранными не считаем."""
    db = _photos(tmp_path, monkeypatch, {"a.jpg": b"a", "b.jpg": b"b"})
    api = FakeApi(cloud={"/photounlim/b.jpg": (1, _md5(b"b"))})
    code, summary, _ = _run_main(monkeypatch, ["--all"], api, capsys)
    assert code == EXIT_OK and _sent(api) == ["/photounlim/b.jpg"]
    assert summary["skipped"] == {"not_listed": 1}
    assert _rows(db, "SELECT status, trashed_at FROM unlim_files WHERE name = 'a.jpg'") == [("downloaded", None)]


@pytest.mark.parametrize("error,code", [(RuntimeError("HTTP 504"), EXIT_OUTAGE),
                                        (uc.AuthExpiredError("401"), EXIT_AUTH)])
def test_list_broken_midway_trashes_nothing(tmp_path, monkeypatch, capsys, error, code):
    db = _photos(tmp_path, monkeypatch, {"a.jpg": b"a", "b.jpg": b"b"})
    monkeypatch.setattr(ud, "LIST_PAGE", 1)
    monkeypatch.setattr(ud, "LIST_PAGE_PAUSES", ())

    class Broken(FakeApi):
        def __call__(self, s, sk, uid, method, params=None, retries=3):
            if method == "mpfs/list" and params["offset"]:
                raise error
            return super().__call__(s, sk, uid, method, params, retries)

    api = Broken()
    assert _run_main(monkeypatch, ["--all"], api, capsys)[0] == code
    assert _sent(api) == [] and _trashed(db) == set()


def test_damaged_copy_keeps_its_original_and_shows_up_in_the_check(tmp_path, monkeypatch, capsys):
    """После сбоя питания на месте фото — нули той же длины: оригинал остаётся, файл можно скачать заново."""
    photo = b"photo of the wedding"
    db = _photos(tmp_path, monkeypatch, {"a.jpg": photo, "b.jpg": b"b"}, on_disk={"a.jpg": bytes(len(photo))})
    uc.save_verify_problems([("/photounlim/old.jpg", "missing")], db)  # итог прошлой проверки не стираем
    api = FakeApi()
    code, summary, out = _run_main(monkeypatch, ["--all"], api, capsys)
    assert code == EXIT_OK and _sent(api) == ["/photounlim/b.jpg"] and _trashed(db) == {"/photounlim/b.jpg"}
    assert summary["trashed"] == 1 and summary["skipped"] == {"md5": 1}
    assert sum("Не совпали с оригиналами: 1 файл" in line for line in out.splitlines()) == 1
    assert _rows(db, "SELECT * FROM unlim_verify_problems ORDER BY file_id") == [
        ("/photounlim/a.jpg", "md5"), ("/photounlim/old.jpg", "missing")]
    # Сверенное чисткой проверка второй раз не читает, а повреждённую копию находит сама
    summary, problems = _check(db)
    assert summary["cached"] == 1 and problems == [("/photounlim/a.jpg", "md5")]
    # Кнопка «Заменить повреждённые» видит её сразу
    assert uc.requeue_verify_problems(db, ("size", "md5"), str(tmp_path))[0] == 1
    assert _rows(db, "SELECT status FROM unlim_files WHERE name = 'a.jpg'") == [("pending",)]


def test_copy_that_cannot_be_read_keeps_its_original(tmp_path, monkeypatch, capsys):
    db = _photos(tmp_path, monkeypatch, {"a.jpg": b"a"})

    def busy(path, on_chunk):
        raise PermissionError(13, "файл занят")

    monkeypatch.setattr(ucl, "_md5", busy)
    api = FakeApi()
    _code, summary, out = _run_main(monkeypatch, ["--all"], api, capsys)
    assert _sent(api) == [] and summary["skipped"] == {"unreadable": 1}
    assert "Не удалось прочитать 1 файл" in out
    assert _rows(db, "SELECT * FROM unlim_verify_problems") == []  # новая копия его не заменит


def test_copy_already_compared_is_not_read_again(tmp_path, monkeypatch):
    """Сверенное проверкой или прошлой чисткой берём из кэша; изменившийся файл читаем снова."""
    db = _photos(tmp_path, monkeypatch, {"a.jpg": b"12345", "b.jpg": b"b"})
    read, real = [], ucl._md5
    monkeypatch.setattr(ucl, "_md5", lambda p, cb: (read.append(Path(p).name), real(p, cb))[1])
    monkeypatch.setattr(ucl, "api_call", FakeApi(delete_answer=lambda ops: [{"error": "занято"} for _ in ops]))

    def clean():
        read.clear()
        return ucl.trash(None, "sk", "uid", ucl.pick(db, None)[0], db, say=lambda line: None)

    clean()
    assert read == ["a.jpg", "b.jpg"]
    clean()
    assert read == []
    (tmp_path / "a.jpg").write_bytes(b"54321")
    os.utime(tmp_path / "a.jpg", (1_000_000_000, 1_000_000_000))
    assert clean().differs == {"md5": 1} and read == ["a.jpg"]


@pytest.mark.parametrize("known_md5", [False, True], ids=["no-md5", "busy-file"])
def test_shared_copy_with_an_unclear_owner_is_left_alone(tmp_path, monkeypatch, known_md5):
    """На один файл указывают два фото, а чей он, решить нечем: наугад не убираем ни одного."""
    path = _file(tmp_path, "IMG_1.JPG", b"BBBBB")
    db = _db(tmp_path, [("/photounlim/a/IMG_1.JPG", "downloaded", path, 5),
                        ("/photounlim/b/IMG_1.JPG", "downloaded", path, 5)])
    if known_md5:
        c = sqlite3.connect(db)
        c.executemany("UPDATE unlim_files SET md5 = ? WHERE file_id = ?",
                      [(_md5(b"AAAAA"), "/photounlim/a/IMG_1.JPG"), (_md5(b"BBBBB"), "/photounlim/b/IMG_1.JPG")])
        c.commit()
        c.close()

        def busy(path, on_chunk):
            raise PermissionError(13, "файл занят")

        monkeypatch.setattr(verify, "_md5", busy)
    assert ucl.pick(db, None) == ([], {"problem": 2})


def test_progress_does_not_stop_while_copies_are_compared(tmp_path, monkeypatch, capsys):
    """Сверка пачки больших видео идёт минутами: ход виден и в это время, и пока читается список."""
    _photos(tmp_path, monkeypatch, {f"{i}.jpg": b"%d" % i for i in range(3)})
    monkeypatch.setattr(ucl, "PROGRESS_EVERY_SEC", 0)
    _code, _summary, out = _run_main(monkeypatch, ["--all"], FakeApi(), capsys)
    steps = [json.loads(x.split(" | ", 1)[1]) for x in out.splitlines() if x.startswith("clean_progress | ")]
    assert steps[0] == {"done": 0, "total": 3, "trashed": 0, "failed": 0, "stage": "list", "found": 3}
    done = [p["done"] for p in steps[1:]]
    assert set(done) == {0, 1, 2, 3} and done == sorted(done)
    assert all(set(p) == {"done", "total", "trashed", "failed"} for p in steps[1:])
