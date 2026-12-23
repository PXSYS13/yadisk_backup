"""Автоматическая проверка новых файлов: когда запускается, когда ждёт человека и что видит Главная."""

import time

import pytest

import webapp.autocheck
import webapp.config
import webapp.control
import webapp.listing
import webapp.rescue
import webapp.tasks
from webapp.autocheck import (
    AFTER_SWITCH_SEC,
    MARGIN_SEC,
    NOTE_ACTION,
    NOTE_FIRST,
    NOTE_PAUSED,
    RETRY_SEC,
    AutoCheck,
)
from webapp.rescue_view import build_rescue_status

HOUR = 3600


class _Rescue:
    """Скачивание, которым управляет тест: важны только состояние и то, что ему передали."""

    def __init__(self):
        self.state, self.choice_changed, self.running = "idle", False, False
        self.marked, self.notes = None, []

    def is_running(self):
        return self.running

    def mark_auto(self, downloaded):
        self.marked = downloaded

    def note(self, kind, text):
        self.notes.append((kind, text))


@pytest.fixture()
def world(monkeypatch):
    """Проверка включена раз в 12 часов, оба списка собраны, очередь пуста."""
    r = _Rescue()
    w = {"rescue": r, "listed": {"disk": 1000.0, "unlim": 1000.0 + 600}, "queue": False, "hours": 12,
         "sources": ["disk", "unlim"], "starts": 0, "answer": {"ok": True}, "busy": ""}
    monkeypatch.setattr(webapp.rescue, "rescue", r)
    monkeypatch.setattr(webapp.autocheck, "read_listing",
                        lambda name: {"at": w["listed"][name]} if w["listed"].get(name) else None)
    monkeypatch.setattr(webapp.autocheck, "_has_queue", lambda sources: w["queue"])
    monkeypatch.setattr(webapp.autocheck, "downloaded_now", lambda: 40)
    monkeypatch.setattr(webapp.config, "get_settings",
                        lambda: {"autocheck_hours": w["hours"], "sources": w["sources"]})
    monkeypatch.setattr(webapp.control, "busy_msg", lambda: w["busy"])
    monkeypatch.setattr(webapp.tasks, "organize_moving", lambda: False)

    def start():
        w["starts"] += 1
        return w["answer"]

    monkeypatch.setattr(webapp.control, "api_rescue_start", start)
    return w


def test_next_check_waits_for_the_later_of_two_lists(world):
    """Диск и Безлимит собрали список с разницей в десять минут — проверка одна, а не две подряд."""
    at, note = AutoCheck().plan()
    assert (at, note) == (1600 + 12 * HOUR + MARGIN_SEC, "")
    # Сильно отставший источник соседа не ждёт
    world["listed"]["unlim"] = 1000 + 7 * HOUR
    assert AutoCheck().plan()[0] == 1000 + 12 * HOUR + MARGIN_SEC


def test_check_starts_once_when_it_is_time(world):
    a = AutoCheck()
    at = a.plan()[0]
    assert not a.tick(at - 1) and world["starts"] == 0
    assert a.tick(at) and world["starts"] == 1
    assert world["rescue"].marked == 40
    assert world["rescue"].notes == [("run", "Автоматическая проверка: смотрю, не появились ли новые файлы")]
    world["rescue"].running = True
    assert not a.tick(at + 1) and world["starts"] == 1


@pytest.mark.parametrize(("change", "note"), [
    ({"hours": 0}, ""),
    ({"listed": {}}, NOTE_FIRST),
    ({"queue": True}, NOTE_PAUSED),
    ({"state": "stopped"}, NOTE_PAUSED),
    ({"state": "failed"}, NOTE_ACTION),
])
def test_check_never_starts_what_the_person_did_not_ask_for(world, change, note):
    """Выключена, ещё не было первого скачивания, человек нажал «Остановить», ждём его действия."""
    world["rescue"].state = change.pop("state", "idle")
    world.update(change)
    a = AutoCheck()
    assert a.plan() == (None, note)
    assert not a.tick(1e12) and world["starts"] == 0


def test_new_choice_in_settings_does_not_stop_the_checks(world):
    """«На паузе» из-за нового выбора в «Настройках» — не «Остановить»: проверка его и применит."""
    world["rescue"].state, world["rescue"].choice_changed = "stopped", True
    assert AutoCheck().tick(1e12) and world["starts"] == 1


def test_failed_start_is_explained_once_and_retried_later(world):
    world["answer"] = {"ok": False, "msg": "Яндекс не отвечает"}
    a = AutoCheck()
    at = a.plan()[0]
    assert not a.tick(at)
    assert a.plan()[0] == at + RETRY_SEC
    assert not a.tick(at + RETRY_SEC - 1) and world["starts"] == 1
    assert not a.tick(at + RETRY_SEC) and world["starts"] == 2
    assert world["rescue"].notes == [
        ("warn", "Автоматическая проверка новых файлов не началась: Яндекс не отвечает")]


def test_check_waits_for_sorting_and_file_check(world):
    world["busy"] = "Сейчас идёт проверка скачанных файлов"
    a = AutoCheck()
    assert not a.tick(1e12) and world["starts"] == 0 and world["rescue"].notes == []
    world["busy"] = ""
    assert a.tick(1e12) and world["starts"] == 1


def test_switching_on_gives_time_to_finish_with_settings(world):
    """Список старый, но сразу после включения проверка не начинается: остальной выбор закрылся бы."""
    a = AutoCheck()
    before = time.time()
    a.switched()
    assert a.plan()[0] >= before + AFTER_SWITCH_SEC
    assert not a.tick(before + 1)


def test_view_for_status_is_cached_and_follows_the_period(world):
    a = AutoCheck()
    first = a.view(12)
    assert first == {"hours": 12, "next_at": 1600 + 12 * HOUR + MARGIN_SEC, "note": ""}
    world["listed"] = {}
    assert a.view(12) == first  # опрос статуса раз в 1,5 секунды базу не читает
    world["hours"] = 24
    assert a.view(24) == {"hours": 24, "next_at": None, "note": NOTE_FIRST}
    assert a.view(0) == {"hours": 0, "next_at": None, "note": ""}


def test_period_is_saved_in_settings():
    from fastapi.testclient import TestClient

    import webui

    client = TestClient(webui.app, base_url="http://127.0.0.1:8000")
    assert client.get("/api/settings").json()["autocheck_hours"] == 0
    assert client.post("/api/settings", json={"autocheck_hours": 12}).json()["settings"]["autocheck_hours"] == 12
    assert client.get("/api/status").json()["autocheck"] == {"hours": 12, "next_at": None, "note": NOTE_FIRST}
    bad = client.post("/api/settings", json={"autocheck_hours": 5})
    assert bad.status_code == 400 and "6, 12 или 24" in bad.json()["detail"]
    assert client.get("/api/settings").json()["autocheck_hours"] == 12


@pytest.mark.parametrize(("raw", "hours"), [("6", 6), ("24", 24), ("5", 0), ("-6", 0), ("да", 0), ("", 0), ("²", 0)])
def test_strange_period_in_env_means_off(monkeypatch, raw, hours):
    monkeypatch.setattr(webapp.config, "get_config", lambda: {})
    monkeypatch.setenv("BACKUP_AUTOCHECK_HOURS", raw)
    assert webapp.config.get_settings()["autocheck_hours"] == hours


def test_status_tells_what_the_automatic_check_found():
    """Главная знает, что запуск начала проверка, и сколько новых файлов она принесла."""
    st = {"running": True, "started_at": 1.0, "state": "running", "auto": True, "auto_base": 40,
          "branches": {"disk": {"state": "listing"}, "unlim": {"state": "off"}}}
    args = ({"ok": True}, {"ok": False}, {"download_dir": "D:/Бэкап", "token": "y0_x"})
    db = {"total": 45, "downloaded": 45}
    out = build_rescue_status(st, db, {}, *args)
    assert (out["headline"], out["auto"], out["auto_new"]) == ("Проверка новых файлов", True, 5)
    st.update(auto=False)
    out = build_rescue_status(st, db, {}, *args)
    assert (out["headline"], out["auto"], out["auto_new"]) == ("Готовлюсь к скачиванию", False, 0)


def test_new_run_by_the_person_is_not_automatic(monkeypatch):
    r = webapp.rescue.Rescue()
    monkeypatch.setattr(r, "_run", lambda: None)
    r.mark_auto(7)
    assert (r.status()["auto"], r.status()["auto_base"]) == (True, 7)
    r.start()
    assert (r.status()["auto"], r.status()["auto_base"]) == (False, 0)
