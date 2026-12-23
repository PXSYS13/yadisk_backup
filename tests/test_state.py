"""Тесты SQLite-трекера прогресса."""

import os
import time

import pytest

from state import FOLDER_SKIP_MARKER, State
from utils import CASE_INSENSITIVE_PATHS, _short_hash, legacy_local_path


@pytest.fixture()
def st(tmp_path):
    s = State(str(tmp_path / "state.db"))
    yield s
    s.close()


def test_mark_pending_and_stats(st):
    st.mark_pending("disk:/a.jpg", 100, "md5a")
    st.mark_pending("disk:/b.jpg", 200, None)
    stats = st.get_stats()
    assert stats["pending"] == 2
    assert stats["total"] == 2
    assert stats["bytes_total"] == 300
    assert stats["bytes_downloaded"] == 0


def test_downloaded_file_is_not_reset_by_rescan(st):
    """Повторный scan не должен возвращать скачанный файл в очередь."""
    st.mark_pending("disk:/a.jpg", 100, "md5a")
    st.mark_downloaded("disk:/a.jpg", "C:/out/a.jpg")
    st.mark_pending("disk:/a.jpg", 100, "md5a")
    assert st.get_stats()["pending"] == 0
    assert st.get_stats()["downloaded"] == 1


def test_md5_is_kept_when_api_returns_none(st):
    st.mark_pending("disk:/a.jpg", 100, "md5a")
    st.mark_pending("disk:/a.jpg", 100, None)
    row = next(iter(st.get_pending()))
    assert row["md5"] == "md5a"


def test_failed_then_retry(st):
    st.mark_pending("disk:/a.jpg", 100, None)
    st.mark_failed("disk:/a.jpg", "network died")
    assert st.get_stats()["failed"] == 1
    assert st.reset_failed_to_pending() == 1
    assert st.get_stats()["pending"] == 1
    assert next(iter(st.get_failed()), None) is None


def test_downloaded_and_skipped_count_as_done(st):
    st.mark_pending("disk:/a.jpg", 100, None)
    st.mark_pending("disk:/b.jpg", 50, None)
    st.mark_downloaded("disk:/a.jpg", "C:/out/a.jpg")
    st.mark_skipped("disk:/b.jpg", "C:/out/b.jpg")
    stats = st.get_stats()
    assert stats["bytes_downloaded"] == 150
    assert len(list(st.get_all_downloaded())) == 2


def test_saved_bytes_do_not_include_what_was_never_downloaded(st):
    """«Объём скачано» прибавлял снятое выбором и дубли: невыбранный архив на 7 ТБ числился скачанным."""
    st.mark_pending_batch([("disk:/a.jpg", 100, None), ("disk:/found.jpg", 50, None),
                           ("disk:/off.mkv", 7000, None), ("disk:/twin.jpg", 100, None)])
    st.mark_downloaded("disk:/a.jpg", "C:/out/a.jpg")
    st.mark_skipped("disk:/found.jpg", "C:/out/found.jpg")
    for name, mark in (("off.mkv", FOLDER_SKIP_MARKER), ("twin.jpg", "duplicate (md5 match)")):
        st._conn().execute("UPDATE files SET status='skipped', error=? WHERE remote_path=?", (mark, f"disk:/{name}"))
    stats = st.get_stats()
    assert (stats["bytes_downloaded"], stats["bytes_total"], stats["skipped"]) == (150, 7250, 3)


def test_error_is_truncated(st):
    st.mark_pending("disk:/a.jpg", 1, None)
    st.mark_failed("disk:/a.jpg", "x" * 5000)
    row = next(iter(st.get_failed()))
    assert len(row["error"]) == 2000


def test_downloaded_at_is_written(st):
    st.mark_pending("disk:/a.jpg", 1, None)
    st.mark_downloaded("disk:/a.jpg", "C:/out/a.jpg")
    row = next(iter(st.get_all_downloaded()))
    assert row["local_path"] == "C:/out/a.jpg"


def test_existing_remote_paths(st):
    st.mark_pending("disk:/a.jpg", 1, None)
    st.mark_pending("disk:/b.jpg", 1, None)
    assert st.get_existing_remote_paths() == {"disk:/a.jpg", "disk:/b.jpg"}


def test_context_manager(tmp_path):
    db_path = str(tmp_path / "cm_test.db")
    with State(db_path) as s:
        s.mark_pending("disk:/test.jpg", 123, "md5")
        assert s.get_stats()["pending"] == 1
    # After exit, connections should be closed
    assert len(s._all_conns) == 0


def test_changed_md5_resets_downloaded_to_pending(st):
    """Файл отредактирован на Диске — бэкап должен догнать новую версию."""
    st.mark_pending("disk:/a.jpg", 100, "md5-old")
    st.mark_downloaded("disk:/a.jpg", "C:/out/a.jpg")
    st.mark_pending("disk:/a.jpg", 120, "md5-new")
    row = next(iter(st.get_pending()))
    assert row["remote_path"] == "disk:/a.jpg"
    assert row["md5"] == "md5-new"
    assert row["local_path"] == "C:/out/a.jpg"  # путь сохранён — перекачаем на то же место


def test_changed_md5_resets_file_found_on_disk_to_pending(st):
    """Найденный при докачке (skipped без ошибки) — та же скачанная копия: новая версия на Диске
    возвращает его в очередь, а не остаётся старой навсегда."""
    st.mark_pending("disk:/a.jpg", 100, "md5-old")
    st.mark_skipped("disk:/a.jpg", "C:/out/a.jpg")
    st.mark_pending("disk:/a.jpg", 120, "md5-new")
    row = next(iter(st.get_pending()))
    assert (row["remote_path"], row["size"], row["md5"]) == ("disk:/a.jpg", 120, "md5-new")
    # Без изменений — остаётся найденным
    st.mark_skipped("disk:/a.jpg", "C:/out/a.jpg")
    st.mark_pending("disk:/a.jpg", 120, "md5-new")
    assert st.get_stats()["skipped"] == 1


def test_pending_reader_survives_a_write_from_another_process(st, tmp_path):
    """Скачивание читает очередь, пока «Повторить ошибки» в Web UI пишет в ту же базу.

    Открытый на всё скачивание SELECT держал снимок базы: после чужой записи каждая
    запись скачивания падала с «database is locked».
    """
    import sqlite3

    import state as state_mod

    st.mark_pending_batch([(f"disk:/f{i:04d}.bin", i, None) for i in range(state_mod.PENDING_CHUNK + 50)])
    st.mark_pending("disk:/failed.bin", 1, None)
    st.mark_failed("disk:/failed.bin", "server_50x | x")
    pending = st.get_pending()
    first = next(pending)
    other = sqlite3.connect(st.db_path, timeout=5)
    with other:
        other.execute("UPDATE files SET status='pending', error=NULL WHERE status='failed'")
    other.close()
    st.mark_downloaded(first["remote_path"], "/out/" + first["remote_path"])
    rest = [r["remote_path"] for r in pending]
    assert len(rest) == state_mod.PENDING_CHUNK + 49  # все, кроме первого; порции стыкуются без потерь
    assert first["remote_path"] not in rest


def _rows(st):
    return {r["remote_path"]: dict(r) for r in st._conn().execute("SELECT * FROM files")}


def test_listed_again_file_forgets_a_stale_error(tmp_path):
    """Файл вернули из Корзины или заменили на Диске, а в базе оставалась прежняя ошибка: он не
    скачивался, пока человек не нажмёт «Повторить». Теперь строка после сбора списка — ровно
    такая же, как после этой кнопки."""
    listed = [("disk:/gone.jpg", 5, "a" * 32), ("disk:/fixed.jpg", 5, "b" * 32), ("disk:/same.jpg", 5, "c" * 32)]

    def failed(name):
        st = State(str(tmp_path / name))
        st.mark_pending_batch(listed)
        for remote, *_ in listed:
            st.mark_deferred(remote, "s1klg.storage.yandex.net", "сервер хранения молчал")
        st.mark_failed("disk:/gone.jpg", "PathNotFound: 404")
        st.mark_failed("disk:/fixed.jpg", "bad_file | размер не сошёлся")
        st.mark_failed("disk:/same.jpg", "bad_file | размер не сошёлся")
        return st

    with failed("relisted.db") as st, failed("retried.db") as by_button:
        st.mark_pending_batch([listed[0], ("disk:/fixed.jpg", 7, "b" * 32), listed[2]])
        by_button.reset_failed_to_pending()
        got, want = _rows(st), _rows(by_button)
        assert got["disk:/gone.jpg"] == want["disk:/gone.jpg"]
        assert got["disk:/fixed.jpg"] == {**want["disk:/fixed.jpg"], "size": 7}
        assert (got["disk:/same.jpg"]["status"], st.get_deferred_stats()["files"]) == ("failed", 0)


def test_new_content_does_not_wait_for_the_old_server(st):
    """Отложенный файл заменили на Диске: новая версия лежит на другом сервере, а база помнила
    прежний, молчащий, и файл откладывался без единой попытки."""
    host = "s1klg.storage.yandex.net"
    st.mark_pending("disk:/a.jpg", 5, "old")
    st.mark_deferred("disk:/a.jpg", host, "сервер хранения не отвечает")
    st.mark_pending("disk:/a.jpg", 5, "old")
    row = _rows(st)["disk:/a.jpg"]
    assert (row["storage_host"], row["error"][:12]) == (host, "storage_down")
    st.mark_pending("disk:/a.jpg", 6, "new")
    row = _rows(st)["disk:/a.jpg"]
    assert (row["status"], row["error"], row["storage_host"]) == ("pending", None, None)


def test_category_skipped_is_not_resurrected_by_rescan(st):
    st.mark_pending("disk:/doc.pdf", 10, "m1")
    st._conn().execute("UPDATE files SET status='skipped', error='not in selected categories'")
    st.mark_pending("disk:/doc.pdf", 10, "m2")
    assert st.get_stats()["skipped"] == 1


def test_assign_local_paths_follows_new_download_dir(st, tmp_path):
    st.mark_pending_batch([("disk:/a.jpg", 1, None), ("disk:/b.jpg", 1, None)])
    old_dir = str(tmp_path / "old")
    new_dir = str(tmp_path / "new")
    st.assign_local_paths(old_dir)
    st.mark_downloaded("disk:/a.jpg", str(tmp_path / "old" / "a.jpg"))

    st.assign_local_paths(new_dir)
    rows = {r["remote_path"]: r["local_path"] for r in st._conn().execute("SELECT remote_path, local_path FROM files")}
    assert rows["disk:/b.jpg"].startswith(new_dir)   # pending переназначен в новую папку
    assert rows["disk:/a.jpg"].startswith(old_dir)   # скачанный остаётся где лежит


def _local_paths(st):
    return {r["remote_path"]: r["local_path"]
            for r in st._conn().execute("SELECT remote_path, local_path FROM files")}


def test_assign_keeps_file_names_in_cleaned_folder(st, tmp_path):
    out = str(tmp_path / "out")
    rp = "disk:/Встреча: итоги/Words/SomeDox.docx"
    st.mark_pending(rp, 1, None)
    st.assign_local_paths(out)
    assert _local_paths(st)[rp] == os.path.join(out, "Встреча_ итоги", "Words", "SomeDox.docx")


@pytest.mark.parametrize("order", [("disk:/a:b/x.txt", "disk:/a_b/x.txt"),
                                   ("disk:/a_b/x.txt", "disk:/a:b/x.txt")])
def test_assign_gives_clean_name_to_the_valid_path(st, tmp_path, order):
    """«a:b/x.txt» и «a_b/x.txt» ложатся в одну папку a_b: чистое имя — у пути, который не чистили,
    хотя ':' сортируется раньше '_'."""
    out = str(tmp_path / "out")
    for rp in order:
        st.mark_pending(rp, 1, None)
    st.assign_local_paths(out)
    rows = _local_paths(st)
    assert rows["disk:/a_b/x.txt"] == os.path.join(out, "a_b", "x.txt")
    assert rows["disk:/a:b/x.txt"] == os.path.join(out, "a_b", f"x_{_short_hash('disk:/a:b/x.txt')}.txt")


def test_assign_keeps_already_assigned_hashed_path(st, tmp_path):
    """Путь, назначенный до 2.3.1 (с хешем), не пересчитывается: файл не переедет на новое место."""
    out = str(tmp_path / "out")
    rp = "disk:/Встреча: итоги/SomeDox.docx"
    old = legacy_local_path(out, rp)
    st.mark_pending(rp, 1, None)
    st._conn().execute("UPDATE files SET local_path=? WHERE remote_path=?", (old, rp))
    st.assign_local_paths(out)
    assert _local_paths(st)[rp] == old


def test_assign_downloaded_twin_forces_hash(st, tmp_path):
    out = str(tmp_path / "out")
    st.mark_pending("disk:/a_b/x.txt", 1, None)
    st.mark_downloaded("disk:/a_b/x.txt", os.path.join(out, "a_b", "x.txt"))
    st.mark_pending("disk:/a:b/x.txt", 1, None)
    st.assign_local_paths(out)
    assert _local_paths(st)["disk:/a:b/x.txt"] == \
        os.path.join(out, "a_b", f"x_{_short_hash('disk:/a:b/x.txt')}.txt")


@pytest.mark.parametrize("file,in_folder", [
    ("disk:/a_b", "disk:/a:b/x.jpg"),  # папку «a:b» пришлось чистить, и она тоже стала a_b
    pytest.param("disk:/проект", "disk:/Проект/x.jpg", marks=pytest.mark.skipif(
        not CASE_INSENSITIVE_PATHS, reason="имена различаются регистром: на Linux это разные файлы")),
])
@pytest.mark.parametrize("assigned_before", [False, True])
def test_file_never_takes_the_place_of_a_folder(st, tmp_path, file, in_folder, assigned_before):
    """Файл ложился на место папки, и все файлы этой папки потом падали. Назначение, которое
    успела сделать прежняя версия, пересчитывается."""
    out = str(tmp_path / "out")
    folder = os.path.join(out, in_folder.split("/")[1].replace(":", "_"))
    st.mark_pending_batch([(file, 1, None), (in_folder, 1, None)])
    if assigned_before:
        st._conn().executemany("UPDATE files SET local_path=? WHERE remote_path=?", [
            (os.path.join(out, file.split("/")[1]), file), (os.path.join(folder, "x.jpg"), in_folder)])
    st.assign_local_paths(out)
    rows = _local_paths(st)
    assert rows[in_folder] == os.path.join(folder, "x.jpg")
    assert rows[file] == os.path.join(out, f"{file.split('/')[1]}_{_short_hash(file)}")


def test_place_taken_by_another_copy_is_not_reused(st, tmp_path):
    """«Сортировка» переложила «Работа/Договор.pdf» в «Документы», на место, назначенное другому
    файлу очереди: тот скачался бы поверх."""
    out = str(tmp_path / "out")
    place = os.path.join(out, "Документы", "Договор.pdf")
    st.mark_pending_batch([("disk:/Работа/Договор.pdf", 1, None), ("disk:/Документы/Договор.pdf", 1, None)])
    st.assign_local_paths(out)
    assert _local_paths(st)["disk:/Документы/Договор.pdf"] == place
    st.mark_downloaded("disk:/Работа/Договор.pdf", place)
    st.assign_local_paths(out)
    assert _local_paths(st)["disk:/Документы/Договор.pdf"] == os.path.join(
        out, "Документы", f"Договор_{_short_hash('disk:/Документы/Договор.pdf')}.pdf")


def _saved_in_place_of_folder(st, out, *, status="downloaded", dated=None):
    """База прежней версии: файл a_b скачан на место папки, в которой ещё ждут фото."""
    place = os.path.join(out, "a_b")
    os.makedirs(out)
    with open(place, "wb") as f:
        f.write(b"notes")
    st.mark_pending_batch([("disk:/a_b", 5, "a" * 32), ("disk:/a:b/x.jpg", 1, None)])
    st.mark_downloaded("disk:/a_b", place, dated=dated)
    st._conn().execute("UPDATE files SET local_path=? WHERE remote_path='disk:/a:b/x.jpg'",
                       (os.path.join(place, "x.jpg"),))
    if status == "pending":  # на Диске вышла новая версия, старая копия лежит на прежнем месте
        st.mark_pending("disk:/a_b", 70, "b" * 32)
    return place, f"{place}_{_short_hash('disk:/a_b')}"


@pytest.mark.parametrize("status", ["downloaded", "pending"])
def test_our_file_gives_way_to_a_folder(st, tmp_path, status):
    """База от прежней версии: наш файл лежит на месте папки, и её фото не скачать. Программа сама
    даёт ему имя с хешем и запоминает новое место."""
    out = str(tmp_path / "out")
    now = time.time()
    place, moved = _saved_in_place_of_folder(st, out, status=status, dated=now)
    st.assign_local_paths(out)
    assert os.listdir(out) == [os.path.basename(moved)]
    with open(moved, "rb") as f:
        assert f.read() == b"notes"
    rows = _rows(st)
    assert (rows["disk:/a_b"]["local_path"], rows["disk:/a_b"]["status"]) == (moved, status)
    assert rows["disk:/a:b/x.jpg"]["local_path"] == os.path.join(place, "x.jpg")


def test_give_way_survives_a_stop_between_the_rename_and_the_database(st, tmp_path):
    """Файл уже переименован, а записать это не успели (выключили компьютер): следующий запуск
    узнаёт его по имени с хешем и размеру."""
    out = str(tmp_path / "out")
    place, moved = _saved_in_place_of_folder(st, out)
    os.rename(place, moved)
    st.assign_local_paths(out)
    assert _rows(st)["disk:/a_b"]["local_path"] == moved
    assert os.listdir(out) == [os.path.basename(moved)]


@pytest.mark.parametrize("change", ["размер", "дата"])
def test_edited_file_in_place_of_a_folder_is_left_to_the_person(st, tmp_path, change):
    out = str(tmp_path / "out")
    place, _moved = _saved_in_place_of_folder(st, out, dated=time.time())
    if change == "размер":
        with open(place, "ab") as f:
            f.write(b" and my edits")
    else:
        os.utime(place, (1_500_000_000, 1_500_000_000))
    st.assign_local_paths(out)
    assert os.listdir(out) == ["a_b"]
    assert _rows(st)["disk:/a_b"]["local_path"] == place


def test_assign_reuses_file_saved_under_old_name(st, tmp_path):
    """После «Забыть список файлов» файл под именем до 2.3.1 узнаётся, а не качается второй раз."""
    out = str(tmp_path / "out")
    saved, fresh = "disk:/Встреча: итоги/SomeDox.docx", "disk:/Встреча: итоги/New.docx"
    old = legacy_local_path(out, saved)
    os.makedirs(os.path.dirname(old))
    with open(old, "wb") as f:
        f.write(b"x")
    st.mark_pending_batch([(saved, 1, None), (fresh, 1, None)])
    st.assign_local_paths(out)
    rows = _local_paths(st)
    assert rows[saved] == old
    assert rows[fresh] == os.path.join(out, "Встреча_ итоги", "New.docx")  # файла нет — новое имя


def test_too_long_names_from_old_versions_are_reassigned(st, tmp_path):
    """2.7.4 и раньше назначали имя длиннее, чем принимает файловая система (255 байт на Linux
    и macOS): такой файл не записывался и падал при каждом запуске. Пока его нет, имя
    пересчитывается; обычные назначения остаются на месте."""
    from utils import MAX_NAME_LEN, name_len

    out = str(tmp_path / "out")
    long_file = "disk:/" + "a" * 300 + ".jpg"
    long_folder = "disk:/" + "b" * 300 + "/x.jpg"
    ok = "disk:/ok.jpg"
    st.mark_pending_batch([(long_file, 1, None), (long_folder, 1, None), (ok, 1, None)])
    old = {long_file: os.path.join(out, "a" * 300 + ".jpg"),
           long_folder: os.path.join(out, "b" * 300, "x.jpg"),
           ok: os.path.join(out, "ok (старое назначение).jpg")}
    for rp, lp in old.items():
        st._conn().execute("UPDATE files SET local_path=? WHERE remote_path=?", (lp, rp))
    st.assign_local_paths(out)
    rows = _local_paths(st)
    assert rows[ok] == old[ok]
    for rp in (long_file, long_folder):
        assert rows[rp] != old[rp] and rows[rp].startswith(out)
        assert all(name_len(part) <= MAX_NAME_LEN for part in os.path.relpath(rows[rp], out).split(os.sep))


def test_long_name_that_the_filesystem_took_is_kept(st, tmp_path, monkeypatch):
    """Файловая система приняла длинное имя, и файл лежит — назначение остаётся, файл не переедет."""
    import state as state_module

    monkeypatch.setattr(state_module, "MAX_NAME_LEN", 10)  # «длинное» имя, которое ФС всё же приняла
    out = tmp_path / "out"
    out.mkdir()
    saved = out / "длинное имя файла.jpg"
    saved.write_bytes(b"x")
    rp = "disk:/длинное имя файла.jpg"
    st.mark_pending(rp, 1, None)
    st._conn().execute("UPDATE files SET local_path=? WHERE remote_path=?", (str(saved), rp))
    st.assign_local_paths(str(out))
    assert _local_paths(st)[rp] == str(saved)


def test_mark_pending_batch(st):
    items = [
        ("disk:/1.jpg", 100, "md1"),
        ("disk:/2.jpg", 200, "md2"),
        ("disk:/3.jpg", 300, None),
    ]
    st.mark_pending_batch(items)
    stats = st.get_stats()
    assert stats["pending"] == 3
    assert stats["bytes_total"] == 600




def test_disk_modification_time_is_kept_for_the_copy(st):
    """Время изменения на Диске доходит до задачи скачивания; повторный сбор без него его не стирает."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    import downloader

    entry = SimpleNamespace(path="disk:/a.jpg", size=5, md5=None,
                            modified=datetime(2020, 9, 13, 12, 26, 40, tzinfo=timezone.utc))
    batch: list = []
    downloader._register_file(entry, batch, None)
    st.mark_pending_batch(batch)
    st.mark_pending("disk:/a.jpg", 5, None)  # старый формат — без времени
    job = next(downloader._jobs_from_state(st))
    assert job.modified == 1_600_000_000.0 and job.downloaded_at is None


def test_state_init_closes_connection_on_schema_or_pragma_failure(tmp_path, monkeypatch):
    import sqlite3

    import state as state_mod

    closed = []

    class FailingConn:
        row_factory = None

        def execute(self, sql, *args):
            if "PRAGMA foreign_keys" in sql:
                raise sqlite3.OperationalError("boom pragma")
            return self

        def close(self):
            closed.append("pragma")

    monkeypatch.setattr(state_mod.sqlite3, "connect", lambda *a, **kw: FailingConn())
    with pytest.raises(sqlite3.OperationalError, match="boom pragma"):
        State(str(tmp_path / "fail_pragma.db"))
    assert closed == ["pragma"]

    monkeypatch.undo()
    real_init = State._init_schema

    def fail_after_conn(self):
        self._conn()
        raise RuntimeError("schema boom")

    monkeypatch.setattr(State, "_init_schema", fail_after_conn)
    with pytest.raises(RuntimeError, match="schema boom"):
        State(str(tmp_path / "fail_schema.db"))
    monkeypatch.setattr(State, "_init_schema", real_init)
    # Если соединение закрылось корректно, файл можно удалить на Windows без WinError 32
    db_file = tmp_path / "fail_schema.db"
    if db_file.exists():
        db_file.unlink()


def test_save_verify_cache_normalizes_path_keys(st, tmp_path):
    from utils import path_key

    p1 = str(tmp_path / "Dir" / "Photo.JPG")
    p2 = str(tmp_path / "Dir" / "." / "Photo.JPG")
    st.save_verify_cache([(p1, 10, 100, "a" * 32), (p2, 10, 200, "b" * 32)])
    rows = st._conn().execute("SELECT local_path, mtime_ns, md5 FROM verify_cache").fetchall()
    assert len(rows) == 1
    assert rows[0]["local_path"] == path_key(p1)
    assert rows[0]["mtime_ns"] == 200 and rows[0]["md5"] == "b" * 32
