"""«Вышла версия X.Y.Z»: номера версий, GitHub раз в 6 часов в фоне, тишина при сбоях, /api/status.update."""

import json
import threading
import time

import pytest
import requests
import urllib3
from fastapi.testclient import TestClient

import utils
import webapp.access
import webapp.demo
import webapp.status
import webapp.updates as updates
import webui

PAGE = "https://github.com/PXSYS13/yadisk_backup/releases/tag/v2.8.0"


def _wait_check():
    """Дождаться фоновой проверки: она не должна пережить подмены теста."""
    if updates._thread is not None:
        updates._thread.join(timeout=10)
        assert not updates._thread.is_alive()


@pytest.fixture
def github(monkeypatch):
    """Подменённый GitHub: answers — очередь ответов (None — не ответил), calls — сколько раз спросили."""
    answers, calls = [], []

    def fake_fetch(url=None):
        calls.append(1)
        return answers.pop(0) if answers else None

    monkeypatch.setattr(updates, "RELEASES_URL", "https://example.test/latest")
    monkeypatch.setattr(updates, "fetch_latest", fake_fetch)
    yield answers, calls
    _wait_check()


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.raw = self

    def read(self, n, decode_content=True):
        return self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_versions_compare_as_numbers_not_strings():
    assert updates.parse_version("v2.7.10") == (2, 7, 10)
    assert updates.parse_version(" 2.8 ") == (2, 8, 0)
    for junk in (None, 280, "", "latest", "v2", "v2.8.0-beta", "2.8.0.1", "v2.x.1", "v" + "9" * 50 + ".0.0"):
        assert updates.parse_version(junk) is None, junk
    assert updates.is_newer("v2.10.0", "2.9.9")  # строкой «2.10.0» меньше «2.9.9»
    assert updates.is_newer("v2.7.10", "2.7.9")
    assert updates.is_newer("v3.0.0", "2.99.99")
    assert not updates.is_newer("v2.7.2", "2.7.2")
    assert not updates.is_newer("v2.6.1", "2.7.2")  # архив main новее последнего релиза — молчим
    assert not updates.is_newer("latest", "2.7.2") and not updates.is_newer("v2.8.0", None)


def test_update_info_only_when_github_is_newer():
    latest = {"version": "2.8.0", "url": PAGE}
    assert updates.update_info(latest, "2.7.2") == {"current": "2.7.2", "latest": "2.8.0", "url": PAGE}
    assert updates.update_info(latest, "2.8.0") is None
    assert updates.update_info(latest, "2.10.0") is None
    assert updates.update_info(None, "2.7.2") is None
    assert updates.update_info({"version": "999.0.0", "url": PAGE})["current"] == utils.APP_VERSION


def test_fetch_latest_reads_tag_and_release_page(monkeypatch):
    seen = {}
    answer = {}

    def fake_get(url, **kw):
        seen.update(kw, url=url)
        return answer["r"]

    monkeypatch.setattr(updates.requests, "get", fake_get)
    answer["r"] = _Resp(200, {"tag_name": "v2.8.0", "html_url": PAGE, "body": "Что нового: " + "я" * 50000})
    assert updates.fetch_latest("https://example.test/latest") == {"version": "2.8.0", "url": PAGE}
    assert seen["url"] == "https://example.test/latest" and seen["timeout"] == updates.FETCH_TIMEOUT
    # Ссылка не на релиз этого проекта — «Что нового» ведёт на страницу релизов проекта
    answer["r"] = _Resp(200, {"tag_name": "2.8", "html_url": "https://example.com/x"})
    assert updates.fetch_latest("https://example.test/latest") == {"version": "2.8.0", "url": updates.RELEASES_PAGE}


def test_fetch_latest_finds_the_program_among_release_files(monkeypatch):
    """ZIP релиза годится, только если GitHub назвал его контрольную сумму. Странный список файлов не мешает
    узнать о новой версии."""
    url = "https://github.com/PXSYS13/yadisk_backup/releases/download/v2.8.0/yadisk_backup-main.zip"
    good = {"name": "yadisk_backup-main.zip", "browser_download_url": url, "digest": "sha256:" + "ab" * 32}

    def found(assets):
        answer = _Resp(200, {"tag_name": "v2.8.0", "html_url": PAGE, "assets": assets})
        monkeypatch.setattr(updates.requests, "get", lambda url, **kw: answer)
        release = updates.fetch_latest("https://example.test/latest")
        assert release["version"] == "2.8.0" and release["url"] == PAGE
        return release.get("zip")

    assert found([{"name": "notes.txt"}, good]) == {"url": url, "sha256": "ab" * 32}
    for bad in (None, {}, "zip", [], [None, 1], [{**good, "name": "other.zip"}], [{**good, "digest": None}],
                [{**good, "digest": "sha256:abab"}], [{**good, "digest": "sha512:" + "ab" * 32}],
                [{**good, "browser_download_url": None}],
                [{**good, "browser_download_url": "https://example.com/yadisk_backup-main.zip"}]):
        assert found(bad) is None, bad


def test_fetch_latest_is_silent_on_any_failure(monkeypatch):
    answer = {}

    def fake_get(url, **kw):
        if isinstance(answer["r"], Exception):
            raise answer["r"]
        return answer["r"]

    class Broken(_Resp):
        def read(self, n, decode_content=True):
            raise urllib3.exceptions.ProtocolError("обрыв посреди ответа")

    monkeypatch.setattr(updates.requests, "get", fake_get)
    for bad in (requests.ConnectionError("нет сети"), requests.Timeout("GitHub молчит"),
                _Resp(403, {"message": "API rate limit exceeded"}), _Resp(404, b"Not Found"),
                _Resp(200, b"<html>"), _Resp(200, b"\xff\xfe"), _Resp(200, b" " * (updates.MAX_BYTES + 10)),
                _Resp(200, [1, 2]), _Resp(200, {"tag_name": "latest"}), _Resp(200, {"name": "без номера"}),
                _Resp(200, {"tag_name": "v2.9.0", "draft": True}),
                _Resp(200, {"tag_name": "v2.9.0", "prerelease": True}), Broken(200, b"")):
        answer["r"] = bad
        assert updates.fetch_latest("https://example.test/latest") is None, bad

    # Проверка выключена (так в тестах) — без единого запроса
    def no_requests(url, **kw):
        raise AssertionError("запрос к GitHub при выключенной проверке")

    monkeypatch.setattr(updates.requests, "get", no_requests)
    assert updates.fetch_latest("") is None


def test_asks_github_in_background_at_most_every_6_hours(github, monkeypatch):
    answers, calls = github
    monkeypatch.setattr(utils, "APP_VERSION", "2.7.2")
    answers.extend([{"version": "2.8.0", "url": PAGE}, None, {"version": "2.9.0", "url": PAGE}])
    t0, every = 1000.0, updates.CHECK_EVERY_SEC
    # Первый опрос статуса GitHub не ждёт: ответа ещё нет, проверка ушла в фон
    assert updates.snapshot(now=t0) is None
    _wait_check()
    assert len(calls) == 1
    info = {"current": "2.7.2", "latest": "2.8.0", "url": PAGE}
    assert updates.snapshot(now=t0 + 1) == info
    # Следующие 6 часов — из памяти
    assert updates.snapshot(now=t0 + every - 1) == info
    _wait_check()
    assert len(calls) == 1
    # Через 6 часов GitHub не ответил — плашка остаётся по прошлому ответу
    assert updates.snapshot(now=t0 + every) == info
    _wait_check()
    assert len(calls) == 2 and updates.snapshot(now=t0 + every + 1) == info
    # Ещё через 6 часов — вышла следующая версия
    updates.snapshot(now=t0 + 2 * every)
    _wait_check()
    assert len(calls) == 3 and updates.snapshot(now=t0 + 2 * every + 1)["latest"] == "2.9.0"


def test_failures_from_the_start_keep_quiet(github):
    answers, calls = github
    assert updates.snapshot(now=0) is None
    _wait_check()
    assert updates.snapshot(now=1) is None and len(calls) == 1
    # Сбой самой проверки не оставляет её «занятой» навсегда
    assert updates._state["busy"] is False


def test_slow_github_never_blocks_status(monkeypatch):
    release = threading.Event()
    calls = []

    def slow_fetch(url=None):
        calls.append(1)
        release.wait(10)
        return {"version": "999.0.0", "url": PAGE}

    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    monkeypatch.setattr(updates, "RELEASES_URL", "https://example.test/latest")
    monkeypatch.setattr(updates, "fetch_latest", slow_fetch)
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    try:
        started = time.monotonic()
        assert client.get("/api/status").json()["update"] is None
        # Пока GitHub думает, вторая проверка не запускается
        assert client.get("/api/status").json()["update"] is None
        assert time.monotonic() - started < 5
    finally:
        release.set()
        _wait_check()
    assert len(calls) == 1
    assert _release(client.get("/api/status").json()["update"]) == {"current": utils.APP_VERSION,
                                                                    "latest": "999.0.0", "url": PAGE}


def _release(upd: dict) -> dict:
    """/api/status.update без install: что известно о новой версии на GitHub."""
    return {k: upd[k] for k in ("current", "latest", "url")}


def test_status_update_key_keeps_the_other_keys(monkeypatch):
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    st = webapp.status.api_status()
    assert st["update"] is None  # в тестах проверка выключена
    for key in ("app_version", "donation_url", "telegram_url", "telegram_handle", "youtube_url", "config",
                "token", "cookies", "onboarding", "disk", "unlim", "tasks", "pipeline", "rescue", "settings",
                "links", "demo", "diagnostics", "yandex_health", "free_space", "news", "exit_codes"):
        assert key in st, key
    monkeypatch.setitem(updates._state, "latest", {"version": "999.0.0", "url": PAGE})
    upd = webapp.status.api_status()["update"]
    assert _release(upd) == {"current": utils.APP_VERSION, "latest": "999.0.0", "url": PAGE}
    # Можно ли поставить её кнопкой «Обновить программу» — webapp.selfupdate.install_info
    assert set(upd["install"]) == {"ok", "why", "busy", "restart", "launcher"}
    monkeypatch.setitem(updates._state, "latest", {"version": utils.APP_VERSION, "url": PAGE})
    assert webapp.status.api_status()["update"] is None


def test_demo_state_update(monkeypatch):
    monkeypatch.setenv("YADISK_DEMO", "1")
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    assert "update" in webapp.demo.DEMO_STATES
    st = client.get("/api/status?demo=update").json()
    upd = st["update"]
    assert st["demo"] == "update" and upd["current"] == utils.APP_VERSION
    assert updates.is_newer(upd["latest"], upd["current"])
    assert upd["url"].startswith("https://github.com/PXSYS13/yadisk_backup/releases")
    # Главная прячет плашку, пока нужно действие, — в демо его нет
    assert st["rescue"]["action"] is None and st["rescue"]["state"] == "idle"
    # Остальные демо-состояния — без плашки, даже если GitHub знает о новой версии
    monkeypatch.setitem(updates._state, "latest", {"version": "999.0.0", "url": PAGE})
    assert client.get("/api/status?demo=ready").json()["update"] is None
    # Без YADISK_DEMO демо выключено — настоящий ответ
    monkeypatch.delenv("YADISK_DEMO")
    assert client.get("/api/status?demo=update").json()["update"]["latest"] == "999.0.0"


def test_manual_update_check_endpoint_states(github, monkeypatch):
    answers, calls = github
    monkeypatch.setattr(utils, "APP_VERSION", "3.6.1")
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})

    # 1. Найдена новая версия
    answers.append({"version": "3.7.0", "url": PAGE})
    r1 = client.post("/api/update/check").json()
    assert r1["ok"] is True and r1["state"] == "available" and r1["latest"] == "3.7.0"
    assert isinstance(r1["checked_at"], float) and "install" in r1
    st = client.get("/api/status").json()
    assert st["update"]["latest"] == "3.7.0"
    assert st["update_meta"]["last_ok"] is True and st["update_meta"]["latest"] == "3.7.0"

    # 2. Уже последняя версия
    answers.append({"version": "3.6.1", "url": PAGE})
    r2 = client.post("/api/update/check").json()
    assert r2["ok"] is True and r2["state"] == "up_to_date" and "3.6.1" in r2["msg"]
    assert client.get("/api/status").json()["update"] is None

    # 3. GitHub не ответил
    answers.append(None)
    r3 = client.post("/api/update/check").json()
    assert r3["ok"] is False and r3["state"] == "offline"
    assert client.get("/api/status").json()["update_meta"]["last_ok"] is False
    assert len(calls) == 3

    # 4. Проверка выключена (пустой RELEASES_URL)
    monkeypatch.setattr(updates, "RELEASES_URL", "")
    r4 = client.post("/api/update/check").json()
    assert r4["ok"] is False and r4["state"] == "disabled"


def test_auto_update_setting_and_maybe_auto_install(github, monkeypatch):
    import webapp.selfupdate as su

    answers, _calls = github
    monkeypatch.setattr(utils, "APP_VERSION", "3.6.1")
    started = []
    monkeypatch.setattr(su, "start_install", lambda: (started.append(1) or True, "ok"))
    monkeypatch.setattr(
        su,
        "install_info",
        lambda cfg=None: {"ok": True, "why": None, "busy": None, "restart": "auto", "launcher": "webui.bat"},
    )

    # По умолчанию auto_update выключен — фоновая проверка не запускает установку
    answers.append({"version": "3.7.0", "url": PAGE})
    updates.check()
    assert started == []

    # Включаем через API настроек — при следующей находке запускается ровно один раз на версию
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    resp = client.post("/api/settings", json={"auto_update": True}).json()
    assert resp["ok"] is True and resp["settings"]["auto_update"] is True

    answers.append({"version": "3.7.0", "url": PAGE})
    updates.check()
    assert len(started) == 1

    # Повторная проверка той же версии не запускает установку по кругу
    answers.append({"version": "3.7.0", "url": PAGE})
    updates.check()
    assert len(started) == 1

    # Если перезапуск только вручную — автоустановка молчит
    monkeypatch.setattr(
        su,
        "install_info",
        lambda cfg=None: {"ok": True, "why": None, "busy": None, "restart": "manual", "launcher": "webui.bat"},
    )
    answers.append({"version": "3.8.0", "url": PAGE})
    updates.check()
    assert len(started) == 1


def test_auto_update_waits_for_the_download_to_finish(github, monkeypatch):
    """Версия вышла, пока шло скачивание: ставим её вскоре после его конца. Раньше попытка была только
    в момент ответа GitHub, а он раз в 6 часов: кто качает подолгу, мог не обновиться никогда."""
    import webapp.selfupdate as su

    answers, calls = github
    monkeypatch.setattr(utils, "APP_VERSION", "3.6.1")
    monkeypatch.setenv("BACKUP_AUTO_UPDATE", "1")
    monkeypatch.setattr(su, "AUTO_EVERY_SEC", 0.01)
    busy = {"why": su.STOP_FIRST}
    looked, started = threading.Semaphore(0), threading.Event()

    def install_info(cfg=None):
        looked.release()
        return {"ok": True, "why": None, "busy": busy["why"], "restart": "auto", "launcher": "webui.bat"}

    monkeypatch.setattr(su, "install_info", install_info)
    monkeypatch.setattr(su, "start_install", lambda: (started.set() or True, "ok"))
    answers.append({"version": "3.7.0", "url": PAGE})
    su.start_auto_install()  # страница закрыта: GitHub спрашивает сам этот поток
    try:
        for _ in range(3):
            assert looked.acquire(timeout=5)
        assert len(calls) == 1 and not started.is_set()
        busy["why"] = None
        assert started.wait(5)
    finally:
        su.stop_auto_install()


def test_auto_update_that_could_not_start_is_tried_again(github, monkeypatch):
    """Между «свободна» и «ставлю» началось скачивание: эта версия не считается уже опробованной."""
    import webapp.selfupdate as su

    monkeypatch.setattr(utils, "APP_VERSION", "3.6.1")
    monkeypatch.setenv("BACKUP_AUTO_UPDATE", "1")
    monkeypatch.setattr(su, "install_info", lambda cfg=None: {"ok": True, "busy": None, "restart": "auto"})
    monkeypatch.setitem(updates._state, "latest", {"version": "3.7.0", "url": PAGE})
    results = [(False, su.STOP_FIRST), (True, "ok"), (True, "ok")]
    monkeypatch.setattr(su, "start_install", lambda: results.pop(0))
    assert [su.maybe_auto_install() for _ in range(3)] == [False, True, False]
    assert len(results) == 1  # поставить пробуем один раз


def test_disk_clear_respects_frozen_and_verify(monkeypatch):
    import webapp.control
    import webapp.tasks

    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    monkeypatch.setattr(webapp.tasks.tm, "_frozen", "Идёт обновление программы")
    r_frozen = client.post("/api/disk/clear").json()
    assert r_frozen["ok"] is False and "обновление" in r_frozen["msg"]

    monkeypatch.setattr(webapp.tasks.tm, "_frozen", None)
    monkeypatch.setattr(webapp.control, "verify_running", lambda: True)
    r_busy = client.post("/api/unlim/clear").json()
    assert r_busy["ok"] is False and "проверка" in r_busy["msg"].lower()


def test_guide_serves_svg_and_updated_scheme(tmp_path, monkeypatch):
    import webapp.guide as guide_mod

    (tmp_path / "docs" / "images").mkdir(parents=True)
    (tmp_path / "docs" / "images" / "ny-banner.svg").write_text("<svg/>", encoding="utf-8")
    (tmp_path / "INSTRUCTION_GET_TOKEN.md").write_text("```mermaid\ngraph LR\nA-->B\n```\n", encoding="utf-8")
    monkeypatch.setattr(webapp.paths, "PROJECT", tmp_path)
    monkeypatch.setattr(guide_mod, "_guide_cache", {"key": None, "html": None})

    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    r_guide = client.get("/guide")
    assert r_guide.status_code == 200 and "Сохранить мои файлы" in r_guide.text
    r_svg = client.get("/docs/images/ny-banner.svg")
    assert r_svg.status_code == 200 and "image/svg+xml" in r_svg.headers["content-type"]
