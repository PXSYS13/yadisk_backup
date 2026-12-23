"""Кнопка «Остановить» прерывает и ожидание ответа Яндекса; имена папок и сетевые диски на Windows."""

from __future__ import annotations

import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from uploader import engine as eng, utils as up_utils
from uploader.state import UploadState
from uploader.stoppable_http import make_stoppable
from uploader.utils import CancelledError
from utils import IS_WINDOWS

BODY = b"0123456789abcdef" * 65536  # 1 МБ: ответ приходит многими частями


@pytest.fixture
def server():
    """Локальный сервер: /ok отвечает сразу, /slow молчит, пока тест не закончится."""
    release = threading.Event()
    ports: list[int] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            ports.append(self.client_address[1])
            if self.path == "/slow":
                release.wait(30)
            self.send_response(200)
            self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            try:
                self.wfile.write(BODY)
            except OSError:
                pass  # тот, кто ждал, уже ушёл

        def do_PUT(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.do_GET()

        def log_message(self, *_args) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", ports
    release.set()
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize("method", ["GET", "PUT"])
def test_stop_interrupts_waiting_for_an_answer(server, method) -> None:
    url, _ports = server
    stop = threading.Event()
    with make_stoppable(requests.Session(), stop) as s:
        threading.Timer(0.2, stop.set).start()
        started = time.monotonic()
        with pytest.raises(CancelledError):
            s.request(method, f"{url}/slow", data=b"x" * 1000 if method == "PUT" else None, timeout=(5, 30))
        assert time.monotonic() - started < 5
        stop.clear()
        assert s.get(f"{url}/ok", timeout=(5, 30)).content == BODY  # сессия после этого рабочая


def test_ordinary_requests_work_as_before(server) -> None:
    url, ports = server
    with make_stoppable(requests.Session(), threading.Event()) as s:
        for _ in range(3):
            assert s.get(f"{url}/ok", timeout=(5, 30)).content == BODY
        assert len(set(ports)) == 1  # соединение переиспользуется
        with pytest.raises(requests.ReadTimeout):  # и срок ожидания, заданный запросом, действует
            s.get(f"{url}/slow", timeout=(5, 0.7))
    with make_stoppable(requests.Session(), None) as s:
        assert s.get(f"{url}/ok", timeout=(5, 30)).content == BODY


def test_every_session_of_the_uploader_is_stoppable() -> None:
    from uploader.stoppable_http import _StoppableAdapter
    from uploader.transport_web import SessionContext, WebModelsTransport

    root = requests.Session()
    root.yadisk_seed_cookies = {"Session_id": "x"}  # type: ignore[attr-defined]
    root.yadisk_base = "https://disk.yandex.ru"  # type: ignore[attr-defined]
    ctx = SessionContext(root, "sk", "1", owns_session=True, stop=threading.Event())
    transport = WebModelsTransport(ctx)
    try:
        for session in (ctx.thread_session(), transport._get_put_session()):
            assert isinstance(session.get_adapter("https://disk.yandex.ru"), _StoppableAdapter)
    finally:
        transport.close()
        ctx.close()


def test_network_folder_mapped_as_a_drive_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    targets = {"z:\\": "\\\\nas\\photo", "z:\\фото": "\\\\nas\\photo\\Фото", "c:\\": "C:\\",
               "c:\\link": "\\\\evil\\share"}
    monkeypatch.setattr(up_utils.os.path, "realpath", lambda p, **_kw: targets[p.lower()])
    monkeypatch.setattr(up_utils, "path_key", lambda p: p.lower())
    assert up_utils._is_on_mapped_drive("Z:\\Фото", "\\\\nas\\photo\\Фото")
    assert not up_utils._is_on_mapped_drive("Z:\\Фото", "\\\\nas\\photo2\\Фото")
    assert not up_utils._is_on_mapped_drive("C:\\link", "\\\\evil\\share")  # ссылка с обычного диска на сервер
    assert not up_utils._is_on_mapped_drive("\\\\nas\\photo", "\\\\nas\\photo")


@pytest.mark.skipif(not IS_WINDOWS, reason="только Windows обрезает пробел и точку в конце имени")
def test_folder_name_with_a_trailing_space_is_read(tmp_path: Path) -> None:
    root = "\\\\?\\" + os.path.join(str(tmp_path), "src")
    for folder in ("Отпуск ", "Дача."):
        os.makedirs(os.path.join(root, folder))
        with open(os.path.join(root, folder, "a.jpg"), "wb") as f:
            f.write(b"\xff\xd8\xff\xe0" + folder.encode("utf-8") * 20)
    state = UploadState(tmp_path / "q.db")
    scan = eng.scan_source_folder(str(tmp_path / "src"), state)
    assert (scan.photos, scan.unreadable_files, scan.unreadable_dirs) == (2, 0, 0)
    for row in state.list_files()[0]:
        full = os.path.join(str(tmp_path / "src"), row["rel_path"])
        assert up_utils.compute_hashes_with_size(full)[2] == row["size"]
    # Папки надо убрать самим: обычные функции (и pytest) имени с пробелом на конце не найдут
    for folder in ("Отпуск ", "Дача."):
        os.remove(os.path.join(root, folder, "a.jpg"))
        os.rmdir(os.path.join(root, folder))
