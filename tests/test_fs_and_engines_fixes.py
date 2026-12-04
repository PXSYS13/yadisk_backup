"""Tests for Lane A filesystem, security, SQLite indexes, and hot-path fixes."""

from __future__ import annotations

import builtins
import calendar
import io
import os
import sqlite3
import zipfile
from pathlib import Path

import pytest

import fs_helpers
import organize
import text_fmt
import unlim_clean as ucl
import unlim_common as uc
import unlim_download as ud
import unlim_worker as uw
import utils
import yandex_health as yh
from state import State
from utils import EXIT_DISK_FULL, EXIT_PARTIAL


def _make_zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_atomic_write_bytes_long_filename_and_long_dir(tmp_path, monkeypatch):
    deep = tmp_path
    for i in range(6):
        deep = deep / ("folder_" + "x" * 40 + f"_{i}")
    long_name = "f" * 246 + ".txt"  # > 245 chars, within 255-char NTFS/ext4 limit
    target = deep / long_name
    assert len(str(deep)) > 245
    assert len(long_name) > 245

    fs_helpers.atomic_write_bytes(target, b"long-payload")
    assert Path(fs_helpers._long(target)).read_bytes() == b"long-payload"

    # Also verify non-Windows chmod branch wraps paths in _long(...)
    chmod_paths: list[str] = []
    monkeypatch.setattr(fs_helpers, "_IS_WINDOWS", False)
    monkeypatch.setattr(fs_helpers.os, "chmod", lambda p, m: chmod_paths.append(str(p)))
    short_target = tmp_path / ("n" * 60 + ".txt")
    fs_helpers.atomic_write_bytes(short_target, b"ok", mode=0o600)
    assert len(chmod_paths) == 2
    assert chmod_paths[1] == fs_helpers._long(short_target)


def test_replace_with_retry_and_move_no_clobber_sharing_violation(tmp_path, monkeypatch):
    src = tmp_path / "src.part"
    dst = tmp_path / "dst.bin"
    src.write_bytes(b"data")

    real_replace = os.replace
    attempts = {"n": 0}

    def flaky_replace(s, d):
        attempts["n"] += 1
        if attempts["n"] < 3:
            err = PermissionError(13, "sharing violation")
            err.winerror = 32
            raise err
        return real_replace(s, d)

    monkeypatch.setattr(fs_helpers, "_IS_WINDOWS", True)
    monkeypatch.setattr(fs_helpers.time, "sleep", lambda _s: None)
    monkeypatch.setattr(fs_helpers.os, "replace", flaky_replace)
    fs_helpers.replace_with_retry(src, dst, attempts=5, delay=0.01)
    assert attempts["n"] == 3 and dst.read_bytes() == b"data"

    # _move_no_clobber retries transient sharing errors when dst doesn't exist
    src2 = tmp_path / "src2.part"
    dst2 = tmp_path / "dst2.bin"
    src2.write_bytes(b"move-data")
    rename_attempts = {"n": 0}
    real_rename = os.rename

    def flaky_rename(s, d):
        rename_attempts["n"] += 1
        if rename_attempts["n"] < 3:
            err = OSError(13, "locked")
            err.winerror = 32
            raise err
        return real_rename(s, d)

    monkeypatch.setattr(uw, "IS_WINDOWS", True)
    monkeypatch.setattr(uw.time, "sleep", lambda _s: None)
    monkeypatch.setattr(uw.os, "rename", flaky_rename)
    assert uw._move_no_clobber(str(src2), str(dst2)) is True
    assert rename_attempts["n"] == 3 and dst2.read_bytes() == b"move-data"

    # When dst already exists as directory, _move_no_clobber returns False without retrying
    existing_dir = tmp_path / "taken_dir"
    existing_dir.mkdir()
    src3 = tmp_path / "src3.part"
    src3.write_bytes(b"x")
    dir_attempts = {"n": 0}

    def dir_rename(s, d):
        dir_attempts["n"] += 1
        raise PermissionError(13, "access denied")

    monkeypatch.setattr(uw.os, "rename", dir_rename)
    assert uw._move_no_clobber(str(src3), str(existing_dir)) is False
    assert dir_attempts["n"] == 1


class _FakeZipResp:
    def __init__(self, status_code=200, headers=None, chunks=()):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = list(chunks)
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size=1024):
        yield from self._chunks

    def close(self):
        self.closed = True


def test_download_zip_to_redirect_safety(tmp_path, monkeypatch):
    zip_bytes = _make_zip_bytes({"a.jpg": b"hello"})
    auth_sess = uc.make_session({"Session_id": "s1", "yandexuid": "u1", "sessionid2": "s2"})
    try:
        # 1. Authenticated session rejects non-Yandex HTTPS redirect and closes redirect response
        redir_evil = _FakeZipResp(302, headers={"Location": "https://evil.example/payload.zip"})
        calls: list[tuple[str, bool | None]] = []

        def get_evil(url, stream=False, timeout=None, allow_redirects=True):
            calls.append((url, allow_redirects))
            return redir_evil

        monkeypatch.setattr(auth_sess, "get", get_evil)
        tmp = str(tmp_path / "out.zip.part")
        dst = str(tmp_path / "out.zip")
        failure = uw._download_zip_to(auth_sess, "https://downloader.disk.yandex.ru/z", tmp, dst, 1, 1, 0.0, None)
        assert failure is not None and failure.kind == "refused"
        assert redir_evil.closed is True
        assert calls == [("https://downloader.disk.yandex.ru/z", False)]

        # 2. Authenticated session rejects HTTP (downgrade) redirect
        redir_http = _FakeZipResp(302, headers={"Location": "http://s1klg.storage.yandex.net/z.zip"})
        monkeypatch.setattr(auth_sess, "get", lambda url, **kw: redir_http)
        failure2 = uw._download_zip_to(auth_sess, "https://downloader.disk.yandex.ru/z", tmp, dst, 1, 2, 0.0, None)
        assert failure2 is not None and failure2.kind == "refused"
        assert redir_http.closed is True

        # 3. Authenticated session follows valid relative -> HTTPS Yandex redirect
        hop1 = _FakeZipResp(302, headers={"Location": "//s1klg.storage.yandex.net/archive.zip"})
        hop2 = _FakeZipResp(200, headers={"Content-Type": "application/zip"}, chunks=[zip_bytes])
        seq = iter([hop1, hop2])
        seen_urls: list[str] = []

        def get_ok(url, stream=False, timeout=None, allow_redirects=True):
            assert allow_redirects is False
            seen_urls.append(url)
            return next(seq)

        monkeypatch.setattr(auth_sess, "get", get_ok)
        failure3 = uw._download_zip_to(auth_sess, "https://downloader.disk.yandex.ru/z", tmp, dst, 1, 3, 0.0, None)
        assert failure3 is None
        assert hop1.closed is True and hop2.closed is True
        assert seen_urls == [
            "https://downloader.disk.yandex.ru/z",
            "https://s1klg.storage.yandex.net/archive.zip",
        ]
        assert Path(dst).exists()

        # 4. >5 redirects are rejected and final redirect response is closed
        hops = [_FakeZipResp(302, headers={"Location": f"https://s{i}klg.storage.yandex.net/z"}) for i in range(6)]
        hop_iter = iter(hops)
        monkeypatch.setattr(auth_sess, "get", lambda url, **kw: next(hop_iter))
        failure4 = uw._download_zip_to(auth_sess, "https://downloader.disk.yandex.ru/z", tmp, dst, 1, 4, 0.0, None)
        assert failure4 is not None and failure4.kind == "refused"
        assert all(h.closed for h in hops)
    finally:
        auth_sess.close()

    # 5. Unauthenticated session also disallows non-https redirects
    redir_non_https = _FakeZipResp(302, headers={"Location": "http://example.org/z.zip"})

    class UnauthSess:
        def get(self, url, **kw):
            return redir_non_https

    failure5 = uw._download_zip_to(
        UnauthSess(), "http://start.local/z", str(tmp_path / "u.part"), str(tmp_path / "u.zip"), 1, 5, 0.0, None
    )
    assert failure5 is not None and failure5.kind == "refused"
    assert redir_non_https.closed is True


def test_load_cookies_invalid_utf8_and_oserror(tmp_path, monkeypatch):
    bad_utf8 = tmp_path / "cookies.json"
    bad_utf8.write_bytes(b"\xff\xfe\x80\x81")
    with pytest.raises(uc.CookiesFormatError, match="Не удалось прочитать cookies.json"):
        uc.load_cookies(str(bad_utf8))

    unreadable = tmp_path / "locked_cookies.json"
    unreadable.write_text("[]", encoding="utf-8")
    real_open = builtins.open

    def fail_open(file, *args, **kwargs):
        if os.fspath(file) == str(unreadable):
            raise PermissionError(13, "denied")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fail_open)
    with pytest.raises(uc.CookiesFormatError, match="Не удалось прочитать cookies.json"):
        uc.load_cookies(str(unreadable))


def test_unlim_clean_main_catches_sqlite_errors(tmp_path, monkeypatch, capsys):
    db_file = tmp_path / "unlim_state.db"
    db_file.write_bytes(b"")
    monkeypatch.setattr(ucl, "DB_FILE", str(db_file))
    monkeypatch.setattr(ucl, "LOG_DIR", str(tmp_path / "logs"))

    monkeypatch.setattr(ucl, "_run", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("database or disk is full")))
    assert ucl.main(["--all"]) == EXIT_DISK_FULL
    out1 = capsys.readouterr().out
    assert "local_disk |" in out1 and "clean_summary |" in out1

    monkeypatch.setattr(ucl, "_run", lambda *a: (_ for _ in ()).throw(sqlite3.DatabaseError("database disk image is malformed")))
    assert ucl.main(["--all"]) == EXIT_PARTIAL
    out2 = capsys.readouterr().out
    assert "local_disk |" in out2 and "clean_summary |" in out2


def test_sqlite_indexes_and_no_mmap_pragma(tmp_path):
    state_db = tmp_path / "state.db"
    with State(str(state_db)) as st:
        idx = {
            r[0]
            for r in st._conn().execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {"idx_files_dl_at", "idx_files_dl_norm", "idx_files_part_named"} <= idx

        st.mark_pending_batch([("disk:/a.jpg", 5, None), ("disk:/b.jpg", 6, None)])
        st.mark_deferred("disk:/a.jpg", "s1klg.storage.yandex.net", "down", preview_path="/p/a.jpg")
        assert st.mark_downloaded("disk:/a.jpg", str(tmp_path / "a.jpg"), dated=123.0) == "/p/a.jpg"
        assert st.mark_skipped("disk:/b.jpg", str(tmp_path / "b.jpg")) is None
        assert st.mark_downloaded("disk:/missing.jpg", str(tmp_path / "missing.jpg")) is None

    unlim_db = tmp_path / "unlim_state.db"
    con = sqlite3.connect(unlim_db)
    con.executescript(uc.UNLIM_SCHEMA)
    con.close()
    uc.ensure_unlim_schema(str(unlim_db))
    con = sqlite3.connect(unlim_db)
    uidx = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    con.close()
    assert {"idx_unlim_dl_at", "idx_unlim_dl_norm", "idx_unlim_status_size", "idx_unlim_previews"} <= uidx

    # Never use PRAGMA mmap_size in Lane A files
    root = Path(__file__).resolve().parent.parent
    for fname in ("state.py", "unlim_common.py", "unlim_worker.py", "unlim_download.py", "unlim_clean.py", "organize.py"):
        assert "mmap_size" not in (root / "core" / fname).read_text(encoding="utf-8").lower()


def test_unlim_worker_caches_and_batch_mark_done(tmp_path, monkeypatch):
    db1 = tmp_path / "u1.db"
    con = sqlite3.connect(db1)
    con.execute(
        "CREATE TABLE unlim_files (file_id TEXT PRIMARY KEY, name TEXT, status TEXT DEFAULT 'pending', "
        "local_path TEXT, error TEXT, worker_id INTEGER, downloaded_at TIMESTAMP)"
    )
    con.commit()
    con.close()

    monkeypatch.setattr(uw, "DB_FILE", str(db1))
    uw._invalidate_schema_cache(str(db1))
    with uw._tx() as c:
        assert "preview_path" not in uw._columns(c)
        assert not uw._has_meta(c)

    uw.ensure_attempts_column()
    with uw._tx() as c:
        assert "preview_path" in uw._columns(c)
        assert uw._has_meta(c)

    # Swap DB_FILE to another DB without preview_path
    db2 = tmp_path / "u2.db"
    con = sqlite3.connect(db2)
    con.execute("CREATE TABLE unlim_files (file_id TEXT PRIMARY KEY, name TEXT, status TEXT DEFAULT 'pending')")
    con.commit()
    con.close()
    monkeypatch.setattr(uw, "DB_FILE", str(db2))
    with uw._tx() as c:
        assert "preview_path" not in uw._columns(c)

    # Batched mark_done collects previews without N+1 queries
    monkeypatch.setattr(uw, "DB_FILE", str(db1))
    pv_dir = tmp_path / utils.PREVIEW_DIRNAME / "_unlim"
    pv_dir.mkdir(parents=True)
    p1 = pv_dir / "1.jpg.jpg"
    p2 = pv_dir / "2.jpg.jpg"
    p1.write_bytes(b"pv1")
    p2.write_bytes(b"pv2")
    monkeypatch.setattr(uw, "EXTRACT_DIR", str(tmp_path / "_unlim"))
    with uw._tx() as c:
        c.executemany(
            "INSERT INTO unlim_files (file_id, name, status, preview_path) VALUES (?, ?, 'in_progress', ?)",
            [("1", "1.jpg", str(p1)), ("2", "2.jpg", str(p2)), ("3", "3.jpg", None)],
        )
    uw.mark_done(["1", "2", "3"])
    assert not p1.exists() and not p2.exists()

    # is_host_dead 2s thread-local cache invalidated on mark_host_dead & clear_dead_hosts
    uw._dead_host_cache().clear()
    uw.mark_host_dead("s10klg.storage.yandex.net", ttl=60)
    calls = {"n": 0}
    real_connect = uw.connect_unlim_db

    def counting_connect(*a, **kw):
        calls["n"] += 1
        return real_connect(*a, **kw)

    monkeypatch.setattr(uw, "connect_unlim_db", counting_connect)
    assert uw.is_host_dead("s10klg.storage.yandex.net") is True
    assert uw.is_host_dead("s10klg.storage.yandex.net") is True
    assert calls["n"] == 1
    uw.mark_host_dead("s10klg.storage.yandex.net", ttl=-1)
    assert uw.is_host_dead("s10klg.storage.yandex.net") is False
    assert calls["n"] == 2
    uw.mark_host_dead("s11klg.storage.yandex.net", ttl=60)
    assert uw.is_host_dead("s11klg.storage.yandex.net") is True
    uc.clear_dead_hosts(str(db1))
    assert uw.is_host_dead("s11klg.storage.yandex.net") is False


def test_unlim_download_save_listed_files_batch(tmp_path, monkeypatch):
    db_path = tmp_path / "unlim.db"
    monkeypatch.setattr(ud, "DB_FILE", str(db_path))
    monkeypatch.setattr(ud, "_tls", __import__("threading").local())
    ud.db_init()
    ud.db().execute(
        "INSERT INTO unlim_files (file_id, name, size, md5, status, trashed_at) "
        "VALUES ('photounlim:/twin.jpg', 'twin.jpg', 0, '00000000000000000000000000000000', 'downloaded', 1.0)"
    )

    items = [
        {"path": "/photounlim/twin.jpg", "name": "twin.jpg", "meta": {"size": 10, "md5": "11111111111111111111111111111111"}},
        {"path": "/photounlim/new.jpg", "name": "new.jpg", "meta": {"size": 20, "md5": "22222222222222222222222222222222"}},
        {"path": "/photounlim/new.jpg", "name": "new.jpg", "meta": {"size": 25, "md5": "22222222222222222222222222222222"}},
        {"path": "/other/ignored.jpg", "name": "ignored.jpg", "meta": {"size": 5}},
    ]
    assert ud.save_listed_files(items) == 1
    rows = {r["file_id"]: dict(r) for r in ud.db().execute("SELECT * FROM unlim_files")}
    assert rows["photounlim:/twin.jpg"]["status"] == "pending"
    assert rows["photounlim:/twin.jpg"]["trashed_at"] is None
    assert rows["/photounlim/new.jpg"]["size"] == 25
    assert "/other/ignored.jpg" not in rows
    ud.close_db()


def test_organize_scandir_and_preloaded_sync(tmp_path):
    root = tmp_path / "sort"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "a.jpg").write_bytes(b"img")
    (root / "sub" / "skip.part").write_bytes(b"tmp")
    (root / utils.PREVIEW_DIRNAME).mkdir()
    (root / utils.PREVIEW_DIRNAME / "pv.jpg").write_bytes(b"pv")

    tree: list = []
    found = organize.scan(str(root), tree)
    assert [os.path.basename(f["path"]) for f in found] == ["a.jpg"]
    assert tree[0][0] == str(root)
    assert any(dp == str(root / "sub") and "skip.part" in fns for dp, _dirs, fns in tree)

    # Preload index + targeted sync
    db_dir = tmp_path / "dbs"
    db_dir.mkdir()
    old_p = str(root / "sub" / "a.jpg")
    new_p = str(root / "Фото" / "a.jpg")
    with State(str(db_dir / "state.db")) as st:
        st.mark_pending("disk:/a.jpg", 3, None)
        st.mark_downloaded("disk:/a.jpg", old_p)

    idx = organize._preload_db_path_index(db_dir)
    # Moving an untracked file does zero DB updates
    n0, ok0 = organize.sync_moved_paths_in_dbs(
        [(str(root / "sub" / "other.jpg"), str(root / "Прочее" / "other.jpg"))],
        db_dir=db_dir, return_status=True, db_index=idx,
    )
    assert (n0, ok0) == (0, True)

    n1, ok1 = organize.sync_moved_paths_in_dbs([(old_p, new_p)], db_dir=db_dir, return_status=True, db_index=idx)
    assert (n1, ok1) == (1, True)
    with State(str(db_dir / "state.db")) as st:
        assert list(st.get_all_downloaded())[0]["local_path"] == new_p


def test_utils_caches_and_yandex_health_snapshot_cache(tmp_path, monkeypatch):
    # sanitize_component cache respects IS_WINDOWS monkeypatch
    long_cyr = "Я" * 200 + ".jpg"
    monkeypatch.setattr(utils, "IS_WINDOWS", True)
    win_out = utils.sanitize_component(long_cyr)
    assert win_out == long_cyr
    monkeypatch.setattr(utils, "IS_WINDOWS", False)
    posix_out = utils.sanitize_component(long_cyr)
    assert len(posix_out.encode("utf-8")) <= utils.MAX_NAME_LEN - 16

    # avoid_case_collision with dir_cache avoids extra listdir
    if utils.CASE_INSENSITIVE_PATHS:
        f1 = tmp_path / "PHOTO.JPG"
        f1.write_bytes(b"1")
        dir_cache: dict[str, set[str]] = {}
        calls = {"n": 0}
        real_listdir = utils.os.listdir

        def counting_listdir(p):
            calls["n"] += 1
            return real_listdir(p)

        monkeypatch.setattr(utils.os, "listdir", counting_listdir)
        assert utils.avoid_case_collision(str(tmp_path / "photo.jpg"), dir_cache=dir_cache).endswith("photo_1.jpg")
        assert utils.avoid_case_collision(str(tmp_path / "PHOTO.JPG"), dir_cache=dir_cache) == str(f1)
        assert calls["n"] == 1

    # HealthMonitor.snapshot cache
    m = yh.HealthMonitor(token_getter=lambda: None, log_path=tmp_path / "health.jsonl")

    class OkSess:
        def get(self, *a, **k):
            return type("R", (), {"status_code": 200})()

        def close(self):
            pass

    m._session = OkSess()
    now = [1000.0]
    monkeypatch.setattr(yh.time, "time", lambda: now[0])
    sum_calls = {"n": 0}
    real_sum = yh.summarize

    def counting_sum(*a, **k):
        sum_calls["n"] += 1
        return real_sum(*a, **k)

    monkeypatch.setattr(yh, "summarize", counting_sum)
    m.snapshot()
    m.snapshot()
    assert sum_calls["n"] == len(yh.PROBES)  # cached within 5s bucket
    now[0] = 1006.0
    m.snapshot()
    assert sum_calls["n"] == 2 * len(yh.PROBES)  # new 5s bucket
    m.probe_once()
    m.snapshot()
    assert sum_calls["n"] == 3 * len(yh.PROBES)  # invalidated by _sample_seq


def test_text_fmt_helpers():
    assert text_fmt.csv_safe(None) == ""
    assert text_fmt.csv_safe("plain.jpg") == "plain.jpg"
    for prefix in ("=", "+", "-", "@", "\t", "\r", "\n"):
        assert text_fmt.csv_safe(prefix + "cmd") == "'" + prefix + "cmd"
    assert text_fmt.csv_safe("  =SUM(A1)") == "'  =SUM(A1)"

    assert text_fmt.plural(1, "файл", "файла", "файлов") == "файл"
    assert text_fmt.plural(2, "файл", "файла", "файлов") == "файла"
    assert text_fmt.plural(5, "файл", "файла", "файлов") == "файлов"
    assert text_fmt.plural(11, "файл", "файла", "файлов") == "файлов"
    assert text_fmt.plural(14, "файл", "файла", "файлов") == "файлов"
    assert text_fmt.plural(21, "файл", "файла", "файлов") == "файл"
    assert text_fmt.plural(-2, "файл", "файла", "файлов") == "файла"

    expected = float(calendar.timegm((2026, 10, 15, 12, 30, 45, 0, 0, 0)))
    assert text_fmt.utc_ts("2026-10-15 12:30:45") == expected
    assert text_fmt.utc_ts("2026-10-15T12:30:45") == expected
    assert text_fmt.utc_ts("2026-10-15T12:30:45Z") == expected
    assert text_fmt.utc_ts("") is None
    assert text_fmt.utc_ts(None) is None
    assert text_fmt.utc_ts("not-a-timestamp") is None
