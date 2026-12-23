"""«Выбрать папку»: системное окно, когда его нельзя открыть и что делать с целым диском."""

import os

import pytest
from fastapi.testclient import TestClient

import webapp.config
import webapp.control
import webapp.rescue
import webui


@pytest.fixture()
def client():
    return TestClient(webui.app, base_url="http://127.0.0.1:8000")


def _dialog(monkeypatch, answer):
    calls = []

    def pick(initial_dir="", title=""):
        calls.append((initial_dir, title))
        return answer

    monkeypatch.setattr(webapp.control, "pick_folder_dialog", pick)
    return calls


def test_chosen_folder_comes_back_unsaved(client, monkeypatch, tmp_path):
    """Окно только возвращает путь: сохраняет его форма, той же проверкой, что и набранный руками."""
    now = tmp_path / "сейчас"
    now.mkdir()
    assert client.post("/api/config/download_dir", json={"download_dir": str(now)}).status_code == 200
    calls = _dialog(monkeypatch, {"ok": True, "picked": True, "path": str(tmp_path / "Бэкап") + os.sep})
    r = client.post("/api/config/pick_dir").json()
    assert r == {"ok": True, "picked": True, "whole_drive": False, "path": str(tmp_path / "Бэкап")}
    assert calls == [(str(now), "Папка для файлов с Яндекс.Диска")]  # окно открывается на нынешней папке
    assert client.get("/api/status").json()["config"]["download_dir"] == str(now)


def test_whole_drive_becomes_a_folder_on_it(client, monkeypatch):
    """Выбрали внешний диск целиком: в его корень файлы класть нельзя — заводим на нём папку."""
    root = os.path.abspath(os.sep)
    _dialog(monkeypatch, {"ok": True, "picked": True, "path": root})
    r = client.post("/api/config/pick_dir").json()
    assert r["whole_drive"] and r["path"] == os.path.join(root, "Яндекс Диск")


def test_closed_and_broken_dialog(client, monkeypatch):
    _dialog(monkeypatch, {"ok": True, "picked": False, "path": ""})
    assert client.post("/api/config/pick_dir").json() == {"ok": True, "picked": False}
    _dialog(monkeypatch, {"ok": False, "picked": False, "path": "", "error": "нет экрана"})
    r = client.post("/api/config/pick_dir")
    assert r.status_code == 503 and "вручную" in r.json()["detail"] and "нет экрана" not in r.json()["detail"]


def test_second_dialog_and_running_download_are_refused(client, monkeypatch):
    calls = _dialog(monkeypatch, {"ok": True, "picked": False, "path": ""})
    with webapp.control._pick_lock:
        r = client.post("/api/config/pick_dir")
    assert r.status_code == 409 and "уже открыто" in r.json()["detail"]
    monkeypatch.setattr(webapp.rescue.rescue, "is_running", lambda: True)
    r = client.post("/api/config/pick_dir")
    assert r.status_code == 409 and "остановите скачивание" in r.json()["detail"]
    assert calls == []
