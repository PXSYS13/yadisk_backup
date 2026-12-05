"""Тесты функции «Забыть файл» / «Вернуть в очередь» и автоочистки пропавших failed-строк."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main as disk_cli
import state as disk_state
import unlim_common as uc
import unlim_download as ud
import webapp.control
import webapp.file_list
import webapp.folders
import webapp.paths
import webapp.queue_db
import webapp.rescue_view
import webapp.tasks
import webui


@pytest.fixture
def client():
    return TestClient(webui.app, headers={"Host": "localhost:8000"})


def _seed_disk_stuck(db_path):
    """Сценарий пользователя: 2 скачанных файла + 1 упавший PathNotFound + 1 отложенный."""
    with disk_state.State(str(db_path)) as st:
        c = st._conn()
        c.executemany(
            "INSERT INTO files (remote_path, size, md5, status, local_path, error, downloaded_at, storage_host) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("disk:/Фото/1.jpg", 1000, "a" * 32, "downloaded", "D:\\B\\Фото\\1.jpg", None, "2026-12-01T10:00:00", None),
                ("disk:/tools/DrWeb_04_024/ok.txt", 500, "b" * 32, "skipped", "D:\\B\\tools\\DrWeb_04_024\\ok.txt", None, "2026-12-01T10:01:00", None),
                ("disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe", 1_800_000, "c" * 32, "failed",
                 "D:\\B\\tools\\DrWeb_04_024\\YandexDisk30Setup.exe", "PathNotFound: Resource not found", None, None),
                ("disk:/Видео/wait.mp4", 5_000_000, "d" * 32, "pending", None,
                 "storage_down | host silent", None, "s1klg.storage.yandex.net"),
                ("disk:/Архивы/skip.zip", 2000, "e" * 32, "skipped", None,
                 disk_state.CATEGORY_SKIP_MARKER, None, None),
            ],
        )


def _seed_unlim_stuck(db_path):
    c = uc.connect_unlim_db(str(db_path))
    c.executescript(uc.UNLIM_SCHEMA)
    c.executemany(
        "INSERT INTO unlim_files (file_id, name, size, md5, status, local_path, error, attempts, storage_host) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("/photounlim/ok.jpg", "ok.jpg", 1000, "a" * 32, "downloaded", "D:\\B\\_unlim\\ok.jpg", None, 0, None),
            ("/photounlim/gone.jpg", "gone.jpg", 2000, "b" * 32, "failed", None, "gone | HTTP 404", 3, None),
            ("/photounlim/bad.heic", "bad.heic", 3000, "c" * 32, "failed", None, "bad_file | MD5 mismatch", 3, None),
            ("/photounlim/wait.mov", "wait.mov", 4000, "d" * 32, "pending", None,
             "storage_down | silent", 0, "s2klg.storage.yandex.net"),
            ("/photounlim/active.jpg", "active.jpg", 500, "e" * 32, "in_progress", None, None, 0, None),
        ],
    )
    c.commit()
    c.close()


def test_ignore_disk_file_reaches_100_percent_and_survives_rescan_and_filters():
    _seed_disk_stuck(webapp.paths.DB_FILE)

    # Убираем wait.mp4 в downloaded, чтобы остался ровно 1 проблемный файл (как на скринах пользователя)
    with disk_state.State(str(webapp.paths.DB_FILE)) as st:
        st.mark_downloaded("disk:/Видео/wait.mp4", "D:\\B\\Видео\\wait.mp4")

    before = webapp.queue_db.disk_db_stats()
    assert before["failed"] == 1
    assert before["user_skipped"] == 0

    n, blocked = webapp.queue_db.ignore_files(
        webapp.paths.DB_FILE, "files", "remote_path",
        file_paths=["disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe"],
    )
    assert (n, blocked) == (1, 0)

    # Счётчики Главной, Папок и Списка файлов сходятся до одного файла и дают 100%
    stats = webapp.queue_db.disk_db_stats()
    assert stats["failed"] == 0
    assert stats["user_skipped"] == 1
    assert stats["user_skipped_bytes"] == 1_800_000
    assert stats["category_skipped"] == 2  # skip.zip + забытый exe
    assert stats["bytes_done"] == 1000 + 500 + 5_000_000
    assert stats["bytes_selected_total"] == stats["bytes_done"]

    rescue_st = {"running": False, "started_at": 100.0, "finished_at": 200.0, "state": "done",
                 "branches": {"disk": {"state": "done"}, "unlim": {"state": "off"}}}
    view = webapp.rescue_view.build_rescue_status(
        rescue_st, stats, webapp.queue_db.empty_db_stats(),
        {"ok": True}, {"ok": False}, {"download_dir": "D:\\B"},
    )
    assert view["summary"]["complete"] is True
    assert view["summary"]["failed_files"] == 0
    assert view["summary"]["downloaded_files"] == view["summary"]["selected_files"] == 3
    assert view["headline"] == "Готово! Все ваши файлы сохранены"

    # Папка /tools и подпапка DrWeb_04_024 тоже стали «скачаны целиком»
    fp = webapp.folders.folder_progress(webapp.paths.DB_FILE, "disk:/tools", use_cache=False)
    assert fp["folders"][0]["name"] == "DrWeb_04_024"
    assert fp["folders"][0]["complete"] is True
    assert fp["folders"][0]["failed"] == 0
    assert fp["folders"][0]["excluded"] == 1

    # Список файлов и экспорт
    fl = webapp.file_list.query_files("disk", status="excluded")
    assert fl["counts"]["failed"] == 0
    assert fl["counts"]["not_downloaded"] == 0
    assert fl["counts"]["downloaded"] == 3
    assert fl["counts"]["excluded"] == 2
    by_name = {it["name"]: it for it in fl["items"]}
    assert by_name["YandexDisk30Setup.exe"]["ignored"] is True
    assert by_name["YandexDisk30Setup.exe"]["state_label"] == "Забыт"
    assert by_name["skip.zip"]["ignored"] is False

    # Пересбор списка (даже с новым MD5), смена категорий/папок и retry-failed НЕ воскрешают забытый файл
    with disk_state.State(str(webapp.paths.DB_FILE)) as st:
        st.mark_pending_batch([("disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe", 1_900_000, "f" * 32)])
        # verify / dates / stale_previews не считают забытый файл скачанным
        dl_paths = {r["remote_path"] for r in st.get_all_downloaded()}
        assert "disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe" not in dl_paths

    assert webapp.queue_db.unskip_markers(webapp.paths.DB_FILE, "files", disk_state.SELECTION_MARKERS) == 1  # только skip.zip
    assert webapp.queue_db.reset_failed_disk_files() == 0
    assert webapp.queue_db.reset_transient_disk_failures() == 0
    webapp.queue_db.filter_to_folders(webapp.paths.DB_FILE, ["disk:/Фото"])
    webapp.queue_db.filter_to_categories(webapp.paths.DB_FILE, "files", "remote_path", ["photos"])

    con = sqlite3.connect(webapp.paths.DB_FILE)
    row = con.execute(
        "SELECT status, error, local_path FROM files WHERE remote_path=?",
        ("disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe",),
    ).fetchone()
    con.close()
    assert row == ("skipped", disk_state.USER_SKIP_MARKER, None)

    # «Вернуть в очередь» возвращает только забытый файл, не трогая остальные
    restored = webapp.queue_db.unignore_files(
        webapp.paths.DB_FILE, "files", "remote_path",
        file_paths=["disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe", "disk:/Фото/1.jpg"],
    )
    assert restored == 1
    assert webapp.queue_db.disk_db_stats()["user_skipped"] == 0
    assert webapp.queue_db.disk_db_stats()["pending"] >= 1


def test_ignore_unlim_modes_and_rescan_preservation(monkeypatch):
    _seed_unlim_stuck(webapp.paths.UNLIM_DB_FILE)

    # Нельзя затронуть downloaded и in_progress
    n_safe, _ = webapp.queue_db.ignore_files(
        webapp.paths.UNLIM_DB_FILE, "unlim_files", "file_id",
        file_paths=["/photounlim/ok.jpg", "/photounlim/active.jpg"],
    )
    assert n_safe == 0

    # mode='gone' забывает только gone.jpg, оставляя bad.heic
    probs_before = webapp.queue_db.list_problem_files(webapp.paths.UNLIM_DB_FILE, "unlim_files", "file_id", 50)
    assert probs_before["failed"] == 2 and probs_before["gone"] == 1

    n_gone, _ = webapp.queue_db.ignore_files(webapp.paths.UNLIM_DB_FILE, "unlim_files", "file_id", mode="gone")
    assert n_gone == 1

    # Повторный сбор mpfs/list не воскрешает забытый файл безлимита
    monkeypatch.setattr(ud, "DB_FILE", str(webapp.paths.UNLIM_DB_FILE))
    try:
        ud.save_listed_files([{"path": "/photounlim/gone.jpg", "name": "gone.jpg",
                               "meta": {"size": 2000, "md5": "9" * 32}}])
    finally:
        ud.close_db()

    # reset_failed_files возвращает только bad.heic, но не забытый gone.jpg
    assert uc.reset_failed_files(str(webapp.paths.UNLIM_DB_FILE)) == 1
    stats = webapp.queue_db.unlim_db_stats()
    assert stats["user_skipped"] == 1
    assert stats["failed"] == 0

    # unignore all_ignored возвращает gone.jpg
    assert webapp.queue_db.unignore_files(webapp.paths.UNLIM_DB_FILE, "unlim_files", "file_id", all_ignored=True) == 1
    assert webapp.queue_db.unlim_db_stats()["user_skipped"] == 0


def test_ignore_and_unignore_api_endpoints_and_guards(client, monkeypatch):
    _seed_disk_stuck(webapp.paths.DB_FILE)

    # Неизвестный источник и пустой список путей
    assert client.post("/api/nope/ignore", json={"mode": "gone"}).status_code == 404
    assert client.post("/api/disk/ignore", json={"mode": "paths", "paths": []}).status_code == 400
    assert client.post("/api/disk/unignore", json={"paths": []}).status_code == 400
    # CSRF
    assert client.post(
        "/api/disk/ignore", json={"mode": "gone"}, headers={"Sec-Fetch-Site": "cross-site"},
    ).status_code == 403

    # Пока идёт скачивание: отложенный файл забыть нельзя, а упавший — можно
    monkeypatch.setattr(webapp.control.rescue, "is_running", lambda: True)
    r_def = client.post("/api/disk/ignore", json={"mode": "paths", "paths": ["disk:/Видео/wait.mp4"]}).json()
    assert r_def["ok"] is False and "остановите" in r_def["msg"].lower()

    r_fail = client.post("/api/disk/ignore", json={"mode": "gone"}).json()
    assert r_fail["ok"] is True and r_fail["count"] == 1
    assert webapp.queue_db.disk_db_stats()["failed"] == 0

    # После остановки отложенный файл тоже можно забыть
    monkeypatch.setattr(webapp.control.rescue, "is_running", lambda: False)
    r_def2 = client.post("/api/disk/ignore", json={"mode": "paths", "paths": ["disk:/Видео/wait.mp4"]}).json()
    assert r_def2["ok"] is True and r_def2["count"] == 1

    # Возврат в очередь
    r_back = client.post("/api/disk/unignore", json={"all": True}).json()
    assert r_back["ok"] is True and r_back["count"] == 2
    assert webapp.queue_db.disk_db_stats()["user_skipped"] == 0


def test_disk_scan_prunes_stale_gone_failed_only_on_complete_scan(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    with disk_state.State(str(db)) as st:
        c = st._conn()
        c.executemany(
            "INSERT INTO files (remote_path, size, md5, status, error) VALUES (?, ?, ?, ?, ?)",
            [
                ("disk:/tools/deleted.exe", 100, "a" * 32, "failed", "PathNotFound: 404"),
                ("disk:/tools/still_there.exe", 100, "b" * 32, "failed", "PathNotFound: 404"),
                ("disk:/other/outside.exe", 100, "c" * 32, "failed", "PathNotFound: 404"),
                ("disk:/tools/corrupt.exe", 100, "d" * 32, "failed", "bad_file | MD5 mismatch"),
            ],
        )

    monkeypatch.setattr(disk_cli, "DB_FILE", db)
    monkeypatch.setattr(disk_cli, "_require_token", lambda cfg: None)
    monkeypatch.setattr(disk_cli, "make_client", lambda tok: SimpleNamespace(close=lambda: None))

    # 1. При unreadable_folders ничего не удаляем
    def fake_scan_unreadable(client, state, root, on_file, on_note):
        on_note("unreadable_folders", ["disk:/tools/bad"])
        return 0, 0

    monkeypatch.setattr(disk_cli, "scan_tree", fake_scan_unreadable)
    args = SimpleNamespace(root=["/tools"], roots=None)
    assert disk_cli.cmd_scan({"token": "t"}, args) != 0
    with disk_state.State(str(db)) as st:
        assert "disk:/tools/deleted.exe" in st.get_gone_failed_paths()

    # 2. Чистый скан /tools удаляет только deleted.exe (не still_there, не outside, не corrupt)
    def fake_scan_clean(client, state, root, on_file, on_note):
        on_file("disk:/tools/still_there.exe", 100)
        return 1, 100

    monkeypatch.setattr(disk_cli, "scan_tree", fake_scan_clean)
    assert disk_cli.cmd_scan({"token": "t"}, args) == 0

    con = sqlite3.connect(db)
    remaining = {r[0] for r in con.execute("SELECT remote_path FROM files")}
    con.close()
    assert "disk:/tools/deleted.exe" not in remaining
    assert {"disk:/tools/still_there.exe", "disk:/other/outside.exe", "disk:/tools/corrupt.exe"} <= remaining


def test_unlim_collect_prunes_stale_gone_when_no_subdirs(tmp_path, monkeypatch):
    db = tmp_path / "unlim.db"
    _seed_unlim_stuck(db)
    monkeypatch.setattr(ud, "DB_FILE", str(db))
    monkeypatch.setattr(
        ud, "list_unlim_page",
        lambda s, sk, uid, offset: [
            {"path": "/photounlim", "type": "dir"},
            {"path": "/photounlim/ok.jpg", "type": "file", "name": "ok.jpg", "meta": {"size": 1000, "md5": "a" * 32}},
        ],
    )
    try:
        seen = ud.collect_via_list(object(), "sk", "uid")
        assert seen == 1
    finally:
        ud.close_db()

    con = sqlite3.connect(db)
    ids = {r[0] for r in con.execute("SELECT file_id FROM unlim_files")}
    con.close()
    assert "/photounlim/gone.jpg" not in ids
    assert "/photounlim/bad.heic" in ids  # не gone — не трогаем
    assert "/photounlim/ok.jpg" in ids
