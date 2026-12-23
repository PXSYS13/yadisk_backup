"""«Следить с телефона»: выключено по умолчанию, без ключа — ничего, с ключом — только ход скачивания."""

import http.client
import json
import socket
import time

import pytest
from fastapi.testclient import TestClient

import webapp.config
import webapp.demo
import webapp.logs
import webapp.paths
import webapp.phone
import webui

GB = 1024**3


@pytest.fixture()
def client(monkeypatch):
    """Программа на свободном порту; страница телефона после теста закрывается."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        monkeypatch.setattr(webapp.phone, "FIRST_PORT", s.getsockname()[1])
    monkeypatch.setattr(webapp.phone, "lan_addresses", lambda: ["192.168.1.5", "10.8.0.2"])
    monkeypatch.setattr(webapp.phone, "_collect", lambda: {"tone": "ok", "percent": 7})
    yield TestClient(webui.app, base_url="http://127.0.0.1:8000")
    webapp.phone.page.stop()


def _ask(port: int, path: str, method: str = "GET"):
    """Запрос с «телефона»: (код, заголовки, тело)."""
    for _ in range(50):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path)
            r = conn.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        except ConnectionRefusedError:
            time.sleep(0.05)
        finally:
            conn.close()
    raise AssertionError("страница телефона не открылась")


def _on(client) -> tuple[int, str]:
    r = client.post("/api/phone", json={"enabled": True}).json()
    assert r["on"] and r["error"] == ""
    port, key = r["links"][0]["url"].removeprefix("http://192.168.1.5:").split("/p/")
    return int(port), key


def test_page_is_off_until_the_person_turns_it_on(client):
    r = client.get("/api/phone").json()
    assert r == {"on": False, "seen_at": None, "error": "", "links": []}
    webapp.phone.page.start()  # запуск программы ничего сам не включает
    assert client.get("/api/status").json()["phone"] == {"on": False, "seen_at": None}
    assert not webapp.paths.ENV_FILE.exists() or "BACKUP_PHONE" not in webapp.paths.ENV_FILE.read_text(encoding="utf-8")


def test_only_the_secret_link_opens(client):
    port, key = _on(client)
    assert len(key) >= 22
    status, headers, body = _ask(port, f"/p/{key}")
    html = body.decode("utf-8")
    assert status == 200 and "__NONCE__" not in html and "<h1" in html
    nonce = html.split('<script nonce="')[1].split('"')[0]
    csp = headers["content-security-policy"]
    assert f"script-src 'nonce-{nonce}'" in csp and "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert headers["cache-control"] == "no-store" and headers["referrer-policy"] == "no-referrer"
    assert "server" not in headers
    status, headers, body = _ask(port, f"/p/{key}/status")
    assert status == 200 and json.loads(body) == {"tone": "ok", "percent": 7}
    assert _ask(port, f"/p/{key}/icon.png")[2][:4] == b"\x89PNG"
    assert _ask(port, f"/p/{key}", "HEAD")[::2] == (200, b"")
    # Всё остальное неотличимо от пустого места: ни программы, ни подсказок
    for path in ("/", "/p/", f"/p/{key[:-1]}", f"/p/{key}x", f"/p/{key}/", f"/p/{key}/../../api/status", "/api/status",
                 "/api/hello", "/static/app.css", "/docs", "/openapi.json", "/p/%D0%BA%D0%BB%D1%8E%D1%87"):
        status, headers, body = _ask(port, path)
        assert (status, body) == (404, b""), path
    for method in ("POST", "PUT", "DELETE", "OPTIONS"):
        assert _ask(port, f"/p/{key}/status", method)[0] == 404, method


def test_switching_off_kills_the_link_for_good(client):
    port, key = _on(client)
    _ask(port, f"/p/{key}")
    assert client.post("/api/phone", json={"enabled": False}).json() == {
        "on": False, "seen_at": None, "error": "", "links": []}
    with pytest.raises(OSError), socket.create_connection(("127.0.0.1", port), timeout=1):
        pass
    assert key not in webapp.paths.ENV_FILE.read_text(encoding="utf-8")
    port, new_key = _on(client)
    assert new_key != key and _ask(port, f"/p/{key}")[0] == 404 and _ask(port, f"/p/{new_key}")[0] == 200


def test_link_survives_a_restart(client, monkeypatch):
    port, key = _on(client)
    webapp.phone.page.stop()  # программу закрыли, а не выключили страницу
    again = webapp.phone.PhonePage()
    monkeypatch.setattr(webapp.phone, "page", again)
    again.start()
    assert _ask(port, f"/p/{key}")[0] == 200
    assert client.get("/api/phone").json()["links"][0]["url"] == f"http://192.168.1.5:{port}/p/{key}"


def test_busy_ports(client, monkeypatch):
    first = webapp.phone.FIRST_PORT
    with socket.socket() as other:
        other.bind(("127.0.0.1", first))
        other.listen()
        assert _on(client)[0] != first
        client.post("/api/phone", json={"enabled": False})
        monkeypatch.setattr(webapp.phone, "PORT_TRIES", 1)
        webapp.config.env_set_verified("BACKUP_PHONE_PORT", "")
        r = client.post("/api/phone", json={"enabled": True}).json()
    assert not r["on"] and "свободного порта" in r["error"] and r["links"] == []


@pytest.mark.parametrize("key", ["abc", "../../etc", "ключ" * 6, "x" * 65, "a b" * 10])
def test_strange_key_in_env_does_not_open_the_page(client, key):
    webapp.config.env_set_verified("BACKUP_PHONE_KEY", key)
    webapp.phone.page.start()
    assert not webapp.phone.page.brief()["on"]


def test_secret_stays_in_settings_only(client, caplog):
    caplog.set_level("DEBUG")
    port, key = _on(client)
    _ask(port, f"/p/{key}")
    _ask(port, f"/p/{key}/status")
    assert key not in client.get("/api/status").text
    assert key not in json.dumps(webapp.logs.support_info(), ensure_ascii=False, default=str)
    assert key not in caplog.text


def test_first_visit_from_the_phone_is_noticed(client):
    port, key = _on(client)
    _ask(port, f"/p/{key}/status")
    assert client.get("/api/phone").json()["seen_at"] is None  # это не телефон, а сам компьютер
    webapp.phone.page.seen("192.168.1.77")
    assert time.time() - client.get("/api/status").json()["phone"]["seen_at"] < 5


def test_many_phones_share_one_calculation(client, monkeypatch):
    calls = []
    monkeypatch.setattr(webapp.phone, "_collect", lambda: calls.append(1) or {"tone": ""})
    port, key = _on(client)
    for _ in range(4):
        assert _ask(port, f"/p/{key}/status")[0] == 200
    assert len(calls) == 1


def test_failure_does_not_break_the_page(client, monkeypatch):
    def broken():
        raise RuntimeError("база занята")

    monkeypatch.setattr(webapp.phone, "_collect", broken)
    port, key = _on(client)
    assert _ask(port, f"/p/{key}/status")[::2] == (503, b"")
    assert _ask(port, f"/p/{key}")[0] == 200


@pytest.mark.parametrize(("address", "home"), [
    ("192.168.1.5", True), ("10.0.0.7", True), ("172.20.10.3", True), ("8.8.8.8", False), ("100.64.1.2", False),
    ("127.0.0.1", False), ("169.254.3.4", False), ("0.0.0.0", False), ("", False), ("::1", False),
])
def test_who_counts_as_home_network(address, home):
    assert webapp.phone._is_home(address) is home


def test_request_from_the_internet_gets_nothing():
    import asyncio

    sent = []

    async def go(ip):
        scope = {"type": "http", "method": "GET", "path": "/p/" + "k" * 22, "client": (ip, 5000)}
        await webapp.phone._App(webapp.phone.page, "k" * 22)(scope, None, lambda m: _keep(sent, m))

    async def _keep(box, message):
        box.append(message)

    asyncio.run(go("93.184.216.34"))
    assert sent[0]["status"] == 404 and sent[1]["body"] == b""


def test_likely_home_address_goes_first(monkeypatch):
    """VirtualBox, WSL и VPN тоже дают адреса, но телефон по ним компьютер не найдёт."""
    routes = {"192.168.0.1": "10.8.0.2", "192.168.1.1": "192.168.1.5"}

    class FakeSocket:
        def __init__(self, *a):
            self.to = ""

        def connect(self, address):
            self.to = address[0]
            if self.to == "10.0.0.1":
                raise OSError("сеть недоступна")

        def getsockname(self):
            return routes.get(self.to, "10.8.0.2"), 5000

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(webapp.phone, "IS_WINDOWS", True)
    monkeypatch.setattr(webapp.phone.socket, "socket", FakeSocket)
    monkeypatch.setattr(webapp.phone.socket, "getaddrinfo", lambda *a: [
        (0, 0, 0, "", (ip, 0)) for ip in ("192.168.56.1", "172.24.160.1", "192.168.1.5", "127.0.0.1", "169.254.7.7")])
    assert webapp.phone.lan_addresses() == ["192.168.1.5", "10.8.0.2", "192.168.56.1", "172.24.160.1"]


# ── Что написано на странице ──


def _status(state="running", source_state="downloading", sources=None, **rescue):
    src = {"enabled": True, "state": source_state, "eta_sec": 5400}
    return {"rescue": {"state": state, "running": state in ("running", "waiting"), "headline": "Файлы скачиваются",
                       "sources": sources or {"disk": src}, "summary": {
                           "selected_files": 1000, "downloaded_files": 996, "downloaded_bytes": 3 * GB,
                           "deferred_files": 3, "failed_files": 0, "left_files": 1}, **rescue}}


def test_view_while_downloading():
    v = webapp.phone.build_view(_status(recent={"window_sec": 300, "checked": 40, "done": 31}), {}, 0)
    assert (v["tone"], v["label"], v["title"]) == ("work", "Идёт скачивание", "Файлы скачиваются")
    assert v["text"] == "Осталось примерно 1 ч 30 мин." and v["percent"] == 99  # не 100, пока не готово всё
    assert v["rows"] == [
        {"name": "Скачано", "value": "996", "note": "3,0 ГБ, всего 1 000 файлов"},
        {"name": "За 5 мин", "value": "+31", "note": "скачано"},
        {"name": "В очереди", "value": "1", "note": "ждут своей очереди"},
        {"name": "Ждут Яндекса", "value": "3", "note": "программа повторит сама"},
    ]


def test_view_in_other_states():
    build = webapp.phone.build_view
    listing = build(_status(source_state="listing", sources={
        "disk": {"enabled": True, "state": "listing", "listing_found": 1500},
        "unlim": {"enabled": False, "state": "off", "listing_found": 9}}), {}, 0)
    assert listing["busy"] and listing["percent"] is None and listing["rows"][0]["value"] == "1\u00a0500"
    waiting = build(_status("waiting", next_retry_at=time.time()), {}, 0)
    assert waiting["tone"] == "wait" and waiting["text"].startswith("Следующая попытка в ")
    act = build(_status("needs_action", action={"id": "token", "title": "Нужен новый ключ"}), {}, 0)
    assert act["tone"] == "err" and act["title"] == "Нужен новый ключ" and "Подойдите к компьютеру" in act["text"]
    setup = build({"rescue": {"state": "idle", "action": {"id": "setup"}, "summary": {}}}, {}, 0)
    assert setup["title"] == "Программа ещё не настроена" and setup["rows"] == [] and setup["percent"] is None
    assert build({}, {}, 0)["label"] == "Скачивание не запущено"
    full = _status("done")
    full["rescue"]["summary"].update(downloaded_files=1000, deferred_files=0, left_files=0)
    assert build(full, {}, 0)["percent"] == 100
    low = build(_status(space={"short": True, "free": GB, "need": 5 * GB}), {}, 0)
    assert low["rows"][-1] == {"name": "Свободно на диске", "value": "1,0 ГБ", "note": "нужно ещё 5,0 ГБ"}


def test_view_shows_other_jobs_only_while_they_run():
    links = {"running": True, "items": [{"name": "Свадьба", "files": {"total": 400, "done": 100}},
                                        {"name": "Старая", "files": {"total": 0, "done": 0}}]}
    upload = {"running": True, "stats": {"media_files": 300, "uploaded": 100, "skipped_remote": 50}}
    v = webapp.phone.build_view({**_status(), "links": links}, upload, 0)
    assert v["jobs"] == [{"name": "Скачивание по ссылкам", "percent": 25, "note": "100 из 400 файлов"},
                         {"name": "Загрузка в Безлимит", "percent": 50, "note": "150 из 300 файлов"}]
    links["running"] = upload["running"] = False
    assert webapp.phone.build_view({**_status(), "links": links}, upload, 0)["jobs"] == []


@pytest.mark.parametrize("state", webapp.demo.DEMO_STATES)
def test_page_tells_nothing_private(monkeypatch, state):
    """Страницу увидит любой, кому попала ссылка: ни папки, ни логина, ни имён файлов на ней быть не может."""
    monkeypatch.setenv("YADISK_DEMO", "1")
    monkeypatch.setenv("DOWNLOAD_DIR", "Q:/Секретная папка")
    status = TestClient(webui.app, base_url="http://127.0.0.1:8000").get(f"/api/status?demo={state}").json()
    out = json.dumps(webapp.phone.build_view(status, {}, time.time()), ensure_ascii=False)
    names = [i["name"] for i in status["links"]["items"]]
    current = [str(s.get("current") or "") for s in status["rescue"]["sources"].values()]
    events = [e["text"] for e in status["rescue"]["events"]]
    private = [n for n in ["Секретная", "Q:", status["token"].get("login"), *names, *current, *events] if n]
    assert [p for p in private if p in out] == []
    assert not set("\\") & set(out.replace("\\u00a0", ""))
