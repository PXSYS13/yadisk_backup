"""dedupe.py и watch.py: снятые выбором файлы не считаются ни скачанными, ни «оставленной» копией."""

import dedupe
import watch
from state import FOLDER_SKIP_MARKER, State


def _db(tmp_path):
    st = State(str(tmp_path / "state.db"))
    return st


def test_dedupe_does_not_keep_a_copy_that_will_never_be_downloaded(tmp_path, monkeypatch, capsys):
    """Двойник в невыбранной папке не скачается: файл из выбранной папки не должен стать «дублем»."""
    st = _db(tmp_path)
    md5 = "a" * 32
    st.mark_pending_batch([("disk:/Архив 2019/IMG_0001.JPG", 10, md5), ("disk:/Фотокамера/IMG_0001.JPG", 10, md5)])
    st._conn().execute("UPDATE files SET status='skipped', error=? WHERE remote_path LIKE 'disk:/Архив%'",
                       (FOLDER_SKIP_MARKER,))
    st.close()
    monkeypatch.setattr(dedupe, "DB", str(tmp_path / "state.db"))
    assert dedupe.main() == 0
    with State(str(tmp_path / "state.db")) as st:
        rows = {r["remote_path"]: r["status"] for r in st._conn().execute("SELECT remote_path, status FROM files")}
    assert rows["disk:/Фотокамера/IMG_0001.JPG"] == "pending"


def test_watch_does_not_count_deselected_files_as_done(tmp_path, monkeypatch):
    st = _db(tmp_path)
    st.mark_pending_batch([(f"disk:/off/{i}.jpg", 1, None) for i in range(9)] + [("disk:/on/a.jpg", 1, None)])
    st._conn().execute("UPDATE files SET status='skipped', error=? WHERE remote_path LIKE 'disk:/off/%'",
                       (FOLDER_SKIP_MARKER,))
    st.close()
    monkeypatch.setattr(watch, "DB_FILE", tmp_path / "state.db")
    s = watch.fetch_state()["stats"]
    assert (s["total"], s["skipped"], s["not_selected"], s["pending"]) == (1, 0, 9, 1)


def test_dedupe_missing_db_does_not_create_file_and_case_insensitive_md5(tmp_path, monkeypatch):
    missing = tmp_path / "missing_state.db"
    monkeypatch.setattr(dedupe, "DB", str(missing))
    assert dedupe.main() == 1
    assert not missing.exists()

    st = _db(tmp_path)
    st.mark_pending_batch([
        ("disk:/Фотокамера/a.jpg", 10, "ABCDEF0123456789abcdef0123456789"),
        ("disk:/Другое/a_copy.jpg", 10, "abcdef0123456789abcdef0123456789"),
    ])
    st.close()
    monkeypatch.setattr(dedupe, "DB", str(tmp_path / "state.db"))
    assert dedupe.main() == 0
    with State(str(tmp_path / "state.db")) as st:
        rows = {r["remote_path"]: r["status"] for r in st._conn().execute("SELECT remote_path, status FROM files")}
    assert rows == {"disk:/Фотокамера/a.jpg": "pending", "disk:/Другое/a_copy.jpg": "skipped"}


def test_watch_ignores_only_no_such_column_and_uses_monotonic(tmp_path, monkeypatch):
    import sqlite3

    # Старая БД без колонки storage_host: no such column игнорируется
    old_db = tmp_path / "old.db"
    con = sqlite3.connect(old_db)
    con.executescript(
        "CREATE TABLE files (remote_path TEXT PRIMARY KEY, size INTEGER, status TEXT, error TEXT, downloaded_at TEXT);"
        "INSERT INTO files VALUES ('disk:/a.jpg', 10, 'pending', NULL, NULL);"
    )
    con.commit()
    con.close()
    monkeypatch.setattr(watch, "DB_FILE", old_db)
    data = watch.fetch_state()
    assert "error" not in data and data["stats"]["deferred"] == 0

    # Другая OperationalError (например database is locked) НЕ глотается
    class LockedConn:
        row_factory = None

        def execute(self, sql, *args):
            if "storage_host" in sql:
                raise sqlite3.OperationalError("database is locked")
            return []

        def close(self):
            pass

    monkeypatch.setattr(watch.sqlite3, "connect", lambda *a, **kw: LockedConn())
    err_data = watch.fetch_state()
    assert "error" in err_data and "database is locked" in err_data["error"]
    monkeypatch.undo()

    # watch.main использует time.monotonic(), а не time.time()
    monkeypatch.setattr(watch, "DB_FILE", old_db)
    monkeypatch.setattr(watch, "clear_screen", lambda: None)
    monkeypatch.setattr(
        watch,
        "fetch_state",
        lambda: {
            "stats": {"pending": 0, "downloaded": 1, "skipped": 0, "failed": 0, "total": 1,
                      "bytes_total": 10, "bytes_done": 10, "not_selected": 0, "deferred": 0, "deferred_hosts": 0},
            "recent": [],
            "fail": [],
        },
    )
    mono_calls = []
    monkeypatch.setattr(watch.time, "monotonic", lambda: (mono_calls.append(1), 100.0 + len(mono_calls))[1])
    monkeypatch.setattr(watch.time, "time", lambda: (_ for _ in ()).throw(AssertionError("should not use time.time")))
    assert watch.main() == 0
    assert len(mono_calls) >= 2
