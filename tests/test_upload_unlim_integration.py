"""Интеграционные и security-тесты подсистемы загрузки в Безлимит (/api/upload/*) внутри yadisk_backup."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import webapp.paths
import webui
from uploader.utils import validate_source_dir_safe
from uploader.webapp import manager as up_mgr


def _client() -> TestClient:
    return TestClient(webui.app, headers={"Host": "localhost:8000"})


def test_upload_routes_mounted_and_share_cookies(tmp_path: Path) -> None:
    c = _client()
    r = c.get("/api/upload/status")
    assert r.status_code == 200
    data = r.json()
    assert data["running"] is False
    assert data["cookies"]["present"] is False

    # Общие cookies.json из yadisk_backup видны сразу без повторного логина
    sample_cookies = [
        {"name": "Session_id", "value": "3:1700000000.test_sess", "domain": ".yandex.ru", "path": "/"},
        {"name": "sessionid2", "value": "3:1700000000.test_sess2", "domain": ".yandex.ru", "path": "/"},
        {"name": "yandexuid", "value": "1234567890123456", "domain": ".yandex.ru", "path": "/"},
    ]
    webapp.paths.COOKIES_FILE.write_text(json.dumps(sample_cookies), encoding="utf-8")
    r2 = c.get("/api/upload/status")
    assert r2.status_code == 200
    assert r2.json()["cookies"]["present"] is True
    assert r2.json()["cookies"]["ok"] is True


def test_upload_csrf_host_origin_and_unc_guards(tmp_path: Path) -> None:
    # Чужой Host блокируется
    bad_host = TestClient(webui.app, headers={"Host": "evil.example"})
    assert bad_host.get("/api/upload/status").status_code == 403

    c = _client()
    # Чужой Origin / Sec-Fetch-Site блокируется
    assert c.post(
        "/api/upload/settings",
        json={"max_workers": 2},
        headers={"Origin": "http://evil.example"},
    ).status_code == 403
    assert c.get(
        "/api/upload/status",
        headers={"Sec-Fetch-Site": "cross-site"},
    ).status_code == 403

    # Unknown поля отклоняются (ConfigDict extra='forbid')
    assert c.post("/api/upload/settings", json={"unknown_key": 1}).status_code == 422

    # UNC / Windows device bypasses (HIGH-3) отклоняются
    for bad in (
        r"\\server\share\photos",
        r"\\?\unc\server\share",
        r"\\?\Unc\server\share",
        r"\\?\GLOBALROOT\Device\Mup\server\share",
        r"\\??\C:\Windows",
        r"\\.\PhysicalDrive0",
    ):
        with pytest.raises(ValueError):
            validate_source_dir_safe(bad)
        resp = c.post("/api/upload/settings", json={"source_dir": bad})
        assert resp.status_code == 400


def test_upload_settings_scan_files_csv_and_reset(tmp_path: Path) -> None:
    src = tmp_path / "family_photos"
    src.mkdir()
    Image.new("RGB", (64, 64), (100, 150, 200)).save(src / "IMG_20230715_120000.jpg", format="JPEG")
    Image.new("RGB", (64, 64), (200, 100, 150)).save(src / "=SUM(A1).png", format="PNG")

    c = _client()
    # Настройки сохраняются в upload_unlim_config.json (не трогают .env)
    r_cfg = c.post(
        "/api/upload/settings",
        json={"source_dir": str(src), "max_workers": 3, "chunk_mb": 8},
    )
    assert r_cfg.status_code == 200
    assert r_cfg.json()["config"]["max_workers"] == 3
    assert webapp.paths.UPLOAD_CONFIG_FILE.exists()
    assert not webapp.paths.ENV_FILE.exists()

    # Фоновое сканирование папки
    r_scan = c.post("/api/upload/scan", json={"source_dir": str(src)})
    assert r_scan.status_code == 200

    for _ in range(80):
        st = c.get("/api/upload/status").json()
        if not st["running"]:
            break
        time.sleep(0.05)
    assert up_mgr.manager.is_running() is False

    r_files = c.get("/api/upload/files?status=all")
    assert r_files.status_code == 200
    assert r_files.json()["total"] == 2

    # CSV нейтрализует формулы Excel
    r_csv = c.get("/api/upload/export.csv")
    assert r_csv.status_code == 200
    assert "'=SUM(A1).png" in r_csv.text

    # Очистка очереди
    r_reset = c.post("/api/upload/reset", json={})
    assert r_reset.status_code == 200
    assert c.get("/api/upload/files").json()["total"] == 0


def test_upload_cookies_cache_invalidates_on_file_update_and_logs_redact_json(tmp_path: Path) -> None:
    from webapp import logs as logs_mod

    c = _client()
    # Симулируем старую ошибку кук и обновление cookies.json из Настроек
    webapp.paths.COOKIES_FILE.write_text(
        json.dumps([
            {"name": "Session_id", "value": "3:1700000000.old_sess", "domain": ".yandex.ru", "path": "/"},
            {"name": "sessionid2", "value": "3:1700000000.old_sess2", "domain": ".yandex.ru", "path": "/"},
            {"name": "yandexuid", "value": "1111111111111111", "domain": ".yandex.ru", "path": "/"},
        ]),
        encoding="utf-8",
    )
    up_mgr.manager.set_account_cache(None, "Сессия истекла")
    assert c.get("/api/upload/status").json()["cookies"]["ok"] is False

    # Обновляем cookies.json (новый размер) — UploadManager автоматически сбрасывает устаревшую ошибку
    webapp.paths.COOKIES_FILE.write_text(
        json.dumps([
            {"name": "Session_id", "value": "3:1700000000.fresh_session_value", "domain": ".yandex.ru", "path": "/"},
            {"name": "sessionid2", "value": "3:1700000000.fresh_session_value2", "domain": ".yandex.ru", "path": "/"},
            {"name": "yandexuid", "value": "9999999999999999", "domain": ".yandex.ru", "path": "/"},
        ]),
        encoding="utf-8",
    )
    assert c.get("/api/upload/status").json()["cookies"]["ok"] is True

    # JSON-ключи кук/sk/uid редактируются в support bundle
    raw = '{"Session_id": "3:17000.secret", "sk": "u123456789", "uid": "987654"}'
    scrubbed = logs_mod._scrub_support_text(raw)
    assert "3:17000.secret" not in scrubbed
    assert "u123456789" not in scrubbed
    assert "987654" not in scrubbed


def test_remote_dedup_counts_each_local_file_once(tmp_path: Path) -> None:
    """Две копии одного фото в Безлимите — пропущен всё равно один локальный файл, не два."""
    import sqlite3

    from uploader.state import UploadState

    st = UploadState(tmp_path / "up.db")
    st.add_remote_entry("/photounlim/a.jpg", "a.jpg", 10, "ab" * 16)
    st.add_remote_entry("/photounlim/a_1.jpg", "a_1.jpg", 10, "ab" * 16)
    c = sqlite3.connect(tmp_path / "up.db")
    c.execute("INSERT INTO upload_files (local_path, path_key, rel_path, name, size, md5) "
              "VALUES ('x/a.jpg', 'x/a.jpg', 'a.jpg', 'a.jpg', 10, ?)", ("ab" * 16,))
    c.commit()
    c.close()
    assert st.apply_remote_dedup() == 1


def test_upload_reparse_point_allows_cloud_folders_and_skips_junctions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1: облачные папки Windows (OneDrive/iCloud/Я.Диск) с REPARSE_POINT НЕ пропускаются, junction — да."""
    import stat
    from types import SimpleNamespace

    import fs_helpers
    from uploader.engine import _is_reparse_or_symlink

    monkeypatch.setattr(fs_helpers, "_IS_WINDOWS", True)

    class _FakeEntry:
        def __init__(self, path: str, st: object) -> None:
            self.path = path
            self._st = st

        def is_symlink(self) -> bool:
            return False

        def is_junction(self) -> bool:
            return False

        def stat(self, *, follow_symlinks: bool = False) -> object:
            return self._st

    cloud_dir = tmp_path / "OneDrivePhotos"
    cloud_dir.mkdir()
    cloud_stat = SimpleNamespace(
        st_mode=stat.S_IFDIR | 0o755,
        st_file_attributes=0x0410,  # DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT
        st_reparse_tag=0x9000001A,  # IO_REPARSE_TAG_CLOUD (OneDrive)
    )
    assert _is_reparse_or_symlink(_FakeEntry(str(cloud_dir), cloud_stat), cloud_stat) is False  # type: ignore[arg-type]

    junc_stat = SimpleNamespace(
        st_mode=stat.S_IFDIR | 0o755,
        st_file_attributes=0x0410,
        st_reparse_tag=0xA0000003,  # IO_REPARSE_TAG_MOUNT_POINT
    )
    assert _is_reparse_or_symlink(_FakeEntry(str(cloud_dir), junc_stat), junc_stat) is True  # type: ignore[arg-type]


def test_upload_validate_source_dir_policy_and_sqlite_disk_error(tmp_path: Path) -> None:
    """M-4 & M6: проверка is_safe_dir, запрет PROJECT/системных/относительных и is_sqlite_disk_error."""
    import os
    import sqlite3

    from uploader.utils import is_sqlite_disk_error

    project_dir = webapp.paths.PROJECT
    for bad in (
        "C:\\",
        "C:\\Windows",
        os.path.expanduser("~"),
        str(project_dir),
        str(project_dir / "webapp"),
        "relative/photos",
        r"\\server\share\photos",
        r"\\.\pipe\test",
    ):
        with pytest.raises(ValueError):
            validate_source_dir_safe(bad)

    assert validate_source_dir_safe(str(tmp_path / "photos"))
    assert validate_source_dir_safe(str(project_dir / "downloads"))
    assert validate_source_dir_safe(str(project_dir / "downloads" / "nested"))

    assert is_sqlite_disk_error(sqlite3.OperationalError("database is locked")) is False
    assert is_sqlite_disk_error(sqlite3.OperationalError("database or disk is full")) is True


def test_transport_wait_operation_status_error_and_tls_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H12 & M9: _wait_operation читает status и поле error; close() сбрасывает _tls/_put_tls."""
    from types import SimpleNamespace

    import requests

    from uploader.cookies import UnlimApiError
    from uploader.transport_web import SessionContext, WebModelsTransport

    sess = requests.Session()
    sess.yadisk_seed_cookies = {"Session_id": "x"}  # type: ignore[attr-defined]
    sess.yadisk_base = "https://disk.yandex.ru"  # type: ignore[attr-defined]
    ctx = SessionContext(sess, "sk1", "uid1", owns_session=True)
    transport = WebModelsTransport(ctx, poll_sleep=0.01)

    # 1. status='DONE' (без ключа state) успешно завершает ожидание
    monkeypatch.setattr(
        transport,
        "_call_with_sk_retry",
        lambda _m, _p, **_kw: SimpleNamespace(
            status_code=200,
            data={"oid1": {"status": "DONE", "resource": {"path": "/photounlim/a.jpg"}}},
            text="",
        ),
    )
    res = transport._wait_operation("oid1", 1024)
    assert res == {"path": "/photounlim/a.jpg"}

    # 2. Поле error при состоянии не DONE/COMPLETED сразу кидает UnlimApiError
    monkeypatch.setattr(
        transport,
        "_call_with_sk_retry",
        lambda _m, _p, **_kw: SimpleNamespace(
            status_code=200,
            data={"oid2": {"state": "WAITING", "error": "storage error"}},
            text="",
        ),
    )
    with pytest.raises(UnlimApiError, match="storage error"):
        transport._wait_operation("oid2", 1024)

    # 3. close() очищает thread-local сессии
    _ = ctx.thread_session()
    _ = transport._get_put_session()
    assert getattr(ctx._tls, "session", None) is not None
    assert getattr(transport._put_tls, "session", None) is not None
    transport.close()
    ctx.close()
    assert getattr(transport._put_tls, "session", None) is None
    assert getattr(ctx._tls, "session", None) is None


def test_uploader_media_date_validation_and_mp4_box_cap(tmp_path: Path) -> None:
    """M10 & M11: невозможные даты не откатываются через calendar.timegm, цикл MP4 ограничен."""
    import calendar
    import struct

    from uploader.media import (
        MAX_MP4_BOXES,
        _date_from_filename,
        _parse_exif_dt,
        _read_mp4_mvhd_time,
    )

    assert _date_from_filename("IMG_20230231_120000.jpg") is None
    assert _date_from_filename("IMG_20230431_120000.jpg") is None
    assert _parse_exif_dt(b"2023:02:30 12:00:00\x00") is None
    assert _date_from_filename("IMG_20230228_120000.jpg") is not None

    mp4 = tmp_path / "boxes.mp4"
    mp4_ts = int(calendar.timegm((2024, 3, 20, 10, 0, 0)))
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 512, b"isom")
    dummy = struct.pack(">I4s", 8, b"free") * (MAX_MP4_BOXES + 10)
    mp4_ctime = mp4_ts + 2_082_844_800
    mvhd_body = struct.pack(">B3sIIII", 0, b"\x00\x00\x00", mp4_ctime, mp4_ctime, 1000, 5000)
    mvhd = struct.pack(">I4s", 8 + len(mvhd_body), b"mvhd") + mvhd_body
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    mp4.write_bytes(ftyp + dummy + moov)
    assert _read_mp4_mvhd_time(str(mp4)) is None


def test_uploader_engine_unreadable_files_zero_after_hash_and_sqlite_disk_err(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H13 & M5-M8: unreadable_files -> EXIT_PARTIAL, 0 байт после хеша -> skipped_unsupported, SQLite disk err."""
    import sqlite3

    from uploader.engine import ScanSummary, UploadEngine
    from uploader.quota_guard import QuotaSnapshot
    from uploader.state import UploadState
    from uploader.transport_base import UploadResult
    from uploader.utils import EXIT_LOCAL_IO, EXIT_PARTIAL

    src = tmp_path / "src"
    src.mkdir()
    img = src / "photo.jpg"
    Image.new("RGB", (32, 32), (10, 20, 30)).save(img, format="JPEG")

    snap = QuotaSnapshot(
        used=100,
        disk=100,
        limit=10_000_000,
        free=9_999_900,
        trash=0,
        photounlim=0,
        actual_photounlim_size=0,
        filesize_limit=50 * 1024 * 1024,
        is_overdrawn=False,
        conversion_enabled=False,
        has_pro_subscription=True,
        has_family_subscription=False,
        unlimited_free=True,
    )

    class _DummyTransport:
        name = "dummy"
        calls = 0

        def upload_file(self, row, **_kw):
            self.calls += 1
            return UploadResult(outcome="uploaded", remote_id="/photounlim/x.jpg", remote_name="x.jpg")

    # 1. unreadable_files > 0 при 0 pending -> EXIT_PARTIAL
    st1 = UploadState(tmp_path / "u1.db")
    monkeypatch.setattr(
        "uploader.engine.scan_source_folder",
        lambda *_a, **_kw: ScanSummary(source_dir=str(src), unreadable_files=2),
    )
    eng1 = UploadEngine(
        st1,
        workers=1,
        transport=_DummyTransport(),
        quota_fetcher=lambda: snap,
        remote_indexer=lambda: 0,
    )
    res1 = eng1.run_once(str(src))
    assert res1.exit_code == EXIT_PARTIAL
    assert "недоступных файлов" in res1.message

    # 2. Файл обнулился к моменту compute_hashes_with_size -> skipped_unsupported без загрузки
    monkeypatch.undo()
    st2 = UploadState(tmp_path / "u2.db")
    tr2 = _DummyTransport()
    monkeypatch.setattr(
        "uploader.engine.compute_hashes_with_size",
        lambda _p, **_kw: ("d41d8cd98f00b204e9800998ecf8427e", "e3b0c442" * 8, 0),
    )
    eng2 = UploadEngine(
        st2,
        workers=1,
        transport=tr2,
        quota_fetcher=lambda: snap,
        remote_indexer=lambda: 0,
    )
    res2 = eng2.run_once(str(src))
    assert tr2.calls == 0
    assert st2.stats()["skipped_unsupported"] == 1
    assert res2.exit_code == 0

    # 3. sqlite3.OperationalError('database or disk is full') ловится в except sqlite3.Error с сообщением о диске
    monkeypatch.undo()
    st3 = UploadState(tmp_path / "u3.db")
    monkeypatch.setattr(
        st3,
        "mark_hashes_and_check_dup",
        lambda *_a, **_kw: (_ for _ in ()).throw(sqlite3.OperationalError("database or disk is full")),
    )
    eng3 = UploadEngine(
        st3,
        workers=1,
        transport=_DummyTransport(),
        quota_fetcher=lambda: snap,
        remote_indexer=lambda: 0,
    )
    res3 = eng3.run_once(str(src))
    assert res3.exit_code == EXIT_LOCAL_IO
    assert "Нет места на локальном диске" in res3.message


def test_upload_state_init_cache_path_key_and_zero_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """uploader/state.py: кеш _INITIALIZED_DBS по utils.path_key и не доверяет st_ino == 0."""
    import os

    from uploader import state as st_mod
    from utils import path_key as root_path_key

    db = tmp_path / "ino_test.db"
    st_mod.UploadState(db)
    key = root_path_key(str(db))
    assert key in st_mod._INITIALIZED_DBS

    # Если ОС вернула st_ino == 0, init_schema обязан переинициализировать пересозданную пустую БД
    real_stat = os.stat

    class _ZeroInoStat:
        """Настоящий результат os.stat, только st_ino == 0: pathlib, sqlite и сам pytest читают остальные поля."""

        def __init__(self, orig: os.stat_result) -> None:
            self._orig = orig
            self.st_ino = 0

        def __getattr__(self, name: str):
            return getattr(self._orig, name)

    db.unlink()
    db.write_bytes(b"")  # пустой файл без таблиц
    monkeypatch.setattr(os, "stat", lambda p, *a, **kw: _ZeroInoStat(real_stat(p, *a, **kw)))
    st = st_mod.UploadState(db)
    # Таблицы созданы, stats() не падает с 'no such table'
    assert st.stats()["total_files"] == 0


def test_upload_manager_lazy_db_frozen_and_threadsafe_queue_ops(tmp_path: Path) -> None:
    """M18 & координация: status_dict не создаёт БД, frozen проверяется под _lock, retry_failed/clear_queue."""
    from uploader.state import UploadState
    from webapp.tasks import tm

    assert not webapp.paths.UPLOAD_DB_FILE.exists()
    snap = up_mgr.manager.status_dict()
    assert snap["stats"]["total_files"] == 0
    assert not webapp.paths.UPLOAD_DB_FILE.exists()

    # Проверка frozen под _lock
    src = tmp_path / "pics"
    src.mkdir()
    tm.freeze("Идёт обновление программы")
    try:
        with pytest.raises(RuntimeError, match="обновление"):
            up_mgr.manager.start_scan(str(src))
    finally:
        tm.unfreeze()

    # retry_failed / clear_queue отказывают, когда менеджер занят
    with up_mgr.manager._lock:
        up_mgr.manager._running = True
    try:
        ok_r, msg_r = up_mgr.manager.retry_failed()
        assert ok_r is False and isinstance(msg_r, str)
        ok_c, msg_c = up_mgr.manager.clear_queue()
        assert ok_c is False and isinstance(msg_c, str)
    finally:
        with up_mgr.manager._lock:
            up_mgr.manager._running = False

    # В простое retry_failed / clear_queue работают потокобезопасно
    st = UploadState(webapp.paths.UPLOAD_DB_FILE)
    st.upsert_scanned_files(
        [
            {
                "local_path": str(src / "a.jpg"),
                "rel_path": "a.jpg",
                "name": "a.jpg",
                "accepted": False,
                "io_error": True,
                "media_kind": "photo",
                "mime": "image/jpeg",
                "reason": "io err",
                "size": 100,
                "mtime_ns": 1,
                "shot_time": None,
            }
        ],
        str(src),
    )
    ok_r2, count = up_mgr.manager.retry_failed()
    assert ok_r2 is True and count == 1
    ok_c2, _ = up_mgr.manager.clear_queue()
    assert ok_c2 is True
    assert st.stats()["total_files"] == 0


def test_upload_routes_unpack_tuples_and_handle_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    """/api/upload/retry-failed и /reset распаковывают (ok, res) с fallback и возвращают 409 при отказе."""
    from fastapi.testclient import TestClient

    import webui

    client = TestClient(webui.app, headers={"Host": "localhost:8000"})

    # 1. Кортежные ответы (ok=False -> 409, ok=True -> 200)
    monkeypatch.setattr(up_mgr.manager, "is_running", lambda: False)
    monkeypatch.setattr(up_mgr.manager, "retry_failed", lambda: (False, "БД занята"))
    r_err = client.post("/api/upload/retry-failed")
    assert r_err.status_code == 409 and "БД занята" in r_err.json()["detail"]

    monkeypatch.setattr(up_mgr.manager, "retry_failed", lambda: (True, 4))
    r_ok = client.post("/api/upload/retry-failed")
    assert r_ok.status_code == 200 and r_ok.json() == {"ok": True, "requeued": 4}

    monkeypatch.setattr(up_mgr.manager, "clear_queue", lambda: (False, "Идёт задача"))
    c_err = client.post("/api/upload/reset")
    assert c_err.status_code == 409 and "Идёт задача" in c_err.json()["detail"]

    monkeypatch.setattr(up_mgr.manager, "clear_queue", lambda: (True, "Очередь очищена"))
    c_ok = client.post("/api/upload/reset")
    assert c_ok.status_code == 200 and c_ok.json() == {"ok": True, "msg": "Очередь очищена"}

    # 2. Fallback: int / RuntimeError
    monkeypatch.setattr(up_mgr.manager, "retry_failed", lambda: 7)
    assert client.post("/api/upload/retry-failed").json() == {"ok": True, "requeued": 7}

    def _boom():
        raise RuntimeError("занято")

    monkeypatch.setattr(up_mgr.manager, "clear_queue", _boom)
    assert client.post("/api/upload/reset").status_code == 409


def test_scan_source_folder_skips_unchanged_and_chunk_stream_throttles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Повторный скан пропускает чтение неизменившихся файлов; _ChunkStream ограничивает on_progress."""
    from uploader import engine as eng_mod
    from uploader import transport_web as tw_mod
    from uploader.state import UploadState

    src = tmp_path / "src"
    src.mkdir()
    img = src / "photo.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 100)
    db = tmp_path / "up.db"
    st = UploadState(db)

    s1 = eng_mod.scan_source_folder(str(src), st)
    assert s1.photos == 1 and s1.added == 1

    called: list[str] = []
    monkeypatch.setattr(
        eng_mod, "classify_local_file", lambda *a, **kw: called.append("classify")
    )
    monkeypatch.setattr(
        eng_mod, "extract_shot_time", lambda *a, **kw: called.append("exif")
    )
    s2 = eng_mod.scan_source_folder(str(src), st)
    assert s2.photos == 1 and s2.unchanged == 1
    assert called == []

    # Троттлинг _ChunkStream: файл ~1.5 MiB с малыми блоками -> < 6 обновлений (начало/промежуток/конец)
    big = tmp_path / "big.bin"
    big.write_bytes(b"a" * (1_500_000))
    ticks = iter([0.0, 0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.07])
    monkeypatch.setattr(tw_mod.time, "monotonic", lambda: next(ticks, 0.07))
    progs: list[tuple[int, int]] = []
    stream = tw_mod._ChunkStream(
        str(big), 0, 1_500_000, 1_500_000, on_progress=lambda s, t: progs.append((s, t))
    )
    chunks = list(stream)
    assert sum(len(c) for c in chunks) == 1_500_000
    assert 2 <= len(progs) <= 3
    assert progs[-1] == (1_500_000, 1_500_000)

