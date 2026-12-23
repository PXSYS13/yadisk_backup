"""Файлы человека и база остаются верными, когда что-то пошло не так: файл занят, сортировку
оборвали, свет погас, скачивание запустили в двух окнах."""

import errno
import io
import json
import os
import sqlite3
import sys
import time

import pytest

import main as cli
import organize
import storage_fetch
import verify
import webapp.rescue
from storage_fetch import fetch_to_file
from utils import EXIT_OUTAGE, IS_WINDOWS, file_lock, path_key, to_long_path


def _put(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _sort(monkeypatch, root):
    monkeypatch.setattr(sys, "argv", ["organize.py", "--input", str(root), "--action", "move"])
    return organize.main()


def _db(tmp_path, files):
    """state.db рядом с программой: {путь на Диске: Path на компьютере}."""
    conn = sqlite3.connect(tmp_path / "state.db")
    conn.execute("CREATE TABLE files (remote_path TEXT PRIMARY KEY, local_path TEXT)")
    conn.executemany("INSERT INTO files VALUES (?, ?)", [(k, str(v)) for k, v in files.items()])
    conn.commit()
    conn.close()


def _places(tmp_path):
    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        return dict(conn.execute("SELECT remote_path, local_path FROM files"))
    finally:
        conn.close()


# ── Сортировка ──


def test_open_file_does_not_stop_sorting(tmp_path, monkeypatch, capsys):
    root = tmp_path / "backup"
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        _put(root / "Папка" / name, name.encode())
    real = organize.move_file

    def move(src, dst):
        if src.endswith("b.pdf"):
            e = PermissionError(errno.EACCES, "файл открыт в другой программе")
            e.winerror = 32  # ERROR_SHARING_VIOLATION
            raise e
        real(src, dst)

    monkeypatch.setattr(organize, "move_file", move)
    _sort(monkeypatch, root)
    assert sorted(p.name for p in (root / "Документы").iterdir()) == ["a.pdf", "c.pdf"]
    assert (root / "Папка" / "b.pdf").read_bytes() == b"b.pdf"
    assert "local_disk |" not in capsys.readouterr().out


def test_stopped_sorting_still_tells_the_database_where_files_went(tmp_path, monkeypatch):
    """«Остановить» и отключение света обрывают перенос между файлами: база узнаёт о них из журнала."""
    root = tmp_path / "backup"
    files = {f"disk:/П/{n}.pdf": _put(root / "П" / f"{n}.pdf", n.encode()) for n in "abc"}
    _db(tmp_path, files)
    real, moved = organize.move_file, []

    def move(src, dst):
        if len(moved) == 2:
            raise KeyboardInterrupt
        real(src, dst)
        moved.append(dst)

    monkeypatch.setattr(organize, "move_file", move)
    with pytest.raises(KeyboardInterrupt):
        _sort(monkeypatch, root)
    for remote, local in _places(tmp_path).items():
        assert os.path.isfile(local), remote  # каждая запись ведёт к файлу
    assert not (tmp_path / organize.MOVES_FILE).exists()


def test_moves_are_written_down_before_the_first_file_moves(tmp_path, monkeypatch):
    """Процесс убили посреди пачки (Диспетчер задач, свет): следующий запуск дописывает базу."""
    root = tmp_path / "backup"
    files = {f"disk:/П/{n}.pdf": _put(root / "П" / f"{n}.pdf", n.encode()) for n in "ab"}
    _db(tmp_path, files)
    real = organize.move_file

    def move(src, dst):
        journal = (tmp_path / organize.MOVES_FILE).read_text(encoding="utf-8").splitlines()
        assert sorted(os.path.basename(json.loads(x)[0]) for x in journal) == ["a.pdf", "b.pdf"]
        real(src, dst)

    monkeypatch.setattr(organize, "move_file", move)
    monkeypatch.setattr(organize, "_flush_moved_pairs", lambda *a: 0)  # до записи в базу не дошло
    monkeypatch.setattr(organize, "_write_moves", _only_first(organize._write_moves))
    _sort(monkeypatch, root)
    assert not any(os.path.exists(p) for p in _places(tmp_path).values())
    monkeypatch.undo()
    assert organize.replay_moves(tmp_path) == []
    assert all(os.path.isfile(p) for p in _places(tmp_path).values())


def _only_first(write):
    calls = []

    def once(moves, **kw):
        calls.append(moves)
        if len(calls) == 1:
            write(moves, **kw)
    return once


def test_folder_above_the_backup_keeps_service_folders(tmp_path, monkeypatch):
    """Для сортировки выбрали папку уровнем выше: превью, ссылки и отложенные копии остаются на месте."""
    root = tmp_path / "Диск"
    kept = [_put(root / "Бэкап" / d / "a.jpg", d.encode()) for d in ("_превью", "_ссылки", "_заменённые")]
    _put(root / "Бэкап" / "Отчёты" / "b.pdf")
    _sort(monkeypatch, root)
    assert all(p.is_file() for p in kept)
    assert (root / "Документы" / "b.pdf").is_file()


# ── Скачивание ──


class _Answer:
    status_code = 200

    def __init__(self, data):
        self.headers = {"Content-Length": str(len(data)), "Content-Type": "application/octet-stream"}
        self._data = io.BytesIO(data)

    def raise_for_status(self):
        pass

    def iter_content(self, n):
        return iter(lambda: self._data.read(n), b"")

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class _Session:
    def __init__(self, data):
        self._data = data

    def get(self, *a, **kw):
        return _Answer(self._data)


@pytest.mark.parametrize("code, fails", [(errno.ENOSPC, True), (errno.EIO, True), (errno.EINVAL, False)])
def test_file_is_saved_only_after_the_disk_has_it(tmp_path, monkeypatch, code, fails):
    synced = []

    def fsync(fd):
        synced.append(fd)
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(storage_fetch.os, "fsync", fsync)
    tmp = str(tmp_path / "a.part")
    written, _host, failure = fetch_to_file(_Session(b"data"), "https://downloader.disk.yandex.ru/x", tmp,
                                            expected_size=4)
    assert synced
    if fails:
        assert failure is not None and failure.kind == "local_disk"
    else:  # сетевая папка сбрасывать не умеет: файлу это не мешает
        assert failure is None and written == 4


def test_second_window_does_not_download_the_same_queue(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "DB_FILE", tmp_path / "state.db")
    runs = []
    cmd = cli._one_at_a_time(lambda cfg, args: runs.append(1) or 0)
    with file_lock(f"{cli.DB_FILE}-lock") as ours:
        assert ours
        assert cmd({}, None) == EXIT_OUTAGE
    assert runs == [] and "другое окно" in capsys.readouterr().out
    assert cmd({}, None) == 0 and runs == [1]  # окно закрыли — замок снят


def test_rescue_does_not_blame_yandex_for_the_second_window(monkeypatch):
    rescue = webapp.rescue.Rescue()
    monkeypatch.setattr(rescue, "_task_lines", lambda slot: ["already_running | Файлы с Диска уже скачивает…"])
    waits = []
    monkeypatch.setattr(rescue, "_wait_round", lambda *a, **kw: waits.append(kw) or True)
    rescue._after_exit(rescue.branches["disk"], EXIT_OUTAGE, (webapp.paths.DB_FILE, "files", "remote_path"))
    assert [(w["outage"], w["reason"]) for w in waits] == [(False, webapp.rescue.OTHER_WINDOW)]


def test_empty_download_dir_means_the_default_folder(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("DOWNLOAD_DIR=\n", encoding="utf-8")
    monkeypatch.setenv("YA_DISK_TOKEN", "t")
    monkeypatch.setenv("DOWNLOAD_DIR", "")
    assert cli.load_config()["download_dir"] == str(cli.PROJECT_DIR / "downloads") != "downloads"


@pytest.mark.skipif(not IS_WINDOWS, reason="предел длины пути есть только в Windows")
def test_emoji_count_twice_in_the_length_of_a_path(tmp_path):
    base = str(tmp_path)
    name = "\U0001f384" * 70  # 70 знаков для Python, 140 для Windows
    path = os.path.join(base, "п" * max(1, 236 - len(base) - 72), name)
    assert len(path) < 240 < len(path) + 70
    assert to_long_path(path).startswith("\\\\?\\")


# ── Проверка скачанных файлов ──


def test_stopped_check_keeps_what_it_has_already_read(tmp_path, monkeypatch):
    """Проверка сотен гигабайт идёт часами: после «Остановить» прочитанное второй раз не читается."""
    items = [verify.Item(f"disk:/{n}", str(_put(tmp_path / n, n.encode())), 1, "0" * 32) for n in "abc"]
    saved = []
    monkeypatch.setattr(verify, "CACHE_SAVE_EVERY_SEC", 0.0)
    real, read = verify._md5, []

    def md5(path, tick):
        if len(read) == 2:
            raise KeyboardInterrupt
        read.append(path)
        real(path, tick)
        return "0" * 32

    monkeypatch.setattr(verify, "_md5", md5)
    with pytest.raises(KeyboardInterrupt):
        verify.check_files(items, cache={}, save_cache=lambda rows: saved.extend(r[0] for r in rows))
    assert saved == [path_key(p) for p in read] and len(read) == 2


def test_check_removes_only_our_abandoned_parts(tmp_path, monkeypatch, capsys):
    good = _put(tmp_path / "a.jpg")
    old, fresh = (_put(tmp_path / f".yadisk-{c * 16}.part", b"123") for c in "ab")
    foreign = _put(tmp_path / "фильм.mkv.part")
    week_ago = time.time() - 7 * 86_400
    for p in (old, foreign):
        os.utime(p, (week_ago, week_ago))
    real = verify.is_stale_part
    # Дату смены атрибутов (ctime) файлу не подделать: брошенным его называет сам тест
    monkeypatch.setattr(verify, "is_stale_part", lambda e: e.name == old.name or (e.name == foreign.name and real(e)))
    verify.run_check([verify.Item("disk:/a.jpg", str(good), 1, None)], lambda problems: None)
    assert not old.exists() and fresh.exists() and foreign.exists()
    assert "Убраны временные файлы" in capsys.readouterr().out
