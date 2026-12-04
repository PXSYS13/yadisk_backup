"""Тесты для webapp/year_summary.py — только чтение, приватность и агрегация всех 5 баз."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from public_db import SCHEMA as LINKS_SCHEMA
from state import SCHEMA as DISK_SCHEMA
from unlim_common import UNLIM_SCHEMA
from uploader.state import SCHEMA as UPLOAD_SCHEMA
from webapp import paths, year_summary


def _point_paths_to_tmp(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "DB_FILE", tmp_path / "state.db")
    monkeypatch.setattr(paths, "UNLIM_DB_FILE", tmp_path / "unlim_state.db")
    monkeypatch.setattr(paths, "LINKS_DB_FILE", tmp_path / "links_state.db")
    monkeypatch.setattr(paths, "UPLOAD_DB_FILE", tmp_path / "upload_unlim_state.db")
    monkeypatch.setattr(paths, "PEOPLE_DB_FILE", tmp_path / "people_sorter.db")


def test_year_summary_empty_and_strictly_read_only(monkeypatch, tmp_path):
    """При отсутствии баз возвращается пустая сводка и ни один файл БД не создаётся."""
    _point_paths_to_tmp(monkeypatch, tmp_path)

    res = year_summary.build_year_summary(now=datetime(2026, 12, 20))

    assert res["year"] == 2026
    assert res["next_year"] == 2027
    assert res["has_data"] is False
    assert res["total_files"] == 0
    assert res["total_bytes"] == 0
    assert res["categories"] == []
    assert list(tmp_path.iterdir()) == []


def test_year_summary_january_summarizes_previous_year(monkeypatch, tmp_path):
    """В январе 2027 итоги подводятся за завершившийся 2026 год."""
    _point_paths_to_tmp(monkeypatch, tmp_path)
    res = year_summary.build_year_summary(now=datetime(2027, 1, 7))
    assert res["year"] == 2026
    assert res["next_year"] == 2027


def test_year_summary_aggregates_all_dbs_without_leaking_private_data(monkeypatch, tmp_path):
    """Агрегирует Диск, Безлимит, Ссылки, Загрузки и Людей, не раскрывая имена/пути/URL."""
    _point_paths_to_tmp(monkeypatch, tmp_path)

    secret_file = "СекретныйДоговор_Паспорт_2026.pdf"
    secret_person = "Иван Петров Секретный"
    secret_url = "https://disk.yandex.ru/d/SECRET_TOKEN_XYZ"

    # 1. state.db
    with sqlite3.connect(paths.DB_FILE) as c:
        c.executescript(DISK_SCHEMA)
        c.execute(
            "INSERT INTO files(remote_path, size, status, downloaded_at) VALUES (?, ?, ?, ?)",
            (f"disk:/Личное/{secret_file}", 5_000_000, "downloaded", "2026-11-15T10:00:00"),
        )
        c.execute(
            "INSERT INTO files(remote_path, size, status, downloaded_at) VALUES (?, ?, ?, ?)",
            ("disk:/Фото/img1.jpg", 2_000_000, "downloaded", "2026-11-20T12:00:00"),
        )
        c.execute(
            "INSERT INTO files(remote_path, size, status) VALUES (?, ?, ?)",
            ("disk:/pending.bin", 999_999, "pending"),
        )

    # 2. unlim_state.db
    oldest_ts = datetime(2016, 7, 1, tzinfo=timezone.utc).timestamp()
    with sqlite3.connect(paths.UNLIM_DB_FILE) as c:
        c.executescript(UNLIM_SCHEMA)
        c.execute(
            "INSERT INTO unlim_files(file_id, name, size, mime, status, downloaded_at, file_time) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("u1", "IMG_0001.HEIC", 3_000_000, "image/heic", "downloaded", "2026-12-01T08:00:00", oldest_ts),
        )
        c.execute(
            "INSERT INTO unlim_files(file_id, name, size, mime, status, downloaded_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("u2", "CLIP.MOV", 50_000_000, "video/quicktime", "downloaded", "2026-11-22T09:00:00"),
        )

    # 3. links_state.db
    with sqlite3.connect(paths.LINKS_DB_FILE) as c:
        c.executescript(LINKS_SCHEMA)
        c.execute(
            "INSERT INTO links(id, url, public_url, name) VALUES (1, ?, ?, ?)",
            (secret_url, secret_url, "СекретныйАльбом"),
        )
        c.execute(
            "INSERT INTO link_files(link_id, path, size, status, downloaded_at) VALUES (1, ?, ?, ?, ?)",
            ("/pic.png", 1_000_000, "downloaded", "2026-10-05T14:00:00"),
        )

    # 4. upload_unlim_state.db
    with sqlite3.connect(paths.UPLOAD_DB_FILE) as c:
        c.executescript(UPLOAD_SCHEMA)
        c.execute(
            "INSERT INTO upload_files(local_path, path_key, rel_path, name, size, status, uploaded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("C:/Secret/a.jpg", "k1", "a.jpg", "a.jpg", 4_000_000, "uploaded",
             datetime(2026, 9, 10, tzinfo=timezone.utc).timestamp()),
        )

    # 5. people_sorter.db
    with sqlite3.connect(paths.PEOPLE_DB_FILE) as c:
        c.executescript(
            """
            CREATE TABLE persons (id INTEGER PRIMARY KEY, name TEXT, is_named INTEGER, is_ignored INTEGER);
            CREATE TABLE faces (id INTEGER PRIMARY KEY, is_rejected INTEGER);
            CREATE TABLE media_files (id INTEGER PRIMARY KEY, scan_status TEXT, shot_ts REAL);
            """
        )
        c.execute("INSERT INTO persons VALUES (1, ?, 1, 0)", (secret_person,))
        c.execute("INSERT INTO persons VALUES (2, '', 0, 0)")
        c.execute("INSERT INTO persons VALUES (3, 'Игнор', 0, 1)")
        c.execute("INSERT INTO faces VALUES (1, 0), (2, 0), (3, 1)")
        c.execute(
            "INSERT INTO media_files VALUES (1, 'done', ?)",
            (datetime(2015, 5, 1, tzinfo=timezone.utc).timestamp(),),
        )

    res = year_summary.build_year_summary(now=datetime(2026, 12, 20))

    assert res["has_data"] is True
    assert res["total_files"] == 5  # 2 disk + 2 unlim + 1 link
    assert res["total_bytes"] == 61_000_000
    assert res["sources"]["disk"]["files"] == 2
    assert res["sources"]["unlim"]["files"] == 2
    assert res["sources"]["links"] == {"links": 1, "files": 1, "bytes": 1_000_000, "bytes_text": "977 КБ"}
    assert res["sources"]["uploads"]["files"] == 1
    assert res["sources"]["uploads"]["bytes"] == 4_000_000
    assert res["people"] == {"named": 1, "total_persons": 2, "faces": 2, "scanned_media": 1}
    assert res["highlights"]["largest_file_bytes"] == 50_000_000
    assert res["highlights"]["busiest_month"] == "2026-11"
    assert res["highlights"]["busiest_month_label"] == "Ноябрь 2026"
    assert res["highlights"]["busiest_month_files"] == 3
    assert res["highlights"]["oldest_photo_year"] == 2015
    assert res["highlights"]["first_backup_date"] == "2026-09-10"
    assert res["highlights"]["last_backup_date"] == "2026-12-01"

    # Инвариант приватности: никаких приватных имён, путей или URL в сериализованном JSON
    dumped = json.dumps(res, ensure_ascii=False)
    for secret in (secret_file, secret_person, secret_url, "СекретныйАльбом", "C:/Secret", "IMG_0001"):
        assert secret not in dumped


def test_year_summary_demo_mode_requires_env(monkeypatch, tmp_path):
    """Параметр ?demo=... работает только когда включён YADISK_DEMO=1."""
    _point_paths_to_tmp(monkeypatch, tmp_path)

    monkeypatch.delenv("YADISK_DEMO", raising=False)
    off = year_summary.build_year_summary("downloading")
    assert off["demo"] is False
    assert off["has_data"] is False

    monkeypatch.setenv("YADISK_DEMO", "1")
    on = year_summary.build_year_summary("downloading", now=datetime(2026, 12, 20))
    assert on["demo"] is True
    assert on["has_data"] is True
    assert on["total_files"] > 10_000
    assert on["people"]["named"] == 14


def test_year_summary_tolerates_corrupt_db(monkeypatch, tmp_path):
    """Повреждённая база не роняет сводку — возвращаются нули для этого источника."""
    _point_paths_to_tmp(monkeypatch, tmp_path)
    paths.DB_FILE.write_bytes(b"not a valid sqlite database")
    res = year_summary.build_year_summary(now=datetime(2026, 12, 20))
    assert res["sources"]["disk"]["files"] == 0
    assert res["has_data"] is False


def test_api_year_summary_route_and_headers(monkeypatch, tmp_path):
    """Эндпоинт GET /api/year_summary доступен в webui.app и не перехватывается {source}."""
    from fastapi.testclient import TestClient

    import webui

    _point_paths_to_tmp(monkeypatch, tmp_path)
    monkeypatch.setenv("YADISK_DEMO", "1")
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    resp = client.get("/api/year_summary?demo=done")
    assert resp.status_code == 200
    assert resp.headers.get("x-content-type-options") == "nosniff"
    data = resp.json()
    assert data["demo"] is True
    assert data["has_data"] is True
    assert data["total_files"] > 0


def test_year_summary_counts_clean_skipped_validates_dates_caps_pct_and_caches(monkeypatch, tmp_path):
    """skipped без error считается скачанным; невалидные даты отсекаются; sum(pct)<=100; кеш по DB+WAL."""
    _point_paths_to_tmp(monkeypatch, tmp_path)
    monkeypatch.delenv("YADISK_DEMO", raising=False)

    with sqlite3.connect(paths.DB_FILE) as c:
        c.executescript(DISK_SCHEMA)
        # 995 photo + 6 tiny categories of 1 file each => clamped min 1% pushes raw sum > 100
        rows = [
            (f"disk:/Фото/p{i}.jpg", 100, "downloaded", "2025-02-28T10:00:00", None)
            for i in range(995)
        ]
        # Clean skipped (error IS NULL) MUST be counted; marker-skipped MUST NOT
        rows.append(("disk:/Видео/v.mp4", 200, "skipped", "2025-02-30T10:00:00", None))
        rows.append(("disk:/Документы/d.pdf", 300, "downloaded", "2025-13-01", None))
        rows.append(("disk:/Музыка/m.mp3", 400, "downloaded", None, None))
        rows.append(("disk:/Архивы/a.zip", 500, "downloaded", None, None))
        rows.append(("disk:/Программы/p.exe", 600, "downloaded", None, None))
        rows.append(("disk:/Прочее/x.bin", 700, "downloaded", None, None))
        rows.append(("disk:/Прочее/cat_skip.bin", 9999, "skipped", None, "cat_skip | x"))
        c.executemany(
            "INSERT INTO files(remote_path, size, status, downloaded_at, error) VALUES (?, ?, ?, ?, ?)",
            rows,
        )

    calls = 0
    orig_scan = year_summary._scan_disk_db

    def counting_scan(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_scan(*args, **kwargs)

    monkeypatch.setattr(year_summary, "_scan_disk_db", counting_scan)
    res1 = year_summary.build_year_summary(now=datetime(2026, 12, 20))
    res2 = year_summary.build_year_summary(now=datetime(2026, 12, 20))

    assert res1["total_files"] == 1001
    assert res1["highlights"]["first_backup_date"] == "2025-02-28"
    assert res1["highlights"]["last_backup_date"] == "2025-02-28"
    assert sum(c["pct"] for c in res1["categories"]) <= 100
    assert all(c["pct"] >= 1 for c in res1["categories"])
    assert calls == 1 and res2 == res1

    # Изменение БД сбрасывает кеш
    with sqlite3.connect(paths.DB_FILE) as c:
        c.execute(
            "INSERT INTO files(remote_path, size, status, downloaded_at) VALUES (?, ?, ?, ?)",
            ("disk:/Фото/extra.jpg", 50, "downloaded", "2026-03-01"),
        )
    res3 = year_summary.build_year_summary(now=datetime(2026, 12, 20))
    assert res3["total_files"] == 1002
    assert res3["highlights"]["last_backup_date"] == "2026-03-01"
    assert calls == 2


