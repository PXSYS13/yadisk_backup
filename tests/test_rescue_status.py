"""Сводка «Режима спасения» для главного экрана: формат и тексты по состояниям."""

import os
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

import state
import utils
import webapp.access
import webapp.paths
import webapp.queue_db
import webapp.rescue
import webapp.rescue_view
import webapp.status
import webapp.tasks
import webapp.texts
import webui

CFG = {"download_dir": "D:\\Backup", "download_dir_set": True}
TOKEN_OK = {"ok": True, "account": {"photo_unlim": 69 * 10**9}}
COOKIES_OK = {"ok": True}
NO = {"ok": False}


def db(**kw):
    base = webapp.queue_db.empty_db_stats()
    base.update(kw)
    return base


def rescue_st(running=False, started=100.0, state="running", disk=None, unlim=None, next_retry=None):
    return {
        "running": running, "started_at": started, "finished_at": None if running else 200.0,
        "state": state, "next_retry_at": next_retry,
        "branches": {"disk": disk or {"state": "off"}, "unlim": unlim or {"state": "off"}},
    }


def build(st, disk_db=None, unlim_db=None, token=TOKEN_OK, cookies=COOKIES_OK, **kw):
    return webapp.rescue_view.build_rescue_status(st, disk_db or db(), unlim_db or db(), token, cookies, CFG,
                                     now=kw.pop("now", 1000.0), **kw)


def test_nothing_configured_asks_for_setup():
    r = build(rescue_st(started=None), token=NO, cookies=NO)
    assert r["schema"] == 1 and r["state"] == "idle"
    assert r["action"]["id"] == "setup"
    assert r["headline"].startswith("Сохраните свои файлы")


def test_ready_to_start_names_sources_and_folder():
    r = build(rescue_st(started=None))
    assert r["state"] == "idle" and r["action"] is None
    assert "Диск и Безлимит" in r["subline"] and "D:\\Backup" in r["subline"]


def test_files_math_separates_deferred_from_available():
    disk = db(total=10, pending=6, deferred=4, downloaded=2, skipped=2, category_skipped=1, failed=0,
              bytes_pending=600, bytes_deferred=400)
    r = build(rescue_st(running=True, disk={"state": "downloading"}), disk_db=disk)
    files = r["sources"]["disk"]["files"]
    assert files["pending"] == 2 and files["deferred"] == 4
    assert files["done"] == 3  # скачано 2 + пропущено как уже лежащее 1
    assert files["excluded"] == 1 and files["selected"] == 9
    assert r["sources"]["disk"]["bytes"]["pending"] == 200


def test_no_speed_or_eta_from_a_tiny_sample():
    disk = db(total=100, pending=60, downloaded=40, bytes_10m=900, bytes_pending=50 * 10**9)
    r = build(rescue_st(running=True, started=100.0, disk={"state": "downloading"}), disk_db=disk, now=100.0 + 600)
    assert r["sources"]["disk"]["speed_bps"] is None and r["sources"]["disk"]["eta_sec"] is None


def test_running_shows_progress_and_speed():
    disk = db(total=100, pending=60, downloaded=40, bytes_10m=600 * 10**6, bytes_pending=6 * 10**9)
    r = build(rescue_st(running=True, started=100.0, disk={"state": "downloading", "activity": "скачиваю файлы"}),
              disk_db=disk, now=100.0 + 600)
    assert r["state"] == "running"
    assert r["headline"] == "Скачиваем ваши файлы"
    assert "Ничего делать не нужно" in r["subline"]
    assert r["summary"]["downloaded_files"] == 40 and r["summary"]["left_files"] == 60
    assert r["summary"]["selected_files"] == 100
    src = r["sources"]["disk"]
    assert src["speed_bps"] == 10**6 and src["eta_sec"] == 6000


def test_listing_phase_has_its_own_headline():
    r = build(rescue_st(running=True, disk={"state": "listing"}, unlim={"state": "checking"}))
    assert r["state"] == "running" and r["headline"] == "Готовлюсь к скачиванию"
    # Как только хоть что-то качается — обычный заголовок
    r = build(rescue_st(running=True, disk={"state": "listing"}, unlim={"state": "downloading"}))
    assert r["headline"] == "Скачиваем ваши файлы"


def test_live_signs_events_and_recent_files():
    disk = db(total=10, pending=5, downloaded=5, recent=[
        {"path": "/Фото/IMG_1.JPG", "status": "downloaded", "size": 2048, "at": 990.0},
        {"path": "/Фото/skip.JPG", "status": "skipped", "size": 1, "at": 980.0}])
    st = rescue_st(running=True, disk={"state": "downloading"}, unlim={"state": "listing"})
    st["events"] = [{"at": 900.0, "source": None, "kind": "run", "text": "первое"},
                    {"at": 950.0, "source": "disk", "kind": "ok", "text": "второе"}]
    live = {"disk": {"last_activity_at": 998.0, "tasks_running": 1, "listing_found": None,
                     "recent": {"window_sec": 300, "checked": 30, "done": 4}},
            "unlim": {"last_activity_at": 999.0, "tasks_running": 1, "listing_found": 5000,
                      "recent": {"window_sec": 120, "checked": 0, "done": 0}}}
    r = build(st, disk_db=disk, live=live)
    assert r["now"] == 1000.0
    assert [e["text"] for e in r["events"]] == ["второе", "первое"]  # новые сверху
    assert r["last_activity_at"] == 999.0
    assert r["recent"] == {"window_sec": 300, "checked": 30, "done": 4}
    src = r["sources"]["disk"]
    assert src["recent_files"] == [{"name": "IMG_1.JPG", "size": 2048, "at": 990.0}]
    assert src["tasks_running"] == 1 and src["last_activity_at"] == 998.0
    assert r["sources"]["unlim"]["listing_found"] == 5000
    # До запуска в ленте только то, что записали без запуска, — например, почему программа не
    # продолжила скачивание после перезапуска (Rescue.note): строки прошлых запусков там не бывает,
    # start() очищает ленту
    idle = dict(st, started_at=None, running=False,
                events=[{"at": 990.0, "source": None, "kind": "warn", "text": "Не получилось продолжить"}])
    assert [e["text"] for e in build(idle, disk_db=disk, live=live)["events"]] == ["Не получилось продолжить"]
    assert build(dict(idle, events=[]), disk_db=disk, live=live)["events"] == []


def test_progress_meter_counts_recent_work():
    m = webapp.rescue_view.ProgressMeter()
    assert m.sample("disk", 10, 5, now=1000.0) is None  # мало данных
    assert m.sample("disk", 12, 5, now=1010.0) is None
    r = m.sample("disk", 40, 9, now=1030.0)
    assert r == {"window_sec": 30, "checked": 30, "done": 4}
    # Отложенные ушли на повтор — проверенных стало меньше, но прирост не отрицательный
    assert m.sample("disk", 5, 9, now=1040.0)["checked"] == 0
    # Старые замеры выпадают из окна
    r = m.sample("disk", 50, 20, now=1030.0 + m.WINDOW_SEC + 5)
    assert r["window_sec"] <= m.WINDOW_SEC


def test_listing_found_and_source_live():
    tasks = {
        "disk": {"running": True, "last_line_at": 50.0,
                 "log_tail": ["12:00:01  Найдено: 1200 (Найдено [/])", "12:00:03  Найдено: 2400 (Найдено [/])"]},
        "unlim_collect": {"running": False, "last_line_at": 40.0,
                          "log_tail": ["  Найдено: 13602 файлов (64.34 GB), новых 0"]},
        "unlim_w1": {"running": True, "last_line_at": 70.0, "log_tail": []},
    }
    disk = webapp.rescue_view.source_live("disk", tasks, "listing", None)
    assert disk["listing_found"] == 2400 and disk["last_activity_at"] == 50.0
    unlim = webapp.rescue_view.source_live("unlim", tasks, "downloading", {"window_sec": 60, "checked": 1, "done": 1})
    assert unlim["listing_found"] is None  # список уже собран
    assert unlim["last_activity_at"] == 70.0 and unlim["tasks_running"] == 1
    assert webapp.rescue_view.source_live("unlim", tasks, "listing", None)["listing_found"] == 13602
    assert webapp.rescue_view.source_live("disk", {}, None, None)["last_activity_at"] is None


def test_downloaded_at_is_read_as_utc():
    assert webapp.queue_db.utc_ts("1970-01-01T00:01:40") == 100.0
    assert webapp.queue_db.utc_ts("1970-01-01 00:01:40") == 100.0
    assert webapp.queue_db.utc_ts(None) is None and webapp.queue_db.utc_ts("мусор") is None


def test_waiting_for_yandex_tells_when_next_try_is():
    disk = db(total=10, pending=8, deferred=8, downloaded=2)
    r = build(rescue_st(running=True, next_retry=1800.0,
                        disk={"state": "waiting", "next_retry_at": 1800.0},
                        unlim={"state": "done"}), disk_db=disk)
    assert r["state"] == "waiting" and r["can_retry_now"] is True
    assert r["headline"].startswith("Всё, что Яндекс отдаёт сейчас")
    assert "Ждут Яндекса: 8 файлов" in r["subline"]
    assert r["notice"]["kind"] == "storage_down"


def test_expired_token_becomes_one_action():
    r = build(rescue_st(running=True, disk={"state": "needs_action", "action": "token"},
                        unlim={"state": "downloading"}))
    assert r["state"] == "needs_action"
    assert r["action"]["id"] == "token" and r["action"]["source"] == "disk"
    assert r["action"]["button"] == "Получить новый ключ"
    assert "Безлимит продолжает качаться" in r["action"]["text"]
    assert r["notice"] is None  # пока ждём человека, спокойные плашки не показываем


def test_rejected_key_without_unlim_asks_for_a_new_key_not_for_setup():
    # Качали только Диск, Яндекс перестал принимать ключ: запуск закончился, проверка ключа
    # не проходит, Безлимит не подключён. Это не первая настройка — нужен новый ключ
    disk = db(total=6000, downloaded=3000, pending=3000)
    r = build(rescue_st(state="failed", disk={"state": "needs_action", "action": "token"}),
              disk_db=disk, token=NO, cookies=NO)
    assert r["state"] == "needs_action"
    assert r["action"]["id"] == "token" and r["action"]["source"] == "disk"
    assert r["headline"] == webapp.rescue_view.RESCUE_ACTIONS["token"][0]
    assert r["action"]["button"] == "Получить новый ключ"
    assert "Безлимит" not in r["subline"]  # он не подключён — не обещаем, что он качается
    # Скачанное Диском не пропадает из счётчиков, и карточка Диска не «не подключён»
    assert r["sources"]["disk"]["configured"] is True
    assert r["summary"]["downloaded_files"] == 3000 and r["summary"]["selected_files"] == 6000
    assert r["summary"]["skipped_sources"] == ["unlim"]


def test_rejected_key_while_unlim_still_downloads_needs_the_person():
    # Проверка ключа уже не проходит, а Безлимит качается: это «нужно ваше действие», не «всё идёт»
    r = build(rescue_st(running=True, disk={"state": "needs_action", "action": "token"},
                        unlim={"state": "downloading"}), token=NO)
    assert r["state"] == "needs_action" and r["action"]["id"] == "token"
    assert "Безлимит продолжает качаться" in r["action"]["text"]
    # Безлимит закончил, а Диск ждёт ключ: запуск окончен, Безлимит больше не качается
    r = build(rescue_st(state="failed", disk={"state": "needs_action", "action": "token"},
                        unlim={"state": "done"}), token=NO)
    assert r["action"]["id"] == "token" and "Безлимит" not in r["action"]["text"]


def test_new_key_after_a_finished_run_offers_to_continue():
    # Запуск закончился на отклонённом ключе, человек ввёл новый, и он работает: Главная зовёт
    # «Продолжить», а не снова «Получить новый ключ»
    disk = db(total=6000, downloaded=3000, pending=3000)
    r = build(rescue_st(state="failed", disk={"state": "needs_action", "action": "token"}),
              disk_db=disk, token={"ok": True, "login": "t"}, cookies=NO)
    assert r["state"] == "stopped" and r["action"] is None
    assert r["headline"] == "Ключ обновлён — можно продолжать" and "«Продолжить»" in r["subline"]
    assert r["sources"]["disk"]["state"] == "stopped" and r["sources"]["disk"]["action"] is None
    # Пока запуск идёт, решает он сам (resume_access), а доступ к Безлимиту по файлу не проверить
    r = build(rescue_st(state="failed", unlim={"state": "needs_action", "action": "cookies"}),
              unlim_db=db(total=10, downloaded=5, pending=5), cookies={"ok": True})
    assert r["state"] == "needs_action" and r["action"]["id"] == "cookies"


def test_new_cookies_after_a_rejected_run_offer_to_continue():
    # Яндекс отверг вход в 150, человек сохранил новые данные в 300: Главная больше не гоняет
    # его «Обновить доступ» по кругу, а зовёт «Продолжить»
    unlim = {"state": "needs_action", "action": "cookies", "state_since": 150.0}
    r = build(rescue_st(state="failed", unlim=unlim), unlim_db=db(total=10, downloaded=5, pending=5),
              cookies={"ok": True, "saved_at": 300.0})
    assert r["state"] == "stopped" and r["action"] is None
    assert r["headline"] == "Доступ к Безлимиту обновлён — можно продолжать"
    assert r["sources"]["unlim"]["action"] is None
    # Файл старше отказа — это те же отвергнутые куки: просим обновить
    r = build(rescue_st(state="failed", unlim=unlim), unlim_db=db(total=10, downloaded=5, pending=5),
              cookies={"ok": True, "saved_at": 100.0})
    assert r["action"]["id"] == "cookies"


def test_run_with_nothing_to_download_still_asks_for_setup():
    # Запуск не нашёл, что качать: ни одна часть не начинала — это по-прежнему первая настройка
    r = build(rescue_st(state="failed"), token=NO, cookies=NO)
    assert r["state"] == "needs_action" and r["action"]["id"] == "setup"
    assert r["headline"].startswith("Сохраните свои файлы")


def test_disk_full_mentions_free_space():
    r = build(rescue_st(state="failed", disk={"state": "needs_action", "action": "free_space"}),
              free_space={"free": 120 * 1024**2})
    assert r["state"] == "needs_action"
    assert "Свободно 120,0 МБ" in r["action"]["text"]


def test_unwritable_folder_is_not_called_a_full_disk():
    r = build(rescue_st(state="failed", disk={"state": "needs_action", "action": "free_space"}),
              free_space={"free": 500 * 1024**3})
    assert r["action"]["id"] == "free_space" and r["action"]["variant"] == "folder"
    assert r["action"]["title"] == "Не получается записать файлы в папку"
    assert "Свободно" not in r["action"]["text"]


def test_waiting_headline_names_the_real_reason():
    crash = build(rescue_st(running=True, next_retry=1060.0,
                            disk={"state": "waiting", "wait_kind": "crash", "next_retry_at": 1060.0}),
                  disk_db=db(total=10, pending=10))
    assert crash["state"] == "waiting"
    assert crash["headline"] == "Скачивание прервалось — пробую ещё раз"
    assert crash["sources"]["disk"]["wait_kind"] == "crash"
    outage = build(rescue_st(running=True, next_retry=1800.0,
                             disk={"state": "waiting", "wait_kind": "outage", "next_retry_at": 1800.0}),
                   disk_db=db(total=10, pending=10))
    assert outage["headline"] == "Яндекс сейчас не отвечает"


def test_done_fully_and_with_leftovers():
    full = build(rescue_st(state="done", disk={"state": "done"}), disk_db=db(total=5, downloaded=5, bytes_done=5 * 10**9))
    assert full["state"] == "done" and full["summary"]["complete"] is True
    assert full["headline"].startswith("Готово!")
    partial = build(rescue_st(state="done", disk={"state": "done"}), disk_db=db(total=5, downloaded=3, failed=2))
    assert partial["summary"]["complete"] is False
    assert "Не скачались: 2 файла" in partial["subline"]


def test_stopped():
    r = build(rescue_st(state="stopped", disk={"state": "stopped"}))
    assert r["state"] == "stopped" and r["headline"] == "Скачивание на паузе"


def test_plural_and_bytes_helpers():
    assert utils.files_text(1) == "1 файл"
    assert utils.files_text(3) == "3 файла"
    assert utils.files_text(11) == "11 файлов"
    assert utils.files_text(10900) == "10 900 файлов"
    assert webapp.texts.ru_bytes(69 * 1024**3) == "69,0 ГБ"


def test_status_endpoint_carries_rescue(monkeypatch):
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    r = client.get("/api/status").json()["rescue"]
    assert r["schema"] == 1 and set(r["sources"]) == {"disk", "unlim"}


def test_build_rescue_status_preserves_zero_timestamp():
    """now=0.0 не должен подменяться текущим time.time()."""
    r = build(
        rescue_st(running=True, disk={"state": "downloading", "state_since": -100.0}),
        disk_db=db(total=5, pending=5),
        live={"disk": {"recent": {"window_sec": 300, "checked": 2, "done": 2}}},
        now=0.0,
    )
    # При now=0.0 span = min(300, 0 - (-100)) = 100; при баге `now or time.time()` было бы 300
    assert r["sources"]["disk"]["recent"]["window_sec"] == 100


def test_rescue_view_helpers_exist_and_agree_with_build():
    """Декомпозиция build_rescue_status на 4 чистых помощника сохраняет контракт."""
    for name in ("_resolve_screen_state", "_resolve_action", "_resolve_headline", "_build_summary"):
        assert callable(getattr(webapp.rescue_view, name))
    r = build(
        rescue_st(running=True, disk={"state": "downloading"}),
        disk_db=db(total=10, downloaded=4, pending=6, bytes_total=1000, bytes_done=400),
    )
    assert r["state"] == "running" and r["sources"]["disk"]["state"] == "downloading"
    assert r["summary"]["downloaded_files"] == 4 and r["summary"]["selected_files"] == 10


# ── Итог запуска говорит правду ──


def test_speed_counts_only_the_minutes_of_downloading():
    """5 МБ/с — это 5 МБ/с и сразу после «Продолжить», и после трёх часов сбора списка."""
    now, mb = 100_000.0, 10**6
    def speed(window, first, seconds):
        disk = db(total=10, pending=5, downloaded=5, bytes_10m=5 * mb * seconds, first_10m_at=first,
                  bytes_pending=9 * 10**9)
        st = rescue_st(running=True, started=now - window, disk={"state": "downloading"})
        return build(st, disk_db=disk, now=now)["sources"]["disk"]["speed_bps"]

    assert speed(900, now - 600, 600) == 5 * mb  # качает давно
    assert speed(125, now - 600, 600) == 5 * mb  # «Остановить» → «Продолжить» две минуты назад (было 24 МБ/с)
    assert speed(10_800, now - 150, 150) == 5 * mb  # после долгого сбора списка (было 1,2 МБ/с)
    assert speed(60, now - 60, 60) is None  # минуты мало для честного прогноза


def test_waiting_for_the_rest_of_the_list_is_not_a_yandex_outage():
    def wait(*kinds):
        parts = [{"state": "waiting", "wait_kind": k, "next_retry_at": 1800.0} for k in kinds]
        return build(rescue_st(running=True, next_retry=1800.0, disk=parts[0], unlim=parts[-1]),
                     disk_db=db(total=1, downloaded=1), unlim_db=db(total=1, downloaded=1))

    assert wait("list")["headline"] == "Список файлов пока собран не весь"
    assert wait("list", "outage")["headline"] == "Яндекс сейчас не отвечает"
    assert wait("list", "deferred")["headline"] == "Всё, что Яндекс отдаёт сейчас, уже скачано"


def test_empty_disk_still_points_to_the_photos_in_unlim():
    r = build(rescue_st(state="done", disk={"state": "done"}), cookies=NO)
    assert r["headline"].startswith("На Диске файлов нет. В Безлимите ещё 64")
    assert "подключите его" in r["subline"] and r["summary"]["unlim_left_bytes"] == 69 * 10**9


def test_forgotten_files_can_be_brought_back():
    r = build(rescue_st(state="done", disk={"state": "done"}),
              disk_db=db(total=2, skipped=2, category_skipped=2, user_skipped=2), token={"ok": True})
    assert r["headline"] == "По вашему выбору скачивать нечего" and "«Не выбраны»" in r["subline"]


@pytest.mark.parametrize("damaged,title,buttons", [
    ({"disk"}, "Список файлов Диска повреждён", ["«Забыть список файлов Диска»"]),
    ({"disk", "unlim"}, "Списки файлов Диска и Безлимита повреждены",
     ["«Забыть список файлов Диска»", "«Забыть список файлов Безлимита»"]),
])
def test_damaged_database_names_the_button_that_helps(damaged, title, buttons):
    broken = db(error="file is not a database", damaged=True)
    dbs = {f"{n}_db": broken if n in damaged else db(total=1, downloaded=1) for n in ("disk", "unlim")}
    for st in (rescue_st(started=None, state="idle"),
               rescue_st(state="failed", disk={"state": "needs_action", "action": "send_logs"}),
               rescue_st(state="done", disk={"state": "done"}, unlim={"state": "done"})):
        r = build(st, **dbs)
        assert r["notice"]["kind"] == "db_damaged" and r["notice"]["title"] == title
        assert all(b in r["notice"]["text"] for b in buttons)
        assert r["state"] != "done" and not r["summary"]["complete"]  # нули вместо цифр — ещё не «сохранено»


# ── /api/status целиком ──


@pytest.fixture()
def home(monkeypatch):
    """Закончившийся запуск и ответ /api/status: home() — то, что видно на Главной."""
    token = {"ok": True, "login": "x"}
    monkeypatch.setattr(webapp.access, "check_token", lambda t: token)
    monkeypatch.setattr(webapp.access, "token_snapshot", lambda t: token)
    r = webapp.rescue.Rescue()
    r.started_at, r.finished_at = 1000.0, 2000.0
    r.skip_unlim = True
    monkeypatch.setattr(webapp.rescue, "rescue", r)
    client = TestClient(webui.app, headers={"Host": "localhost:8000", "X-Yadisk-UI": "1"})

    def status():
        return client.get("/api/status").json()["rescue"]

    def finished(state):
        r.state = r.branches["disk"].state = state

    status.client, status.rescue, status.token, status.finished = client, r, token, finished
    return status


def disk_files(*rows):
    """(имя, статус, ошибка) → строки state.db."""
    with state.State(str(webapp.paths.DB_FILE)) as st:
        st._conn().executemany("INSERT INTO files (remote_path, size, status, error) VALUES (?, 1000, ?, ?)",
                               [(f"disk:/{name}", status, error) for name, status, error in rows])
        st._conn().commit()


def test_choosing_more_after_done_offers_to_continue(home):
    """Скачали только «Фото», потом отметили все типы: «Все файлы сохранены» — уже неправда."""
    disk_files(("a.jpg", "downloaded", None), ("b.docx", "skipped", state.CATEGORY_SKIP_MARKER))
    photos = {"sources": ["disk"], "categories": ["photos"]}
    home.client.post("/api/settings", json=photos)
    home.rescue.disk_categories = ["photos"]
    home.finished("done")
    home.client.post("/api/settings", json=photos)  # сохранили то же самое
    assert home()["state"] == "done" and home()["summary"]["complete"]
    home.client.post("/api/settings", json={"sources": ["disk"], "all_categories": True})
    assert home()["state"] == "stopped" and home()["sources"]["disk"]["state"] == "stopped"


def test_files_returned_by_the_check_offer_to_continue(home):
    """Проверка нашла пропавший файл и вернула его в очередь — «Готово» превращается в «Продолжить»."""
    disk_files(("a.jpg", "downloaded", None), ("b.jpg", "downloaded", None))
    with state.State(str(webapp.paths.DB_FILE)) as st:
        st._conn().execute("INSERT INTO verify_problems (remote_path, kind) VALUES ('disk:/b.jpg', 'missing')")
        st._conn().commit()
    home.finished("done")
    assert home()["state"] == "done"
    assert home.client.post("/api/verify/requeue", json={"source": "disk", "what": "missing"}).json()["count"] == 1
    r = home()
    assert r["state"] == "stopped" and r["summary"]["left_files"] == 1 and not r["summary"]["complete"]


def test_done_without_unlim_says_what_is_left_there(home):
    home.token["account"] = {"photo_unlim": 69 * 1024**3}
    disk_files(("a.jpg", "downloaded", None))
    home.finished("done")
    r = home()
    assert r["headline"] == "Диск сохранён. В Безлимите ещё 69,0 ГБ"
    assert r["summary"]["unlim_left_bytes"] == 69 * 1024**3


def test_new_folder_after_done_does_not_pretend_the_files_are_there(home, tmp_path):
    old, new = str(tmp_path / "старая"), str(tmp_path / "новая")
    os.mkdir(new)
    disk_files(("a.jpg", "downloaded", None))
    home.rescue.download_dir = old
    home.finished("done")
    assert home.client.post("/api/config/download_dir", json={"download_dir": new}).status_code == 200
    assert f"в папке {old}. Теперь выбрана папка {new}" in home()["subline"]


def test_paused_download_does_not_promise_to_retry_by_itself(home):
    disk_files(("a.jpg", "downloaded", None), ("b.jpg", "pending", "storage_down | молчит"))
    home.finished("stopped")
    notice = home()["notice"]
    assert notice["kind"] == "storage_down" and notice["text"] == webapp.rescue_view.STORAGE_DOWN_PAUSED


def test_busy_database_keeps_the_last_numbers(home, monkeypatch):
    """Базу держит другая программа: раньше опрос ждал её полминуты и показывал «0 файлов»."""
    monkeypatch.setattr(webapp.queue_db, "STATUS_DB_TIMEOUT", 0.05)
    disk_files(("a.jpg", "downloaded", None), ("b.jpg", "pending", None))
    con = sqlite3.connect(webapp.paths.DB_FILE, isolation_level=None)
    con.execute("PRAGMA journal_mode=DELETE")
    home.finished("stopped")
    assert home()["summary"]["selected_files"] == 2
    con.execute("BEGIN EXCLUSIVE")
    os.utime(webapp.paths.DB_FILE, (1, 1))  # база изменилась после прошлого опроса
    asked = time.monotonic()
    busy = home.client.get("/api/status").json()
    assert time.monotonic() - asked < 5
    assert busy["disk"]["db"]["busy"] and "error" not in busy["disk"]["db"]
    assert busy["rescue"]["summary"]["selected_files"] == 2 and busy["rescue"]["notice"] is None
    con.execute("DELETE FROM files WHERE status='pending'")
    con.execute("COMMIT")
    con.close()
    fresh = home.client.get("/api/status").json()
    assert fresh["rescue"]["summary"]["selected_files"] == 1 and not fresh["disk"]["db"]["busy"]


def test_damaged_database_is_explained_on_home(home):
    webapp.paths.DB_FILE.write_bytes(b"not a sqlite database")
    home.finished("done")
    r = home()
    assert r["state"] == "stopped" and r["notice"]["kind"] == "db_damaged"
    assert home.client.post("/api/disk/clear").json()["ok"] is True  # кнопка из пояснения помогает
    assert home()["notice"] is None


def test_done_is_never_shown_with_numbers_from_before_the_end(home, monkeypatch):
    """Скачивание закончилось, пока /api/status считал файлы: «готово» покажет следующий опрос."""
    disk_files(("a.jpg", "pending", None))
    home.rescue.state = "running"
    home.rescue.branches["disk"].state = "downloading"
    running = [True]
    monkeypatch.setattr(home.rescue, "is_running", lambda: running[0])
    count = webapp.status.status_db_stats

    def finishes_meanwhile(source, working=False):
        numbers = count(source, working)
        running[0] = False
        home.finished("done")
        return numbers

    monkeypatch.setattr(webapp.status, "status_db_stats", finishes_meanwhile)
    r = home()
    assert r["running"] and r["state"] == "running" and r["summary"]["left_files"] == 1


def test_folders_are_not_recounted_on_every_poll_of_a_big_disk(home, monkeypatch):
    """При скачивании файл базы растёт, и сводка папок большого Диска — секунда работы — считалась заново
    почти на каждый опрос, хотя должна раз в минуту."""
    disk_files(("Фото/a.jpg", "downloaded", None))
    monkeypatch.setattr(webapp.status, "SLOW_COUNT_SEC", -1.0)  # любая база считается большой
    counted = []
    summary = {"total": 1, "complete": 1, "names": ["Фото"]}
    monkeypatch.setattr(webapp.status, "disk_folders_summary", lambda db_file: counted.append(1) or summary)
    downloading = {"disk": {"running": True, "log_tail": [], "kind": "disk_download"}}
    monkeypatch.setattr(webapp.tasks.tm, "status", lambda: downloading)
    home.finished("stopped")
    assert [home()["sources"]["disk"]["folders"] for _ in range(3)] == [{"total": 1, "complete": 1}] * 3
    assert len(counted) == 1
    downloading["disk"]["running"] = False  # закончили — цифры снова точные
    home()
    assert len(counted) == 2
