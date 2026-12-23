"""Юнит-тесты фундамента (Волна 0): SQLite WAL state, media_scan, даты EXIF/MP4 и утилиты."""

from __future__ import annotations

import calendar
import contextlib
import os
import sqlite3
import struct
import threading
from pathlib import Path

import pytest

pytest.importorskip("sorter.webapp.manager")  # нужны библиотеки распознавания лиц (extra people)

import numpy as np
from PIL import Image

from sorter import paths
from sorter.media_scan import (
    classify_media_file,
    date_from_filename,
    extract_shot_time_with_source,
    scan_directory,
)
from sorter.state import SorterState, decode_embedding, encode_embedding
from sorter.utils import (
    format_age_ru,
    sanitize_filename,
    sanitize_segment,
    set_file_time,
    validate_dir_safe,
)


def _make_jpeg_with_exif(path: Path, dt_str: str = "2023:07:15 14:30:00") -> None:
    img = Image.new("RGB", (64, 64), color=(120, 180, 200))
    exif = img.getexif()
    exif[0x9003] = dt_str
    exif[0x0132] = dt_str
    img.save(path, format="JPEG", exif=exif)


def _make_minimal_mp4(path: Path, unix_ts: int) -> None:
    """Создаёт минимальный валидный MP4 контейнер (ftyp + moov/mvhd v0)."""
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 512, b"isom")
    mp4_ctime = unix_ts + 2_082_844_800
    mvhd_body = struct.pack(">B3sIIII", 0, b"\x00\x00\x00", mp4_ctime, mp4_ctime, 1000, 5000)
    mvhd = struct.pack(">I4s", 8 + len(mvhd_body), b"mvhd") + mvhd_body
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    path.write_bytes(ftyp + moov)


def _add_face(st: SorterState, media_id: int, person_id: int) -> None:
    vec = np.zeros(512, dtype=np.float32)
    vec[person_id % 512] = 1.0
    face_id = st.replace_faces_for_media(
        media_id,
        [
            {
                "bbox": [0, 0, 50, 50],
                "kps": [[10, 10]] * 5,
                "det_score": 0.99,
                "quality_score": 0.9,
                "embedding": vec,
            }
        ],
    )[0]
    st.set_face_assignments([(face_id, 1, person_id, 1.0, "cluster")])


def test_embedding_roundtrip_normalized() -> None:
    raw = np.arange(512, dtype=np.float32) + 1.0
    blob = encode_embedding(raw)
    assert len(blob) == 512 * 4
    out = decode_embedding(blob)
    assert out.shape == (512,)
    assert abs(float(np.linalg.norm(out)) - 1.0) < 1e-5
    expected = raw / np.linalg.norm(raw)
    assert float(np.dot(out, expected)) > 0.99999


def test_state_media_faces_same_photo_cannot_link_and_merge_undo(tmp_path: Path) -> None:
    with SorterState(tmp_path / "state.db") as st:
        mid, changed = st.upsert_media_file(
            local_path=str(tmp_path / "family.jpg"),
            rel_path="family.jpg",
            source_root=str(tmp_path),
            media_kind="photo",
            size=1234,
            mtime_ns=1_700_000_000_000_000_000,
            partial_hash="abc",
            shot_ts=1_700_000_000.0,
            date_source="exif",
        )
        assert changed is True

        v1 = np.zeros(512, dtype=np.float32)
        v1[0] = 1.0
        v2 = np.zeros(512, dtype=np.float32)
        v2[1] = 1.0
        fids = st.replace_faces_for_media(
            mid,
            [
                {
                    "frame_ms": 0,
                    "bbox": [10, 10, 100, 100],
                    "kps": [[30, 40]] * 5,
                    "det_score": 0.99,
                    "quality_score": 0.9,
                    "est_age": 4.0,
                    "est_gender": 0,
                    "embedding": v1,
                },
                {
                    "frame_ms": 0,
                    "bbox": [120, 10, 210, 100],
                    "kps": [[140, 40]] * 5,
                    "det_score": 0.95,
                    "quality_score": 0.85,
                    "est_age": 32.0,
                    "est_gender": 0,
                    "embedding": v2,
                },
            ],
        )
        assert len(fids) == 2
        cannot_links = st.get_cannot_link_face_pairs()
        assert (min(fids), max(fids)) in cannot_links

        p1 = st.create_person(name="Злата", birth_year=2019, is_named=True)
        p2 = st.create_person(name="", is_named=False)
        st.set_face_assignments(
            [
                (fids[0], 1, p1, 0.99, "cluster"),
                (fids[1], 2, p2, 0.98, "cluster"),
            ]
        )
        st.replace_person_prototypes(
            p1,
            [{"year_bucket": 2023, "face_count": 1, "mean_est_age": 4.0, "centroid": v1}],
        )
        assert len(st.list_prototypes(p1)) == 1

        snap = st.merge_persons(p1, p2)
        assert st.get_person(p2) is None
        assert len(st.list_faces(person_id=p1)) == 2
        assert snap["source_before"]["id"] == p2

        hid = st.push_history("merge", "Объединение", snap)
        last = st.get_last_undoable()
        assert last is not None and last["id"] == hid
        st.mark_history_undone(hid)
        assert st.get_last_undoable() is None

        stats = st.get_stats()
        assert stats["media_total"] == 1
        assert stats["faces_active"] == 2
        assert stats["persons_named"] == 1


def test_media_scan_exif_mp4_filename_and_incremental(tmp_path: Path) -> None:
    src = tmp_path / "photos"
    sub = src / "2023"
    sub.mkdir(parents=True)

    jpg = sub / "IMG_0001.jpg"
    _make_jpeg_with_exif(jpg, "2023:07:15 14:30:00")

    mp4_ts = int(calendar.timegm((2024, 3, 20, 10, 0, 0)))
    mp4 = sub / "clip.mp4"
    _make_minimal_mp4(mp4, mp4_ts)

    png_by_name = src / "PXL_20220509_081500.png"
    Image.new("RGB", (32, 32), color=(255, 0, 0)).save(png_by_name, format="PNG")

    # Поддельный jpg (текст внутри) должен отброситься по magic bytes
    fake = src / "broken.jpg"
    fake.write_text("not a jpeg", encoding="utf-8")

    # Служебный каталог .git должен пропускаться
    git_dir = src / ".git"
    git_dir.mkdir()
    _make_jpeg_with_exif(git_dir / "ignored.jpg")

    ts_jpg, src_jpg = extract_shot_time_with_source(str(jpg), "photo")
    assert src_jpg == "exif"
    assert ts_jpg == float(calendar.timegm((2023, 7, 15, 14, 30, 0)))

    ts_mp4, src_mp4 = extract_shot_time_with_source(str(mp4), "video")
    assert src_mp4 == "mvhd"
    assert ts_mp4 == float(mp4_ts)

    ts_png, src_png = extract_shot_time_with_source(str(png_by_name), "photo")
    assert src_png == "filename"
    assert ts_png == date_from_filename("PXL_20220509_081500.png")

    assert not classify_media_file(str(fake), fake.stat().st_size).accepted

    with SorterState(tmp_path / "scan.db") as st:
        s1 = scan_directory(str(src), st)
        assert s1.discovered == 3
        assert s1.photos == 2
        assert s1.videos == 1
        assert s1.new_or_changed == 3
        assert s1.unsupported_skipped == 1

        for row in st.list_media():
            st.mark_media_scanned(int(row["id"]))

        # Повторный скан без изменений ничего не пересканирует
        s2 = scan_directory(str(src), st)
        assert s2.discovered == 3
        assert s2.new_or_changed == 0
        assert s2.unchanged_skipped == 3


def test_utils_sanitize_security_and_file_time(tmp_path: Path) -> None:
    assert sanitize_segment("CON") == "CON_"
    assert sanitize_segment("  Злата / 2024..  ") == "Злата _ 2024"
    assert sanitize_filename("NUL.jpg") == "NUL_.jpg"
    assert format_age_ru(0) == "до 1 года"
    assert format_age_ru(1) == "1 год"
    assert format_age_ru(4) == "4 года"
    assert format_age_ru(7) == "7 лет"

    with pytest.raises(ValueError):
        validate_dir_safe(r"\\server\share\photos")
    with pytest.raises(ValueError):
        validate_dir_safe("bad\x00path")

    f = tmp_path / "sample.bin"
    f.write_bytes(b"hello")
    target_ts = float(calendar.timegm((2021, 6, 1, 12, 0, 0)))
    assert set_file_time(str(f), target_ts, created=target_ts) is True
    assert abs(os.stat(f).st_mtime - target_ts) <= 2.0

    old_data = paths.DATA_DIR
    try:
        paths.configure_data_dir(tmp_path / "data")
        paths.ensure_runtime_dirs()
        assert paths.MODELS_DIR.is_dir()
        assert paths.CROPS_DIR.is_dir()
    finally:
        paths.configure_data_dir(old_data)


def test_upsert_media_file_change_resets_sha256_and_deletes_faces(tmp_path: Path) -> None:
    """C2: изменение size/mtime_ns в upsert_media_file сбрасывает sha256 и удаляет устаревшие лица."""
    with SorterState(tmp_path / "c2.db") as st:
        img_path = str(tmp_path / "changed.jpg")
        mid, changed = st.upsert_media_file(
            local_path=img_path,
            rel_path="changed.jpg",
            source_root=str(tmp_path),
            media_kind="photo",
            size=1000,
            mtime_ns=1_700_000_000_000_000_000,
            partial_hash="h1",
            shot_ts=1_700_000_000.0,
            date_source="exif",
            scan_status="scanned",
        )
        assert changed is True
        st.update_media_sha256(mid, "deadbeef" * 8)

        v1 = np.zeros(512, dtype=np.float32)
        v1[0] = 1.0
        v2 = np.zeros(512, dtype=np.float32)
        v2[1] = 1.0
        fids = st.replace_faces_for_media(
            mid,
            [
                {
                    "frame_ms": 0,
                    "bbox": [0, 0, 50, 50],
                    "kps": [[10, 10]] * 5,
                    "det_score": 0.99,
                    "quality_score": 0.9,
                    "embedding": v1,
                },
                {
                    "frame_ms": 0,
                    "bbox": [60, 0, 110, 50],
                    "kps": [[70, 10]] * 5,
                    "det_score": 0.98,
                    "quality_score": 0.85,
                    "embedding": v2,
                },
            ],
        )
        pid = st.create_person(name="Тест", is_named=True, cover_face_id=fids[0])
        assert st.get_cannot_link_face_pairs()

        # Файл изменился по размеру -> sha256 очищается, лица и их constraints удаляются атомарно
        mid2, changed2 = st.upsert_media_file(
            local_path=img_path,
            rel_path="changed.jpg",
            source_root=str(tmp_path),
            media_kind="photo",
            size=2048,
            mtime_ns=1_700_000_000_000_000_000,
            partial_hash="h2",
            shot_ts=1_700_000_000.0,
            date_source="exif",
            scan_status="pending",
        )
        assert mid2 == mid
        assert changed2 is True
        row = st.get_media(mid)
        assert row is not None
        assert row["sha256"] == ""
        assert st.list_faces(media_id=mid) == []
        assert st.get_cannot_link_face_pairs() == set()
        person = st.get_person(pid)
        assert person is not None and person["cover_face_id"] is None

        # Повторный тест на изменение только mtime_ns
        st.update_media_sha256(mid, "cafebabe" * 8)
        st.replace_faces_for_media(
            mid,
            [
                {
                    "frame_ms": 0,
                    "bbox": [0, 0, 50, 50],
                    "kps": [[10, 10]] * 5,
                    "det_score": 0.99,
                    "quality_score": 0.9,
                    "embedding": v1,
                }
            ],
        )
        st.mark_media_scanned(mid)
        _, changed3 = st.upsert_media_file(
            local_path=img_path,
            rel_path="changed.jpg",
            source_root=str(tmp_path),
            media_kind="photo",
            size=2048,
            mtime_ns=1_700_000_999_000_000_000,
            partial_hash="h3",
            shot_ts=1_700_000_000.0,
            date_source="exif",
            scan_status="pending",
        )
        assert changed3 is True
        row3 = st.get_media(mid)
        assert row3 is not None and row3["sha256"] == ""
        assert st.list_faces(media_id=mid) == []


def test_sorter_state_closes_connection_on_pragma_or_schema_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H14: при ошибке PRAGMA или _init_schema SQLite-соединение гарантированно закрывается."""
    import sqlite3

    closed_flags: list[bool] = []

    class _FailPragmaConn:
        row_factory = None

        def execute(self, sql: str, *_a: object, **_kw: object) -> object:
            if "PRAGMA" in sql:
                raise sqlite3.OperationalError("disk I/O error")
            return self

        def close(self) -> None:
            closed_flags.append(True)

    monkeypatch.setattr("sorter.state.sqlite3.connect", lambda *_a, **_kw: _FailPragmaConn())
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        SorterState(tmp_path / "fail_pragma.db")
    assert closed_flags == [True]


def test_validate_dir_safe_policy_reserved_names_and_sqlite_disk_error(tmp_path: Path) -> None:
    """H-1, L5, M6: валидация опасных/проектных путей, _WIN_RESERVED и is_sqlite_disk_error."""
    import sqlite3

    from sorter.utils import is_sqlite_disk_error
    from webapp import paths as app_paths

    project_dir = app_paths.PROJECT
    for bad in (
        "C:\\",
        "C:\\Windows",
        os.path.expanduser("~"),
        str(project_dir),
        str(project_dir / "webapp"),
        str(project_dir.parent),
        "relative/photos",
        r"\\server\share\photos",
        r"\\.\pipe\test",
    ):
        with pytest.raises(ValueError):
            validate_dir_safe(bad)

    # tmp_path и PROJECT/downloads разрешены
    assert validate_dir_safe(str(tmp_path / "photos"))
    assert validate_dir_safe(str(project_dir / "downloads"))
    assert validate_dir_safe(str(project_dir / "downloads" / "sub"))

    # L5: расширенный набор зарезервированных имён из utils._WIN_RESERVED
    assert sanitize_segment("COM0") == "COM0_"
    assert sanitize_segment("CONIN$") == "CONIN$_"

    # M6: database is locked — не дисковая ошибка
    assert is_sqlite_disk_error(sqlite3.OperationalError("database is locked")) is False
    assert is_sqlite_disk_error(sqlite3.OperationalError("database or disk is full")) is True


def test_sorter_mp4_box_loop_capped_at_max_boxes(tmp_path: Path) -> None:
    """M11: _read_mp4_mvhd_time ограничивает обход атомов MAX_MP4_BOXES."""
    from sorter.media_scan import MAX_MP4_BOXES, _read_mp4_mvhd_time

    mp4 = tmp_path / "many_boxes.mp4"
    mp4_ts = int(calendar.timegm((2024, 3, 20, 10, 0, 0)))
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 512, b"isom")
    dummy = struct.pack(">I4s", 8, b"free") * (MAX_MP4_BOXES + 10)
    mp4_ctime = mp4_ts + 2_082_844_800
    mvhd_body = struct.pack(">B3sIIII", 0, b"\x00\x00\x00", mp4_ctime, mp4_ctime, 1000, 5000)
    mvhd = struct.pack(">I4s", 8 + len(mvhd_body), b"mvhd") + mvhd_body
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    mp4.write_bytes(ftyp + dummy + moov)

    assert _read_mp4_mvhd_time(str(mp4)) is None


def test_changed_file_date_alone_keeps_found_faces(tmp_path: Path) -> None:
    """Откат переноса, копия диска или облако меняют дату файла — имена и объединения остаются."""
    src = tmp_path / "photos"
    src.mkdir()
    photo = src / "family.jpg"
    _make_jpeg_with_exif(photo)
    with SorterState(tmp_path / "people.db") as st:
        scan_directory(str(src), st)
        mid = int(st.list_media()[0]["id"])
        person = st.create_person(name="Злата", is_named=True)
        _add_face(st, mid, person)
        st.mark_media_scanned(mid)
        st.update_media_sha256(mid, "ab" * 32)

        os.utime(photo, (1_500_000_000, 1_500_000_000))
        summary = scan_directory(str(src), st)
        assert (summary.new_or_changed, summary.unchanged_skipped) == (0, 1)
        row = st.get_media(mid)
        assert row is not None and row["scan_status"] == "scanned"
        assert row["mtime_ns"] == photo.stat().st_mtime_ns
        assert row["sha256"] == ""  # совпало только начало и конец файла: полную сумму считаем заново
        assert [int(f["person_id"]) for f in st.list_faces(media_id=mid)] == [person]

        # Другое содержимое того же размера — другое фото, старые лица к нему не относятся
        content = bytearray(photo.read_bytes())
        content[-10] ^= 0xFF
        photo.write_bytes(bytes(content))
        os.utime(photo, (1_600_000_000, 1_600_000_000))
        assert scan_directory(str(src), st).new_or_changed == 1
        assert st.list_faces(media_id=mid) == []


def test_scan_reads_photos_under_a_wrong_extension(tmp_path: Path) -> None:
    """Мессенджеры и iPhone сохраняют WebP, PNG и HEIC под именем .jpg: Pillow их открывает."""
    src = tmp_path / "photos"
    src.mkdir()
    shot = calendar.timegm((2023, 7, 15, 14, 30, 0))
    for name, fmt in (("webp.jpg", "WEBP"), ("png.jpeg", "PNG"), ("plain.jfif", "JPEG")):
        img = Image.new("RGB", (64, 64), color=(120, 180, 200))
        exif = img.getexif()
        exif[0x0132] = "2023:07:15 14:30:00"
        img.save(src / name, format=fmt, exif=exif)
    with SorterState(tmp_path / "people.db") as st:
        summary = scan_directory(str(src), st)
        rows = {r["rel_path"]: (r["shot_ts"], r["date_source"]) for r in st.list_media()}
    assert (summary.photos, summary.unsupported_skipped) == (3, 0)
    assert rows == dict.fromkeys(("webp.jpg", "png.jpeg", "plain.jfif"), (float(shot), "exif"))


def test_scan_counts_photos_it_cannot_read(tmp_path: Path) -> None:
    """Молча пропущенные RAW и GIF человек счёл бы разложенными."""
    src = tmp_path / "photos"
    (src / "sub").mkdir(parents=True)
    _make_jpeg_with_exif(src / "good.jpg")
    for name in ("a.gif", "b.GIF", "c.gif", "a.cr2", "sub/b.DNG", "a.avif"):
        (src / name).write_bytes(b"0123456789")
    (src / "empty.jpg").write_bytes(b"")
    (src / "broken.png").write_bytes(b"not a picture")
    # Служебные файлы macOS, документы и недокачанное — не фото
    for name in ("._good.jpg", "._a.gif", "notes.txt", "clip.mp4.part"):
        (src / name).write_bytes(b"0123456789")
    with SorterState(tmp_path / "people.db") as st:
        summary = scan_directory(str(src), st)
        assert (summary.discovered, summary.unsupported_skipped) == (1, 12)
        assert dict(summary.unreadable) == {"GIF": 3, "RAW": 2, "AVIF": 1, "повреждённые": 2}
        assert summary.unreadable_text() == (
            "Не умею читать: 8 файлов (GIF, RAW, повреждённые, AVIF) — останутся на месте"
        )
        summary.unreadable.clear()
        assert summary.unreadable_text() == ""
        summary.unreadable["GIF"] = 1
        assert summary.unreadable_text() == "Не умею читать: 1 файл (GIF) — останется на месте"


def test_journal_of_an_old_database_is_upgraded(tmp_path: Path) -> None:
    """Старый журнал остаётся на месте и получает индексы: без них «Сбросить» шёл минутами."""
    db = tmp_path / "people.db"
    with SorterState(db) as st:
        run_id = st.create_sort_run(
            source_dir="src", target_dir="dst", mode="move", effective_mode="move", options={},
            ops=[{"op_type": "move", "src_path": "src/a.jpg", "dst_path": "dst/a.jpg"}],
        )
    with contextlib.closing(sqlite3.connect(db)) as conn:  # журнал в том виде, в каком его создавали раньше
        conn.executescript(
            "CREATE TABLE old_ops AS SELECT * FROM run_operations;"
            "DROP TABLE run_operations;"
            "CREATE TABLE run_operations (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " run_id INTEGER NOT NULL REFERENCES sort_runs(id) ON DELETE CASCADE,"
            " media_id INTEGER REFERENCES media_files(id) ON DELETE SET NULL,"
            " person_id INTEGER REFERENCES persons(id) ON DELETE SET NULL,"
            " op_type TEXT NOT NULL, src_path TEXT NOT NULL, dst_path TEXT NOT NULL,"
            " src_size INTEGER NOT NULL DEFAULT 0, src_sha256 TEXT NOT NULL DEFAULT '',"
            " dst_inode TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',"
            " error TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL);"
            "INSERT INTO run_operations(id, run_id, op_type, src_path, dst_path, status, updated_at)"
            " SELECT id, run_id, op_type, src_path, dst_path, status, updated_at FROM old_ops;"
            "DROP TABLE old_ops;"
        )
    for _ in range(2):  # второй запуск ничего не ломает
        with SorterState(db) as st:
            ops = st.list_run_operations(run_id)
            assert [(op["src_path"], op["status"], op["src_mtime_ns"]) for op in ops] == [
                ("src/a.jpg", "pending", 0)
            ]
            for column in ("media_id", "person_id"):
                steps = st._get_conn().execute(
                    f"EXPLAIN QUERY PLAN SELECT id FROM run_operations WHERE {column} = 1"
                ).fetchall()
                assert any("USING" in str(s["detail"]) and "INDEX" in str(s["detail"]) for s in steps), column


def test_new_database_is_opened_by_several_requests_at_once(tmp_path: Path) -> None:
    """Вкладка открывается несколькими запросами разом: первый из них создаёт базу, остальные его ждут."""
    errors: list[str] = []
    for n in range(20):
        start = threading.Barrier(6)

        def visit(db: Path = tmp_path / f"people{n}.db", start: threading.Barrier = start) -> None:
            start.wait()
            try:
                with SorterState(db) as st:
                    st.get_stats()
            except sqlite3.Error as exc:
                errors.append(str(exc))

        threads = [threading.Thread(target=visit) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == []


def test_database_busy_in_another_window_is_waited_for(tmp_path: Path) -> None:
    db = tmp_path / "people.db"
    other = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    other.execute("CREATE TABLE t(x)")
    other.execute("BEGIN EXCLUSIVE")
    release = threading.Timer(0.3, lambda: other.execute("COMMIT"))
    release.start()
    try:
        with SorterState(db) as st:
            assert st.get_stats()["persons_total"] == 0
    finally:
        release.join()
        other.close()


def test_faces_are_counted_only_inside_the_folder(tmp_path: Path) -> None:
    with SorterState(tmp_path / "people.db") as st:
        people = [st.create_person(name=name, is_named=True) for name in ("Злата", "Мама", "Папа")]
        for rel, person in (("src/a.jpg", 0), ("src/sub/b.jpg", 1), ("src/c.jpg", 1), ("src2/d.jpg", 2)):
            mid, _changed = st.upsert_media_file(
                local_path=str(tmp_path / rel), rel_path=rel, source_root=str(tmp_path), media_kind="photo",
                size=1, mtime_ns=1,
            )
            _add_face(st, mid, people[person])
        st.set_face_rejected(int(st.list_faces()[0]["id"]))
        assert st.count_faces_in_folder(str(tmp_path / "src")) == (2, 1)
        assert st.count_faces_in_folder(str(tmp_path / "src2")) == (1, 1)
        assert st.count_faces_in_folder(str(tmp_path)) == (3, 2)
