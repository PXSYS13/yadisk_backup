"""Эндпоинты интерфейса 2.0: настройки, запуск, повтор, списки нескачанного, папки, токен."""

import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

import webapp.access
import webapp.config
import webapp.control
import webapp.paths
import webapp.queue_db
import webapp.rescue
import webui


@pytest.fixture()
def client():
    return TestClient(webui.app, headers={"Host": "localhost:8000"})


def test_settings_default_to_everything(client):
    st = client.get("/api/settings").json()
    assert st["sources"] == ["disk", "unlim"]
    assert st["categories"] is None
    assert st["gentle"] is False and st["previews"] is True and st["resume"] is True
    assert "photos" in st["category_labels"]


def test_settings_roundtrip_and_validation(client, monkeypatch):
    r = client.post("/api/settings", json={"sources": ["unlim"], "categories": ["photos", "videos"],
                                           "gentle": True, "previews": False}).json()
    st = r["settings"]
    assert st["sources"] == ["unlim"] and st["categories"] == ["photos", "videos"]
    assert st["gentle"] is True and st["previews"] is False
    assert client.post("/api/settings", json={"all_categories": True}).json()["settings"]["categories"] is None
    assert client.post("/api/settings", json={"sources": []}).status_code == 400
    assert client.post("/api/settings", json={"categories": ["nonsense"]}).status_code == 400
    monkeypatch.setattr(webapp.rescue.rescue, "is_running", lambda: True)
    assert client.post("/api/settings", json={"sources": ["disk"]}).status_code == 409
    # Переключатели можно менять и во время скачивания
    assert client.post("/api/settings", json={"gentle": False}).status_code == 200


def test_gentle_toggle_during_download_asks_for_restart(client, monkeypatch):
    # Скачивание не идёт — режим сработает при запуске, подсказка не нужна
    assert "msg" not in client.post("/api/settings", json={"gentle": True}).json()
    monkeypatch.setattr(webapp.rescue.rescue, "is_running", lambda: True)
    msg = client.post("/api/settings", json={"gentle": False}).json()["msg"]
    assert "Обычный режим" in msg and "«Остановить»" in msg and "«Продолжить»" in msg
    # Значение не поменялось — молчим
    assert "msg" not in client.post("/api/settings", json={"gentle": False}).json()
    assert "Бережный режим" in client.post("/api/settings", json={"gentle": True}).json()["msg"]


def test_rescue_start_uses_saved_settings(client, monkeypatch):
    calls = {}
    monkeypatch.setattr(webapp.access, "preflight_sources", lambda d, u: {"error": None, "notes": [], "run_disk": d, "run_unlim": u})
    monkeypatch.setattr(webapp.rescue.rescue, "start", lambda **kw: (calls.update(kw), (True, "Спасение запущено"))[1])
    client.post("/api/settings", json={"sources": ["disk"], "categories": ["photos"], "gentle": True})
    r = client.post("/api/rescue/start").json()
    assert r["ok"] is True
    assert calls["do_disk"] is True and calls["do_unlim"] is False
    assert calls["disk_categories"] == ["photos"] and calls["workers"] == 2


def _fake_start(monkeypatch, started):
    monkeypatch.setattr(webapp.access, "preflight_sources", lambda d, u: {"error": None, "notes": [], "run_disk": d, "run_unlim": u})
    monkeypatch.setattr(webapp.rescue.rescue, "start", lambda **kw: (started.append(kw), (True, "Спасение запущено"))[1])
    monkeypatch.setattr(webapp.rescue.rescue, "is_running", lambda: False)
    monkeypatch.setattr(webapp.rescue.rescue, "stop", lambda: (True, "Остановлено"))
    webapp.rescue.rescue.events.clear()


def test_resume_after_restart_continues_an_unstopped_download(client, monkeypatch):
    """Программу закрыли посреди скачивания (окно, перезагрузка) — при запуске она продолжает сама."""
    started = []
    _fake_start(monkeypatch, started)
    # Ничего не запускали — продолжать нечего
    assert webapp.control.resume_after_restart() is False and not started
    assert client.post("/api/rescue/start").json()["ok"] is True
    assert webapp.config.resume_pending() is True
    assert webapp.control.resume_after_restart() is True and len(started) == 2
    assert any("продолжаю с того же места" in e["text"] for e in webapp.rescue.rescue.events)
    # «Остановить» — воля человека: после перезапуска программа ждёт команды
    client.post("/api/start/stop")
    assert webapp.config.resume_pending() is False
    assert webapp.control.resume_after_restart() is False and len(started) == 2


def test_resume_after_restart_can_be_switched_off(client, monkeypatch):
    started = []
    _fake_start(monkeypatch, started)
    client.post("/api/rescue/start")
    assert client.post("/api/settings", json={"resume": False}).json()["settings"]["resume"] is False
    assert webapp.control.resume_after_restart() is False and len(started) == 1
    client.post("/api/settings", json={"resume": True})
    assert webapp.control.resume_after_restart() is True and len(started) == 2
    # В демо-режиме ничего не запускаем
    monkeypatch.setenv("YADISK_DEMO", "1")
    assert webapp.control.resume_after_restart() is False


def test_resume_after_restart_says_why_it_could_not(client, monkeypatch):
    started = []
    _fake_start(monkeypatch, started)
    webapp.config.set_resume_pending(True)
    monkeypatch.setattr(webapp.access, "preflight_sources",
                        lambda d, u: {"error": "Подключите Диск", "notes": [], "run_disk": False, "run_unlim": False})
    assert webapp.control.resume_after_restart() is False and not started
    assert any("Не получилось продолжить скачивание после перезапуска: Подключите Диск" in e["text"]
               for e in webapp.rescue.rescue.events)


def _disk_db(path, rows):
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE files (remote_path TEXT PRIMARY KEY, size INTEGER, md5 TEXT, status TEXT,"
        " local_path TEXT, error TEXT, downloaded_at TIMESTAMP, storage_host TEXT, preview_path TEXT);"
    )
    con.executemany("INSERT INTO files (remote_path, size, status, error, preview_path) VALUES (?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()


def test_problem_files_explain_reasons(client, tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    _disk_db(db, [
        ("disk:/a.jpg", 10, "pending", "storage_down | сервер молчит", "/p/a.jpg.jpg"),
        ("disk:/b.pdf", 20, "failed", "PathNotFound: gone", None),
        ("disk:/c.txt", 30, "failed", "local_disk | OSError: no space", None),
        ("disk:/d.txt", 40, "pending", None, None),
        ("disk:/e.txt", 50, "downloaded", None, None),
    ])
    monkeypatch.setattr(webapp.paths, "DB_FILE", db)
    r = client.get("/api/disk/failed").json()
    assert r["total"] == 3
    states = {x["name"]: (x["state"], x["preview"]) for x in r["items"]}
    assert states == {"a.jpg": ("deferred", True), "b.pdf": ("failed", False), "c.txt": ("failed", False)}
    assert any("не отвечает" in k for k in r["reasons"])
    assert any("больше нет" in k for k in r["reasons"])
    assert any("ваш диск" in k for k in r["reasons"])
    assert r["failed"] == 2
    # Упавшие — первыми: их повторяют кнопкой, а отложенных бывают тысячи
    assert [x["state"] for x in client.get("/api/disk/failed?limit=2").json()["items"]] == ["failed", "failed"]
    assert client.get("/api/nope/failed").status_code == 404


def test_retry_failed_requeues_and_starts(client, tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    _disk_db(db, [("disk:/b.pdf", 20, "failed", "server_50x | 500", None)])
    monkeypatch.setattr(webapp.paths, "DB_FILE", db)
    monkeypatch.setattr(webapp.control, "api_rescue_start", lambda: {"ok": True, "msg": "Спасение запущено"})
    r = client.post("/api/rescue/retry_failed", json={"source": "disk"}).json()
    assert r["ok"] and r["count"] == 1
    con = sqlite3.connect(db)
    assert con.execute("SELECT status FROM files").fetchone()[0] == "pending"
    con.close()


def test_open_folder_only_opens_the_download_folder(client, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setenv("DOWNLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(webapp.config, "get_config", lambda: {"download_dir": str(tmp_path)})
    monkeypatch.setattr(webapp.control.os, "startfile", lambda p: opened.append(p), raising=False)
    monkeypatch.setattr(webapp.control.subprocess, "Popen", lambda args, **kw: opened.append(args[-1]))
    assert client.post("/api/open_folder", json={"which": "download"}).json()["ok"] is True
    assert opened and str(opened[0]) == str(tmp_path)
    assert client.post("/api/open_folder", json={"which": "previews"}).json()["ok"] is False  # папки ещё нет
    assert client.post("/api/open_folder", json={"which": "../../Windows"}).status_code == 400


def test_token_snapshot_does_not_block_after_first_check(monkeypatch):
    calls, answered = [], []
    yandex = threading.Event()

    def slow(token):
        calls.append(token)
        if len(calls) > 1:
            assert yandex.wait(10)  # Яндекс молчит, пока тест его не «отпустит»
        data = {"ok": True, "login": "x"}
        webapp.access._token_check_cache.update({"token": token, "at": time.time(), "data": data})
        answered.append(token)
        return data

    monkeypatch.setattr(webapp.access, "check_token", slow)
    monkeypatch.setitem(webapp.access._token_check_cache, "token", None)
    monkeypatch.setitem(webapp.access._token_check_cache, "data", None)
    assert webapp.access.token_snapshot("t")["ok"] is True  # первый раз — синхронно
    webapp.access._token_check_cache["at"] = 0  # устарело
    assert webapp.access.token_snapshot("t")["ok"] is True  # отдаёт прошлое значение сразу
    assert len(answered) == 1  # ответа Яндекса не ждали
    yandex.set()
    for _ in range(250):
        if len(answered) == 2:
            break
        time.sleep(0.02)
    assert len(calls) == 2  # проверка прошла в фоне


def test_reason_text_plain_language():
    assert "не отвечает" in webapp.queue_db.reason_text("storage_down | x")
    assert "медлен" in webapp.queue_db.reason_text("download_timeout | x") or "долго" in webapp.queue_db.reason_text("download_timeout | x")
    assert webapp.queue_db.reason_text(None) == ""


def test_retry_failed_counts_in_russian_and_checks_source(client, tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    _disk_db(db, [("disk:/b.pdf", 20, "failed", "server_50x | 500", None)])
    monkeypatch.setattr(webapp.paths, "DB_FILE", db)
    monkeypatch.setattr(webapp.control, "api_rescue_start", lambda: {"ok": True, "msg": "Спасение запущено"})
    r = client.post("/api/rescue/retry_failed", json={"source": "disk"}).json()
    assert r["msg"] == "Вернул в очередь 1 файл и запустил скачивание"
    # Неизвестный источник не запускает скачивание с «Вернул в очередь 0 файлов»
    assert client.post("/api/rescue/retry_failed", json={"source": "foo"}).status_code == 422


def test_forgetting_the_list_after_a_finished_run_drops_done(client, tmp_path, monkeypatch):
    """«Забыть список файлов» после конца запуска: Главная не говорит «Готово!» о забытом списке."""
    monkeypatch.setattr(webapp.paths, "DB_FILE", tmp_path / "state.db")
    monkeypatch.setattr(webapp.paths, "UNLIM_DB_FILE", tmp_path / "unlim_state.db")
    r = webapp.rescue.rescue
    monkeypatch.setattr(r, "state", "done")
    monkeypatch.setattr(r, "started_at", time.time() - 60)
    monkeypatch.setattr(r, "finished_at", time.time())
    assert client.post("/api/disk/clear").json()["ok"]
    assert (r.state, r.started_at, r.finished_at) == ("idle", None, None)
