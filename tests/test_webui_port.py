"""Порт при запуске: 8000 держит чужая программа (в Linux — служба печати) или уже запущенная копия."""

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import utils
import webapp.config
import webapp.paths
import webapp.ports
import webui


class _StrictHTTPServer(HTTPServer):
    # Без SO_REUSEADDR: в Windows с ним два сокета могли бы делить один порт
    allow_reuse_address = False


class _Occupant:
    """Программа на 127.0.0.1:port, которая отвечает JSON по своим путям, а на остальные — 404."""

    def __init__(self, port: int, routes: dict[str, dict] | None = None):
        routes = routes or {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = routes.get(self.path)
                data = json.dumps(body if body is not None else {"detail": "Not Found"}).encode()
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.httpd = _StrictHTTPServer(("127.0.0.1", port), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _free_ports(count: int) -> int:
    """Порт P, у которого свободны и следующие: P … P+count-1."""
    for _ in range(50):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        if port + count > 65536:
            continue
        rest = [webapp.ports.bind_port(p) for p in range(port + 1, port + count)]
        for sock in rest:
            if sock is not None:
                sock.close()
        if None not in rest:
            return port
    pytest.skip(f"не нашлось {count} свободных портов подряд")


def _two_free_ports() -> int:
    return _free_ports(2)


def test_free_port_is_used_as_is():
    port = _two_free_ports()
    sock, chosen, running = webapp.ports.choose_port(port, 1)
    try:
        assert sock is not None and chosen == port and running is None
    finally:
        sock.close()


def test_foreign_program_on_port_moves_to_the_next_one():
    port = _two_free_ports()
    with _Occupant(port):  # как ghostscript-printer-app: на наши адреса отвечает 404
        sock, chosen, running = webapp.ports.choose_port(port, 5)
        try:
            assert sock is not None and chosen == port + 1 and running is None
        finally:
            sock.close()


def test_fixed_port_held_by_foreign_program_gives_up():
    port = _two_free_ports()
    with _Occupant(port):
        assert webapp.ports.choose_port(port, 1) == (None, port, None)


def test_running_copy_is_opened_instead_of_starting_a_second_one():
    port = _two_free_ports()
    # Та же папка — те же базы: вторую копию не запускаем, открываем первую
    hello = {"app": webapp.ports.APP_ID, "version": "2.7.3", "folder": str(webapp.paths.PROJECT)}
    with _Occupant(port, {"/api/hello": hello}):
        sock, chosen, running = webapp.ports.choose_port(port, 5)
    assert sock is None and chosen == port and running["folder"] == str(webapp.paths.PROJECT)


def test_running_copy_on_a_later_port_is_opened_too():
    """Два аккаунта в двух папках: одна копия на 8000, другая на 8001. Первую закрыли, вторую запустили
    ещё раз — открыть её страницу. Раньше она занимала освободившийся 8000 и сама продолжала скачивание
    рядом с уже идущим: воркеры двух копий писали в один временный файл, и фотографии портились."""
    port = _two_free_ports()
    hello = {"app": webapp.ports.APP_ID, "version": "3.6.1", "folder": str(webapp.paths.PROJECT)}
    with _Occupant(port + 1, {"/api/hello": hello}):
        sock, chosen, running = webapp.ports.choose_port(port, 5)
    assert sock is None and chosen == port + 1 and running["folder"] == str(webapp.paths.PROJECT)
    free = webapp.ports.bind_port(port)  # свободный порт, который присмотрели, отпущен
    assert free is not None
    free.close()


def test_other_account_on_a_later_port_does_not_get_in_the_way():
    port = _two_free_ports()
    hello = {"app": webapp.ports.APP_ID, "version": "3.6.1", "folder": "/home/user/yadisk_backup_wife"}
    with _Occupant(port + 1, {"/api/hello": hello}):
        sock, chosen, running = webapp.ports.choose_port(port, 5)
    try:
        assert sock is not None and chosen == port and running is None
    finally:
        sock.close()


def test_silent_programs_on_later_ports_do_not_slow_the_start(monkeypatch):
    """Порты после свободного спрашиваем все сразу: три молчащие программы — одно ожидание, а не три."""
    monkeypatch.setattr(webapp.ports, "HELLO_TIMEOUT_SEC", 1.0)
    port = _free_ports(4)
    silent = []
    try:
        for p in range(port + 1, port + 4):
            s = socket.socket()
            silent.append(s)
            s.bind(("127.0.0.1", p))
            s.listen()  # соединение примет, но не ответит
        started = time.monotonic()
        sock, chosen, running = webapp.ports.choose_port(port, 4)
        spent = time.monotonic() - started
        sock.close()
    finally:
        for s in silent:
            s.close()
    assert chosen == port and running is None
    assert spent < 2.5


def test_chosen_port_listens_at_once():
    """Программу запустили дважды подряд. Первая копия порт уже заняла, но ещё готовится: вторая должна
    подключиться и дождаться её, а не принять за чужую программу и работать рядом над теми же базами."""
    port = _two_free_ports()
    sock, _chosen, _running = webapp.ports.choose_port(port, 1)
    try:
        socket.create_connection(("127.0.0.1", port), timeout=5).close()
    finally:
        sock.close()


def test_copy_from_another_folder_runs_next_to_it():
    """Свой аккаунт и аккаунт жены — две папки программы: вторая работает рядом, на следующем порту."""
    port = _two_free_ports()
    hello = {"app": webapp.ports.APP_ID, "version": "2.7.3", "folder": "/home/user/yadisk_backup_wife"}
    with _Occupant(port, {"/api/hello": hello}):
        sock, chosen, running = webapp.ports.choose_port(port, 5)
        try:
            assert sock is not None and chosen == port + 1 and running is None
            assert webapp.ports.other_copy_on(port)["folder"] == "/home/user/yadisk_backup_wife"
        finally:
            sock.close()


def test_same_folder_compares_paths_not_strings():
    project = str(webapp.paths.PROJECT)
    assert webapp.ports.same_folder({"folder": project})
    assert webapp.ports.same_folder({"folder": project + "/"})
    assert not webapp.ports.same_folder({"folder": project + "_wife"})
    # До 2.6.1 папку не сообщали — считаем той же: лучше не запуститься, чем делить базы
    assert webapp.ports.same_folder({"app": webapp.ports.APP_ID})
    assert webapp.ports.same_folder(None)


def test_copy_of_an_old_version_is_recognized_by_status():
    port = _two_free_ports()
    with _Occupant(port, {"/api/status": {"tasks": {}, "pipeline": {}}}):  # до 2.6.1 нет /api/hello
        sock, chosen, running = webapp.ports.choose_port(port, 5)
    assert sock is None and chosen == port and running == {"app": webapp.ports.APP_ID}


def test_old_version_from_another_folder_runs_next_to_it():
    """Старая копия (до 2.6.1) качает первый аккаунт на первый диск, новая распакована в другую папку.

    Раньше новая считала старую «собой», открывала её в браузере и закрывалась: человек вписывал
    ключ второго аккаунта и второй диск в старую копию, и её недокачанные файлы первого аккаунта
    уезжали на второй диск. Папку старые версии не сообщают, но папку для скачивания — да.
    """
    port = _two_free_ports()
    status = {"tasks": {}, "config": {"download_dir": "D:\\Яндекс первый аккаунт"}}
    with _Occupant(port, {"/api/status": status}):
        sock, chosen, running = webapp.ports.choose_port(port, 5)
        try:
            assert sock is not None and chosen == port + 1 and running is None
            assert webapp.ports.other_copy_on(port)["download_dir"] == "D:\\Яндекс первый аккаунт"
        finally:
            sock.close()


def test_old_version_with_our_download_folder_is_this_copy():
    """Старую копию обновили поверх, не закрыв: тот же .env — та же папка для скачивания, те же базы."""
    port = _two_free_ports()
    ours = webapp.config.get_config()["download_dir"]
    with _Occupant(port, {"/api/status": {"tasks": {}, "config": {"download_dir": ours + "/"}}}):
        sock, chosen, running = webapp.ports.choose_port(port, 5)
    assert sock is None and chosen == port and running["download_dir"] == ours + "/"


def test_same_folder_of_an_old_version_follows_its_download_folder():
    ours = webapp.config.get_config()["download_dir"]
    assert webapp.ports.same_folder({"app": webapp.ports.APP_ID, "download_dir": ours})
    assert not webapp.ports.same_folder({"app": webapp.ports.APP_ID, "download_dir": ours + "_wife"})
    # Папка из /api/hello важнее: её сообщают версии с 2.6.1
    assert webapp.ports.same_folder({"folder": str(webapp.paths.PROJECT), "download_dir": ours + "_wife"})


def test_old_neighbour_is_named_by_its_download_folder(monkeypatch):
    """В окне не должно быть «None» вместо папки соседней копии."""
    monkeypatch.setattr(webapp.ports, "_our_copy_on",
                        lambda port: {"app": webapp.ports.APP_ID, "download_dir": "D:\\Первый"})
    assert webapp.ports.neighbour_text(webapp.ports.other_copy_on(8000)) == "старая версия, качает в D:\\Первый"
    assert webapp.ports.neighbour_text({"folder": "/home/user/wife"}) == "/home/user/wife"


def test_old_copy_shown_instead_warns_about_another_folder(monkeypatch, capsys):
    monkeypatch.setenv("YADISK_NO_BROWSER", "1")
    webapp.ports.show_running_copy(8000, {"app": webapp.ports.APP_ID})
    out = capsys.readouterr().out
    assert "старая версия" in out and "из другой папки" in out


def test_other_app_with_hello_is_not_mistaken_for_us():
    port = _two_free_ports()
    with _Occupant(port, {"/api/hello": {"app": "something-else"}}):
        sock, chosen, running = webapp.ports.choose_port(port, 5)
        try:
            assert chosen == port + 1 and running is None
        finally:
            sock.close()


def test_listener_only_on_ipv6_localhost_is_skipped():
    port = _two_free_ports()
    try:
        v6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        v6.bind(("::1", port))
    except OSError:
        pytest.skip("IPv6 недоступен")
    v6.listen()
    try:
        sock, chosen, running = webapp.ports.choose_port(port, 5)
        try:
            assert chosen == port + 1 and running is None
        finally:
            sock.close()
    finally:
        v6.close()


def test_hello_names_the_app():
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    data = client.get("/api/hello").json()
    assert data["app"] == webapp.ports.APP_ID and data["version"] == utils.APP_VERSION and data["folder"]


def test_moved_port_is_trusted_by_the_csrf_guard(monkeypatch):
    for name in ("PORT", "_ALLOWED_ORIGINS", "_ALLOWED_HOSTS"):
        monkeypatch.setattr(webapp.ports, name, getattr(webapp.ports, name))  # вернуть после теста
    webapp.ports.use_port(8001)
    assert TestClient(webui.app, headers={"Host": "127.0.0.1:8001"}).get("/api/hello").status_code == 200
    assert TestClient(webui.app, headers={"Host": "127.0.0.1:8000"}).get("/api/hello").status_code == 403
    client = TestClient(webui.app, headers={"Host": "127.0.0.1:8001", "Origin": "http://127.0.0.1:8001"})
    assert client.post("/api/settings", json={}).status_code == 200


@pytest.mark.parametrize("value, port", [("8016", 8016), ("abc", None), ("80", None), ("99999", None), ("", None)])
def test_only_a_valid_yadisk_port_is_fixed(monkeypatch, value, port):
    # Ошибочный YADISK_PORT: программа берёт 8000 и может уйти с него, если он занят
    monkeypatch.setenv("YADISK_PORT", value)
    assert webapp.ports._env_port() == port
