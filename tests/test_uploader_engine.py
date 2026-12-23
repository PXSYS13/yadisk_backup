"""Загрузка в Безлимит: что считать загруженным, когда остановиться и что сказать человеку."""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import webapp.paths
from uploader import (
    engine as eng,
    quota_guard,
    remote_index,
    state as st_mod,
    transport_web as tw,
)
from uploader.cookies import (
    AuthExpiredError,
    RateLimitError,
    UnlimApiError,
    YandexUnavailableError,
)
from uploader.quota_guard import PaidSpaceUsedError, QuotaGuardError, QuotaSnapshot
from uploader.state import GONE_ERROR, QUOTA_STOP_KEY, UploadState
from uploader.transport_base import UploadResult
from uploader.transport_web import SessionContext, WebModelsTransport
from uploader.utils import (
    EXIT_INTERRUPTED,
    EXIT_LOCAL_IO,
    EXIT_OK,
    EXIT_OUTAGE,
    EXIT_PARTIAL,
    EXIT_QUOTA_DRIFT,
    CancelledError,
)

MB = 1024 * 1024
LONG_AGO = time.time() - 30 * 86400


def quota(**changes) -> QuotaSnapshot:
    fields = {
        "used": 100 * MB, "disk": 100 * MB, "limit": 10_000 * MB, "free": 9_900 * MB, "trash": 0,
        "photounlim": 0, "actual_photounlim_size": 0, "filesize_limit": 50 * MB, "is_overdrawn": False,
        "conversion_enabled": False, "has_pro_subscription": True, "has_family_subscription": False,
        **changes,
    }
    return QuotaSnapshot(**fields)


def photo(folder: Path, name: str, content: str = "", mtime: float = LONG_AGO) -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8\xff\xe0" + (content or name).encode("utf-8") * 40)
    os.utime(path, (mtime, mtime))
    return path


class Cloud:
    """Безлимит понарошку: список файлов и загрузка, которая кладёт в него новые."""

    name = "fake"

    def __init__(self) -> None:
        self.files: dict[str, tuple[int, str]] = {}
        self.uploads: list[str] = []
        self.reads = 0
        self.quota = quota()
        self.on_upload = lambda row, stop: None  # сбой или задержка для очередной загрузки
        self.on_read = lambda: None

    def upload_file(self, row, *, md5, sha256, on_progress=None, stop_event=None) -> UploadResult:
        self.on_upload(row, stop_event)
        self.uploads.append(row.name)
        path = f"/photounlim/{row.remote_name}"
        self.files[path] = (row.size, md5)
        return UploadResult(outcome="uploaded", remote_id=path, remote_name=row.remote_name)

    def list_into(self, state: UploadState) -> int:
        self.reads += 1
        self.on_read()
        return state.replace_remote_index(
            [(path, path.rsplit("/", 1)[-1], size, md5, None) for path, (size, md5) in self.files.items()],
            read_at=time.time(),
        )


@pytest.fixture
def cloud() -> Cloud:
    return Cloud()


@pytest.fixture
def src(tmp_path: Path) -> Path:
    folder = tmp_path / "Фото"
    folder.mkdir()
    return folder


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> UploadState:
    monkeypatch.setattr(st_mod, "RECONCILE_GRACE_SEC", -1.0)  # только что загруженное тоже сверяем
    monkeypatch.setattr(eng, "FRESH_FILE_SEC", 0.05)
    return UploadState(tmp_path / "queue.db")


def build(cloud: Cloud, state: UploadState, *, uid: str = "1", **options) -> eng.UploadEngine:
    events: list[tuple[str, str]] = []
    engine = eng.UploadEngine(
        state,
        workers=options.pop("workers", 1),
        transport=options.pop("transport", cloud),
        session_ctx=SessionContext(object(), "sk", uid),
        quota_fetcher=lambda: cloud.quota,
        remote_indexer=lambda: cloud.list_into(state),
        on_event=lambda kind, text: events.append((kind, text)),
        **options,
    )
    engine.events = events
    return engine


def said(engine: eng.UploadEngine) -> str:
    return "\n".join(text for _kind, text in engine.events)


def statuses(state: UploadState) -> dict[str, str]:
    return {row["name"]: row["status"] for row in state.list_files()[0]}


# ── Отметка «загружено» сверяется с Безлимитом ──────────────────────────────


def test_photo_deleted_from_unlim_is_shown_and_not_sent_back(cloud, state, src) -> None:
    photo(src, "a.jpg")
    photo(src, "b.jpg")
    assert build(cloud, state).run_once(str(src)).exit_code == EXIT_OK
    del cloud.files["/photounlim/b.jpg"]

    engine = build(cloud, state, refresh_remote_index=True)
    res = engine.run_once(str(src))

    assert sorted(cloud.uploads) == ["a.jpg", "b.jpg"]  # сам обратно не загрузил
    assert statuses(state) == {"a.jpg": "uploaded", "b.jpg": "failed"}
    assert state.list_files(status="failed")[0][0]["error"] == GONE_ERROR
    assert res.exit_code == EXIT_PARTIAL
    assert "больше нет в Безлимите: 1" in res.message and "«Повторить ошибки»" in res.message
    assert "ошибок" not in res.message and "права доступа" not in res.message
    assert "Раньше были в Безлимите, а теперь их там нет: 1 файл" in said(engine)

    # «Повторить ошибки» — человек решил вернуть
    assert state.retry_failed(str(src)) == 1
    assert build(cloud, state).run_once(str(src)).exit_code == EXIT_OK
    assert sorted(cloud.uploads) == ["a.jpg", "b.jpg", "b.jpg"]


def test_photo_returned_from_trash_is_forgiven(cloud, state, src) -> None:
    photo(src, "a.jpg")
    photo(src, "b.jpg")
    build(cloud, state).run_once(str(src))
    kept = cloud.files.pop("/photounlim/b.jpg")
    build(cloud, state, refresh_remote_index=True).run_once(str(src))
    cloud.files["/photounlim/b (1).jpg"] = kept

    assert build(cloud, state, refresh_remote_index=True).run_once(str(src)).exit_code == EXIT_OK
    assert statuses(state)["b.jpg"] == "skipped_remote"
    assert sorted(cloud.uploads) == ["a.jpg", "b.jpg"]


def test_page_shift_does_not_make_a_photo_look_deleted(cloud, state, src) -> None:
    """Пока читали список, удалили чужое фото: соседнее сдвинулось и в первый раз в список не попало."""
    photo(src, "a.jpg")
    photo(src, "b.jpg")
    build(cloud, state).run_once(str(src))
    full = dict(cloud.files)

    def lose_one_first() -> None:
        cloud.files = {k: v for k, v in full.items() if cloud.reads != 2 or not k.endswith("b.jpg")}

    cloud.on_read = lose_one_first
    res = build(cloud, state, refresh_remote_index=True).run_once(str(src))
    assert cloud.reads == 3
    assert res.exit_code == EXIT_OK
    assert statuses(state) == {"a.jpg": "uploaded", "b.jpg": "uploaded"}


def test_empty_list_of_a_full_unlim_is_not_believed(cloud, state, src) -> None:
    photo(src, "a.jpg")
    build(cloud, state).run_once(str(src))
    cloud.files.clear()
    cloud.quota = quota(actual_photounlim_size=70 * MB)
    build(cloud, state, refresh_remote_index=True).run_once(str(src))
    assert statuses(state) == {"a.jpg": "uploaded"}


def test_broken_second_reading_is_repeated_next_time(cloud, state, src) -> None:
    photo(src, "a.jpg")
    photo(src, "b.jpg")
    build(cloud, state).run_once(str(src))
    del cloud.files["/photounlim/b.jpg"]

    def fail_second() -> None:
        if cloud.reads == 3:
            raise YandexUnavailableError("HTTP 500")

    cloud.on_read = fail_second
    assert build(cloud, state, refresh_remote_index=True).run_once(str(src)).exit_code == EXIT_OUTAGE
    assert statuses(state)["b.jpg"] == "uploaded"  # сверка не закончена — выводов не делаем
    assert build(cloud, state).run_once(str(src)).exit_code == EXIT_PARTIAL
    assert statuses(state)["b.jpg"] == "failed"


def test_copy_of_a_deleted_photo_is_not_sent_silently(cloud, state, src) -> None:
    photo(src, "a.jpg", "same")
    build(cloud, state).run_once(str(src))
    cloud.files.clear()
    build(cloud, state, refresh_remote_index=True).run_once(str(src))
    photo(src, "copy.jpg", "same")

    res = build(cloud, state).run_once(str(src))
    assert cloud.uploads == ["a.jpg"]
    assert statuses(state) == {"a.jpg": "failed", "copy.jpg": "failed"}
    assert res.exit_code == EXIT_PARTIAL and "больше нет в Безлимите: 2" in res.message


def test_another_account_starts_from_scratch(cloud, state, src) -> None:
    photo(src, "a.jpg")
    build(cloud, state, uid="1").run_once(str(src))
    cloud.files.clear()  # Безлимит второго аккаунта пуст

    engine = build(cloud, state, uid="2")
    assert engine.run_once(str(src)).exit_code == EXIT_OK
    assert cloud.uploads == ["a.jpg", "a.jpg"]
    assert "Вход выполнен в другой аккаунт" in said(engine)
    build(cloud, state, uid="2").run_once(str(src))
    assert cloud.uploads == ["a.jpg", "a.jpg"]


def test_saved_list_is_read_again_only_when_unlim_changed(cloud, state, src) -> None:
    photo(src, "a.jpg")
    cloud.quota = quota(actual_photounlim_size=500 * MB)
    build(cloud, state).run_once(str(src))
    build(cloud, state).run_once(str(src))
    assert cloud.reads == 1  # ничего не менялось — верим сохранённому списку

    # В Безлимите стало меньше: что-то удалили с телефона. Но не чаще раза в 10 минут
    cloud.quota = quota(actual_photounlim_size=400 * MB)
    build(cloud, state).run_once(str(src))
    assert cloud.reads == 1
    state.set_meta("remote_indexed_at", time.time() - 700)
    build(cloud, state).run_once(str(src))
    assert cloud.reads == 2
    build(cloud, state).run_once(str(src))
    assert cloud.reads == 2

    # «Чистка Безлимита» убрала файлы после того, как список прочитали
    with sqlite3.connect(webapp.paths.UNLIM_DB_FILE) as c:
        c.execute("CREATE TABLE unlim_files (file_id TEXT, trashed_at REAL)")
        c.execute("INSERT INTO unlim_files VALUES ('/photounlim/x.jpg', ?)", (time.time() + 1,))
    c.close()
    build(cloud, state).run_once(str(src))
    assert cloud.reads == 3


def test_moved_photo_keeps_its_mark(cloud, state, src) -> None:
    photo(src, "a.jpg")
    build(cloud, state).run_once(str(src))
    (src / "2024").mkdir()
    shutil.move(src / "a.jpg", src / "2024" / "a.jpg")

    build(cloud, state).run_once(str(src))
    rows, total = state.list_files()
    assert total == 1 and rows[0]["status"] == "uploaded"
    assert rows[0]["rel_path"] == os.path.join("2024", "a.jpg")
    assert cloud.uploads == ["a.jpg"]


# ── Защита обычного Диска ───────────────────────────────────────────────────


def fill_paid_disk(_row, _stop) -> None:
    raise PaidSpaceUsedError("Яндекс положил файл на обычный Диск")


def test_guard_stop_is_remembered_until_space_is_freed(cloud, state, src) -> None:
    photo(src, "a.jpg")
    cloud.on_upload = fill_paid_disk
    assert build(cloud, state).run_once(str(src)).exit_code == EXIT_QUOTA_DRIFT

    cloud.on_upload = lambda row, stop: None
    cloud.quota = quota(used=103 * MB)
    res = build(cloud, state).run_once(str(src))
    assert res.exit_code == EXIT_QUOTA_DRIFT and cloud.uploads == []
    assert "Загрузка не начата" in res.message and "3.0 МБ" in res.message
    assert quota_guard.GUARD_SETTING in res.message

    # Другой аккаунт ни при чём, и очистка очереди место на Диске не освобождает
    state.clear_queue()
    assert build(cloud, state, uid="2").run_once(str(src)).exit_code == EXIT_OK
    assert build(cloud, state, uid="1").run_once(str(src)).exit_code == EXIT_QUOTA_DRIFT

    cloud.quota = quota(used=100 * MB)
    assert build(cloud, state, uid="1").run_once(str(src)).exit_code == EXIT_OK
    assert state.get_meta(QUOTA_STOP_KEY) is None


def test_switched_off_guard_forgets_the_stop(cloud, state, src) -> None:
    photo(src, "a.jpg")
    cloud.on_upload = fill_paid_disk
    build(cloud, state).run_once(str(src))
    cloud.on_upload = lambda row, stop: None
    cloud.quota = quota(used=103 * MB)
    assert build(cloud, state, strict_quota_guard=False).run_once(str(src)).exit_code == EXIT_OK
    assert state.get_meta(QUOTA_STOP_KEY) is None


def test_foreign_growth_stops_but_is_not_remembered(cloud, state, src) -> None:
    """Телефон положил на обычный Диск 6 МБ, пока мы загружали 40: это не наши файлы."""
    big = photo(src, "a.jpg")
    with open(big, "r+b") as f:
        f.truncate(40 * MB)
    os.utime(big, (LONG_AGO, LONG_AGO))
    cloud.on_upload = lambda row, stop: setattr(cloud, "quota", quota(used=106 * MB))
    assert build(cloud, state).run_once(str(src)).exit_code == EXIT_QUOTA_DRIFT
    assert state.get_meta(QUOTA_STOP_KEY) is None

    photo(src, "b.jpg")
    cloud.on_upload = lambda row, stop: None
    assert build(cloud, state).run_once(str(src)).exit_code == EXIT_OK
    assert cloud.uploads == ["a.jpg", "b.jpg"]


class Passes(threading.Event):
    """Кнопка «Остановить», которую нажимают через n ожиданий; само ожидание мгновенное."""

    def __init__(self, waits: int, between=lambda n: None) -> None:
        super().__init__()
        self.left, self.between, self.n = waits, between, 0

    def wait(self, timeout: float | None = None) -> bool:
        if not self.is_set():
            self.n += 1
            if self.n > self.left:
                self.set()
            else:
                self.between(self.n)
        return self.is_set()


def test_watching_adds_up_small_growth(cloud, state, src) -> None:
    """По 3 МБ за проход: каждый в пределах допуска, а вместе — обычный Диск расходуется."""

    def new_photo(n: int) -> None:
        with open(photo(src, f"{n}.jpg"), "r+b") as f:
            f.truncate(3 * MB)
        os.utime(src / f"{n}.jpg", (LONG_AGO, LONG_AGO))

    cloud.on_upload = lambda row, stop: setattr(cloud, "quota", quota(used=cloud.quota.used + 3 * MB))
    new_photo(0)
    engine = build(cloud, state, stop_event=Passes(5, new_photo))
    res = engine.run_watch(str(src))
    assert res.exit_code == EXIT_QUOTA_DRIFT
    assert cloud.uploads == ["0.jpg", "1.jpg"]
    assert state.get_meta(QUOTA_STOP_KEY) == {"uid": "1", "used": 100 * MB, "allowance": 5 * MB}


def test_watching_does_not_repeat_itself(cloud, state, src) -> None:
    photo(src, "a.jpg")

    def later(n: int) -> None:
        if n == 3:
            photo(src, "b.jpg")

    engine = build(cloud, state, stop_event=Passes(6, later))
    assert engine.run_watch(str(src)).exit_code == EXIT_INTERRUPTED
    assert cloud.uploads == ["a.jpg", "b.jpg"]
    texts = [text for _kind, text in engine.events]
    assert sum(text.startswith("Доступ подтверждён") for text in texts) == 1
    assert sum(text.startswith("Готово: загружено 1 файл") for text in texts) == 2


def test_fatal_stop_interrupts_other_transfers(cloud, state, src) -> None:
    photo(src, "a.jpg")
    photo(src, "b.jpg")
    both = threading.Barrier(2, timeout=10)
    waited: list[bool] = []

    def one_fails_other_waits(row, stop) -> None:
        both.wait()
        if row.name == "a.jpg":
            raise PaidSpaceUsedError("обычный Диск")
        waited.append(stop.wait(30))
        raise CancelledError("прервано")

    cloud.on_upload = one_fails_other_waits
    started = time.monotonic()
    res = build(cloud, state, workers=2).run_once(str(src))
    assert res.exit_code == EXIT_QUOTA_DRIFT
    assert waited == [True] and time.monotonic() - started < 10
    rows = {r["name"]: r for r in state.list_files()[0]}
    assert rows["b.jpg"]["status"] == "pending" and rows["b.jpg"]["error"] == "загрузка прервана"


# ── Сбои и отказы Яндекса ───────────────────────────────────────────────────


def test_one_failing_file_does_not_stop_the_rest(cloud, state, src) -> None:
    for n in range(12):
        photo(src, f"{n:02}.jpg")

    def always_fails_on_first(row, _stop) -> None:
        if row.name == "00.jpg":
            raise YandexUnavailableError("HTTP 500")

    cloud.on_upload = always_fails_on_first
    engine = build(cloud, state)
    engine._set_cooldown = lambda seconds: None
    assert engine.run_once(str(src)).exit_code == EXIT_OUTAGE
    assert sorted(cloud.uploads) == [f"{n:02}.jpg" for n in range(1, 12)]
    assert statuses(state)["00.jpg"] == "pending"


def test_two_workers_in_one_pause_are_one_strike(cloud, state) -> None:
    engine = build(cloud, state)
    paused: list[float] = []
    engine._set_cooldown = paused.append
    for _ in range(3):
        engine._rest_after_limit(RateLimitError("HTTP 429"))
    assert engine._limit_streak == 1 and paused == [35.0]

    for _ in range(6):
        engine._limit_until = 0
        engine._rest_after_limit(RateLimitError("HTTP 429"))
    assert paused == [35.0, 70.0, 140.0, 280.0, 560.0, 600.0, 600.0] and not engine._has_fatal()
    engine._limit_until = 0
    engine._rest_after_limit(RateLimitError("HTTP 429"))
    assert engine._has_fatal() and "перерыв" in said(engine)


def test_same_refusal_for_every_file_stops_the_run(cloud, state, src) -> None:
    for n in range(30):
        photo(src, f"{n:02}.jpg")
    refused: set[str] = set()

    def refuse(row, _stop) -> None:
        refused.add(row.name)
        raise UnlimApiError(f"mpfs/store: HTTP 400 (code=77): запрос {row.id * 100000:x}abcdef01")

    cloud.on_upload = refuse
    res = build(cloud, state).run_once(str(src))
    assert res.exit_code == EXIT_OUTAGE and "10 файлов подряд" in res.message
    assert state.stats()["pending"] == 30 and state.stats()["failed"] == 0

    # Плохими могли оказаться сами эти файлы: следующий запуск начинает с других
    bad = set(refused)
    cloud.on_upload = lambda row, stop: refuse(row, stop) if row.name in bad else None
    build(cloud, state).run_once(str(src))
    assert len(bad) == 10 and len(cloud.uploads) == 20


def test_different_refusals_do_not_stop_the_run(cloud, state, src) -> None:
    for n in range(15):
        photo(src, f"{n:02}.jpg")
    seen: list[str] = []

    def refuse(row, _stop) -> None:
        seen.append(row.name)
        raise UnlimApiError(f"HTTP 400: {row.name}")

    cloud.on_upload = refuse
    res = build(cloud, state).run_once(str(src))
    assert res.exit_code == EXIT_PARTIAL and "ошибок: 15" in res.message
    assert len(seen) == 15 * st_mod.MAX_ATTEMPTS


# ── Файлы, которые ещё пишутся, и честный итог ──────────────────────────────


def test_file_changed_during_upload_is_sent_again(cloud, state, src) -> None:
    path = photo(src, "a.jpg", "first")

    def grow_once(_row, _stop) -> None:
        if not cloud.uploads:
            with open(path, "ab") as f:
                f.write(b"more")
            os.utime(path, (LONG_AGO + 60, LONG_AGO + 60))

    cloud.on_upload = grow_once
    assert build(cloud, state).run_once(str(src)).exit_code == EXIT_OK
    assert cloud.uploads == ["a.jpg", "a.jpg"]
    assert cloud.files["/photounlim/a.jpg"][0] == path.stat().st_size


def test_file_still_being_written_is_left_for_later(cloud, state, src, monkeypatch) -> None:
    photo(src, "a.jpg")
    photo(src, "recording.jpg", mtime=time.time())
    monkeypatch.setattr(eng, "FRESH_FILE_SEC", 5.0)
    engine = build(cloud, state, stop_event=Passes(10))
    res = engine.run_once(str(src))
    assert cloud.uploads == ["a.jpg"]
    assert res.exit_code == EXIT_PARTIAL and "ещё записываются: 1" in res.message
    assert statuses(state)["recording.jpg"] == "pending"


def test_summary_names_what_was_left_out(cloud, state, src) -> None:
    photo(src, "a.jpg")
    photo(src, "raw.dng")
    (src / "договор.docx").write_bytes(b"PK")
    (src / "Thumbs.db").write_bytes(b"x")
    (src / "._a.jpg").write_bytes(b"x")
    engine = build(cloud, state)
    res = engine.run_once(str(src))
    assert res.exit_code == EXIT_OK
    assert res.message.endswith("(не загружено — не подходят для Безлимита: 1)")  # документ — не снимок
    stats = state.stats(str(src))
    assert (stats["refused_media"], stats["other_files"]) == (1, 1)
    assert set(statuses(state)) == {"a.jpg", "raw.dng", "договор.docx"}  # служебных файлов в списке нет

    again = build(cloud, state).run_once(str(src))
    assert again.message == "Новых файлов к загрузке нет (не загружено — не подходят для Безлимита: 1)"
    (src / "raw.dng").unlink()
    assert build(cloud, state).run_once(str(src)).message == "Все фото и видео из папки уже загружены в Безлимит"


def test_file_above_the_limit_is_partial_and_returns_with_a_bigger_plan(cloud, state, src) -> None:
    photo(src, "a.jpg")
    cloud.quota = quota(filesize_limit=10)
    res = build(cloud, state).run_once(str(src))
    assert res.exit_code == EXIT_PARTIAL and "больше лимита тарифа: 1" in res.message
    cloud.quota = quota()
    assert build(cloud, state).run_once(str(src)).exit_code == EXIT_OK
    assert cloud.uploads == ["a.jpg"]


def test_folder_without_photos_says_so(cloud, state, src) -> None:
    (src / "notes.txt").write_bytes(b"x")
    assert build(cloud, state).run_once(str(src)).message == "В папке нет фото и видео, которые принимает Безлимит"


def test_program_folder_is_skipped_with_one_line(cloud, state, src, monkeypatch) -> None:
    program = src / "yadisk_backup"
    photo(program / "webui_assets", "logo.jpg")
    photo(src, "a.jpg")
    monkeypatch.setattr(eng, "project_root_dir", lambda: program)
    engine = build(cloud, state)
    engine.run_once(str(src))
    assert cloud.uploads == ["a.jpg"]
    assert said(engine).count(eng.PROGRAM_FOLDER_NOTE) == 1


# ── Очередь: своя у каждой папки ────────────────────────────────────────────


def test_counters_lists_and_retry_are_per_folder(cloud, state, src, tmp_path) -> None:
    other = tmp_path / "Другая"
    photo(other, "old.jpg")
    photo(src, "new.jpg")
    build(cloud, state).run_once(str(other))
    build(cloud, state).run_once(str(src))
    for row, _status in ((r, r["status"]) for r in state.list_files()[0]):
        state.mark_failed_permanent(row["id"], "сбой")

    assert state.stats(str(src))["media_files"] == 1 and state.stats()["media_files"] == 2
    assert [r["name"] for r in state.list_files(root=str(src))[0]] == ["new.jpg"]
    assert [r["rel_path"] for r in state.iter_files_for_csv(root=str(src))] == ["new.jpg"]
    assert state.retry_failed(str(src)) == 1
    assert statuses(state) == {"new.jpg": "pending", "old.jpg": "failed"}


def test_screen_lists_only_the_chosen_folder(src, tmp_path) -> None:
    from fastapi.testclient import TestClient

    import webui
    from uploader.webapp import manager as up_mgr

    photo(tmp_path / "Другая", "old.dng")
    photo(src, "new.jpg")
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    for folder in (tmp_path / "Другая", src):
        assert client.post("/api/upload/scan", json={"source_dir": str(folder)}).status_code == 200
        up_mgr.manager._thread.join(30)

    # Строка прошлой папки в базе остаётся, но на экране и в таблице — только выбранная
    with sqlite3.connect(webapp.paths.UPLOAD_DB_FILE) as c:
        c.execute(
            "INSERT INTO upload_files (local_path, path_key, rel_path, name, size, status) "
            "VALUES ('x', ?, 'old.jpg', 'old.jpg', 1, 'uploaded')",
            (st_mod.path_key(str(tmp_path / "Другая" / "old.jpg")),),
        )
    c.close()
    files = client.get("/api/upload/files").json()
    assert [row["name"] for row in files["items"]] == ["new.jpg"]
    table = client.get("/api/upload/export.csv").text
    assert "new.jpg" in table and "old.jpg" not in table
    assert client.get("/api/upload/status").json()["stats"]["media_files"] == 1

    spoil(webapp.paths.UPLOAD_DB_FILE)
    broken = client.get("/api/upload/files")
    assert broken.status_code == 503 and "«Проверить папку»" in broken.json()["detail"]


def test_search_ignores_case_of_russian_letters(cloud, state, src) -> None:
    photo(src / "Отпуск", "Море.jpg")
    photo(src, "work.jpg")
    build(cloud, state).run_once(str(src))
    for query in ("отпуск", "МОРЕ", "Отпуск"):
        assert [r["name"] for r in state.list_files(search=query)[0]] == ["Море.jpg"], query


def test_names_that_differ_only_in_case_do_not_collide(cloud, state, src) -> None:
    photo(src / "1", "IMG.JPG", "one")
    photo(src / "2", "img.jpg", "two")
    build(cloud, state).run_once(str(src))
    names = [path.casefold() for path in cloud.files]
    assert len(names) == len(set(names)) == 2


# ── Испорченная база очереди ────────────────────────────────────────────────


def spoil(path: Path) -> None:
    path.write_bytes(b"SQLite format 3\x00" + b"\xff" * 8192)


def test_damaged_queue_is_set_aside(src, tmp_path) -> None:
    from uploader.webapp.manager import UploadManager

    photo(src, "a.jpg")
    spoil(webapp.paths.UPLOAD_DB_FILE)
    manager = UploadManager(frozen_check=lambda: None)
    manager.start_scan(str(src))
    manager._thread.join(30)
    status = manager.status_dict()
    assert status["exit_code"] == 0 and status["stats"]["media_files"] == 1
    kept = [p.name for p in tmp_path.glob("*.damaged-*.db")]
    assert len(kept) == 1
    assert any(kept[0] in event["text"] for event in status["events"])

    spoil(webapp.paths.UPLOAD_DB_FILE)
    ok, _msg = manager.clear_queue()
    assert ok and len(list(tmp_path.glob("*.damaged-*.db"))) == 2


def test_queue_damaged_during_the_run_says_what_to_do(cloud, state, src, monkeypatch) -> None:
    photo(src, "a.jpg")
    monkeypatch.setattr(
        state, "take_next_pending",
        lambda **_kw: (_ for _ in ()).throw(sqlite3.DatabaseError("database disk image is malformed")),
    )
    res = build(cloud, state).run_once(str(src))
    assert res.exit_code == EXIT_LOCAL_IO and "повреждён" in res.message


# ── Список Безлимита ────────────────────────────────────────────────────────


def page(names: list[str], **meta) -> SimpleNamespace:
    items = [{"path": f"/photounlim/{n}", "name": n, "meta": {"size": 1, "md5": n * 4, **meta}} for n in names]
    return SimpleNamespace(status_code=200, data=items, text="")


def test_list_broken_in_the_middle_is_not_complete(state, monkeypatch) -> None:
    missing = SimpleNamespace(status_code=404, data=None, text="")
    answers = iter([page(["a", "b"]), missing])
    monkeypatch.setattr(remote_index, "raw_api_call", lambda *_a, **_kw: next(answers))
    assert remote_index.sync_remote_index(object(), "sk", "1", state, page_size=2) == 2
    assert state.get_meta("remote_indexed_at") is None

    # А 404 на самой первой странице — новый аккаунт, раздела ещё нет
    monkeypatch.setattr(remote_index, "raw_api_call", lambda *_a, **_kw: missing)
    assert remote_index.sync_remote_index(object(), "sk", "1", state) == 0
    assert state.get_meta("remote_indexed_at") is not None


def test_files_in_paid_storage_are_not_in_unlim(state, monkeypatch) -> None:
    monkeypatch.setattr(remote_index, "raw_api_call", lambda *_a, **_kw: page(["a"], storage_type="disk"))
    assert remote_index.sync_remote_index(object(), "sk", "1", state) == 0


# ── Транспорт ───────────────────────────────────────────────────────────────


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> WebModelsTransport:
    monkeypatch.setattr(tw, "_sleep_interruptible", lambda _sec, _stop: None)
    monkeypatch.setattr(tw, "get_sk_uid", lambda _s: ("sk2", "1"))
    return WebModelsTransport(SessionContext(object(), "sk", "1"), chunk_mb=1, poll_sleep=0)


def answer(status: int = 200, data=None) -> SimpleNamespace:
    return SimpleNamespace(status_code=status, data=data, text="")


def test_refused_request_is_not_an_expired_login(transport, monkeypatch) -> None:
    def forbidden(*_a, **_kw):
        raise AuthExpiredError("HTTP 403")

    monkeypatch.setattr(tw, "raw_api_call", forbidden)
    with pytest.raises(UnlimApiError, match="вход действует") as e:
        transport._call_with_sk_retry("mpfs/store", {})
    assert not isinstance(e.value, AuthExpiredError)

    monkeypatch.setattr(tw, "get_sk_uid", forbidden)  # а здесь не годятся сами куки
    with pytest.raises(AuthExpiredError):
        transport._call_with_sk_retry("mpfs/store", {})


def test_just_saved_file_is_waited_for_but_a_duplicate_is_not(transport, monkeypatch) -> None:
    calls: list[str] = []
    found = answer(data={"path": "/photounlim/a.jpg", "meta": {"storage_type": "photounlim"}})
    replies = [answer(404), answer(500), found]

    def info(_s, _sk, _uid, method, _params, **_kw):
        calls.append(method)
        return replies[min(len(calls), len(replies)) - 1]

    monkeypatch.setattr(tw, "raw_api_call", info)
    assert transport._confirm_photounlim(None, "/photounlim/a.jpg")["path"] == "/photounlim/a.jpg"
    assert len(calls) == 3

    calls.clear()
    replies[:] = [answer(404)]
    transport._check_duplicate("/photounlim/a.jpg")
    assert len(calls) == 1
    replies[:] = [answer(data={"path": "/photounlim/a.jpg", "meta": {"storage_type": "disk"}})]
    with pytest.raises(UnlimApiError, match="на обычном Диске"):
        transport._check_duplicate("/photounlim/a.jpg")


def test_file_that_yandex_does_not_show_yet_is_not_a_guard_stop(transport, monkeypatch) -> None:
    monkeypatch.setattr(tw, "raw_api_call", lambda *_a, **_kw: answer(404))
    with pytest.raises(YandexUnavailableError):
        transport._confirm_photounlim(None, "/photounlim/a.jpg")
    # Файл виден, но где он лежит, Яндекс не сказал: останавливаемся, пока обычный Диск цел
    monkeypatch.setattr(tw, "raw_api_call", lambda *_a, **_kw: answer(data={"path": "/photounlim/a.jpg", "meta": {}}))
    with pytest.raises(QuotaGuardError) as e:
        transport._confirm_photounlim(None, "/photounlim/a.jpg")
    assert not isinstance(e.value, PaidSpaceUsedError)


class PutSession:
    """Сервер загрузки понарошку: отвечает по списку, HEAD говорит, сколько байт уже принял."""

    def __init__(self, replies: list[int], received: int = 0) -> None:
        self.replies, self.received, self.puts = replies, received, 0

    def _reply(self, status: int) -> SimpleNamespace:
        return SimpleNamespace(status_code=status, headers={"Content-Length": str(self.received)}, text="", url="")

    def put(self, _url, *, data, **_kw):
        for _block in data:
            pass
        self.puts += 1
        return self._reply(self.replies[min(self.puts, len(self.replies)) - 1])

    def head(self, _url, **_kw):
        return self._reply(200)


def test_resending_without_progress_gives_up(transport, tmp_path) -> None:
    """Сервер принимает первую часть, на второй падает и забывает всё: раньше это шло по кругу без конца."""
    path = tmp_path / "video.mp4"
    path.write_bytes(b"0" * (2 * MB))
    server = PutSession([200, 500] * 50)
    transport._injected_put_session = server
    with pytest.raises(YandexUnavailableError):
        transport._put_file_resumable("https://u.yandex.net/x", str(path), 2 * MB, "video/mp4")
    assert server.puts <= 12


def test_expired_link_is_replaced_and_changed_file_is_noticed(transport, tmp_path, monkeypatch) -> None:
    path = photo(tmp_path, "a.jpg")
    row = SimpleNamespace(
        id=1, local_path=str(path), name="a.jpg", remote_name="a.jpg", size=path.stat().st_size, mime="image/jpeg"
    )
    stores: list[str] = []
    saved = {"path": "/photounlim/a.jpg", "name": "a.jpg",
             "meta": {"storage_type": "photounlim", "size": row.size, "md5": "a" * 32}}

    def api(_s, _sk, _uid, method, _params, **_kw):
        if method == "mpfs/store":
            stores.append(method)
            return answer(data={"upload_url": "https://u.yandex.net/x", "oid": "op"})
        return answer(data={"op": {"state": "DONE", "resource": saved}})

    monkeypatch.setattr(tw, "raw_api_call", api)
    transport._injected_put_session = PutSession([403, 201])
    assert transport.upload_file(row, md5="a" * 32, sha256="b" * 64).outcome == "uploaded"
    assert len(stores) == 2  # ссылка протухла — взяли новую, вход тут ни при чём

    with pytest.raises(UnlimApiError, match="не то, что отправлено"):
        transport.upload_file(row, md5="c" * 32, sha256="b" * 64)
