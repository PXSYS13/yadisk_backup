"""Тесты не трогают настоящие файлы человека (базы, .env и cookies.json в корне проекта) и не ходят в интернет."""

import os
import socket
import sqlite3
import sys
from pathlib import Path

import pytest
from conftest import ROOT, _dialed, _guard, owner_file


def test_guard_stops_access_to_owner_files(_owner_files_guard, tmp_path):
    # Базы с таким именем нет: если сторож сломается, эта проверка ничего не испортит
    db = ROOT / "guard_check.db"
    for touch in (
        lambda: sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True),
        lambda: open(ROOT / ".env", encoding="utf-8"),
        lambda: open(ROOT / "cookies.json", encoding="utf-8"),
        lambda: os.remove(db),
        lambda: os.replace(tmp_path / "нет.db", db),
    ):
        with pytest.raises(RuntimeError, match="настоящему файлу"):
            touch()
    assert _owner_files_guard == [db.name, ".env", "cookies.json", db.name, db.name]
    _owner_files_guard.clear()
    # Временные базы и файлы самого проекта сторож не трогает
    sqlite3.connect(tmp_path / "state.db").close()
    assert (ROOT / "supporters.json").read_text(encoding="utf-8")


def test_guard_tells_folders_apart_when_names_are_relative(_owner_files_guard, tmp_path, monkeypatch):
    """rmtree в Linux и macOS удаляет по имени внутри открытой папки: из временной можно, из корня проекта — нет."""
    monkeypatch.setattr(os, "fstat", lambda fd: os.stat(tmp_path))
    _guard("os.remove", ("guard_check.db", 7))
    _guard("os.rename", ("guard_check.db", "guard_check2.db", 7, 7))
    monkeypatch.setattr(os, "fstat", lambda fd: os.stat(ROOT))
    for event, args in (("os.remove", ("guard_check.db", 7)), ("os.rename", ("нет", "guard_check.db", 7, 7))):
        with pytest.raises(RuntimeError, match="настоящему файлу"):
            _guard(event, args)
    assert _owner_files_guard == ["guard_check.db"] * 2
    _owner_files_guard.clear()


def test_guard_stops_requests_to_the_internet():
    """Один тест настоящим запросом проверял у Яндекса выдуманный ключ и, пока тот молчал, ломал соседний."""
    for host in ("cloud-api.yandex.net", "203.0.113.1"):
        with pytest.raises(RuntimeError, match="в интернет"):
            socket.create_connection((host, 443), timeout=1)
    assert _dialed == ["cloud-api.yandex.net", "203.0.113.1"]
    _dialed.clear()
    with socket.create_server(("127.0.0.1", 0)) as server:  # а свои серверы на этом компьютере можно
        socket.create_connection(server.getsockname(), timeout=5).close()


def test_no_module_keeps_a_path_to_owner_files():
    """У нового скрипта своя копия пути к базе — её тоже надо подменить в conftest.py."""
    left = [f"{name}.{attr}" for name, module in list(sys.modules.items())
            if str(getattr(module, "__file__", None) or "").startswith(str(ROOT))
            for attr, value in list(vars(module).items())
            if isinstance(value, (str, Path)) and owner_file(value)]
    assert left == []
