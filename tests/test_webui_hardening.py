"""Локальный пульт: чужие сайты, гонки с «Остановить», секреты в отчёте, права на файлы."""

import os
import stat
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

import utils
import webapp.access
import webapp.config
import webapp.control
import webapp.logs
import webapp.paths
import webapp.rescue
import webapp.tasks
import webui


@pytest.fixture()
def client():
    return TestClient(webui.app, headers={"Host": "localhost:8000"})


@pytest.mark.parametrize("site,code", [("cross-site", 403), ("same-site", 403), ("same-origin", 200), (None, 200)])
def test_other_sites_cannot_trigger_api_gets(client, site, code):
    """<img src="http://127.0.0.1:8000/api/logs/bundle"> с чужого сайта не пишет архивы и не тратит
    лимит запросов к Яндексу: браузер помечает такой запрос Sec-Fetch-Site: cross-site."""
    headers = {"Sec-Fetch-Site": site} if site else {}
    assert client.get("/api/hello", headers=headers).status_code == code
    # Сам интерфейс открывается по ссылке откуда угодно
    assert client.get("/", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200


def test_support_bundle_has_no_signed_links(client, monkeypatch):
    webapp.paths.LOG_DIR.mkdir(parents=True, exist_ok=True)
    (webapp.paths.LOG_DIR / "backup.log").write_text(
        "FAIL | http_error | 403 Client Error: Forbidden for url: "
        "https://downloader.disk.yandex.ru/disk/abc?uid=42&rtoken=SECRET | 1 | disk:/a.jpg\n", encoding="utf-8")
    monkeypatch.setattr(webapp.logs, "support_info", lambda: {"tail": "url: /rdisk/x?rtoken=SECRET2 (Caused by)"})
    bundle = webapp.logs.build_support_bundle()
    with zipfile.ZipFile(bundle) as zf:
        text = "".join(zf.read(n).decode("utf-8") for n in zf.namelist())
    assert "SECRET" not in text and "uid=42" not in text
    assert "downloader.disk.yandex.ru" in text and "disk:/a.jpg" in text
    # Журналы в архиве — со своим временем изменения, а не 1980-01-01: по нему ищут, когда что было
    with zipfile.ZipFile(bundle) as zf:
        assert zf.getinfo("backup.log").date_time[0] >= 2024


def test_relist_right_after_a_wait_round_is_kept():
    """«Обновить список» в ту секунду, когда ветка проснулась после ожидания и считает базу перед
    скачиванием: просьба не теряется, а исполняется после шага — как во время скачивания."""
    r = webapp.rescue.Rescue()
    hold = threading.Event()
    r._thread = threading.Thread(target=hold.wait, daemon=True)
    b = r.branches["disk"]
    b.thread = threading.Thread(target=hold.wait, daemon=True)
    r._thread.start()
    b.thread.start()
    try:
        b.state, b.prepared = "checking", False  # первый подсчёт: prepare соберёт список сам
        assert r.relist("disk") == (True, "Список и так собирается прямо сейчас") and not b.relist
        b.prepared = True  # после ожидания: prepare уже не запустится
        ok, _ = r.relist("disk")
        assert ok is True and b.relist is True
    finally:
        hold.set()


def test_nothing_starts_after_stop():
    """Воркер, запущенный в ту же секунду, что нажали «Остановить», качал бы дальше."""
    r = webapp.rescue.Rescue()
    started = []
    orig = webapp.tasks.tm.start
    webapp.tasks.tm.start = lambda slot, script, args: (started.append(slot), (True, "ok"))[1]
    try:
        r._stop_evt.set()
        assert r._own_start("unlim_w1", "unlim_worker.py", [])[0] is False
        assert started == []
    finally:
        webapp.tasks.tm.start = orig


def test_branch_waiting_for_a_new_token_resumes_when_it_is_saved(client, monkeypatch):
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": True, "login": "t"})
    r = webapp.rescue.Rescue()
    r._thread = threading.Thread(target=lambda: None)
    monkeypatch.setattr(r, "is_running", lambda: True)
    b = r.branches["disk"]
    b.state, b.action = "needs_action", "token"
    restarted = []
    monkeypatch.setattr(r, "_restart_branch", lambda br: restarted.append(br.name))
    monkeypatch.setattr(webapp.rescue, "rescue", r)
    assert client.post("/api/config/token", json={"token": "y0_new-token"}).json()["ok"]
    assert restarted == ["disk"]
    # Ветка, которая не ждёт доступа, не перезапускается
    b.state, b.action = "waiting", None
    assert r.resume_access("disk") is False


def test_settings_saved_at_once_do_not_overwrite_each_other():
    """Переключатели в настройках шлют запросы независимо: оба значения должны остаться."""
    webapp.config.ensure_env_file()
    errors = []

    def save(key):
        try:
            for i in range(15):
                webapp.config.env_set_verified(key, str(i))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=save, args=(k,)) for k in ("GENTLE_MODE", "YADISK_PREVIEWS")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    from dotenv import dotenv_values
    saved = dotenv_values(webapp.paths.ENV_FILE)
    assert saved.get("GENTLE_MODE") == "14" and saved.get("YADISK_PREVIEWS") == "14"


@pytest.mark.skipif(utils.IS_WINDOWS, reason="права доступа POSIX")
def test_token_and_cookies_are_readable_only_by_the_owner(client, monkeypatch):
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": True, "login": "t", "used": 1})
    client.post("/api/config/token", json={"token": "y0_secret"})
    assert stat.S_IMODE(os.stat(webapp.paths.ENV_FILE).st_mode) == 0o600
    cookies = [{"name": n, "value": "v", "domain": ".yandex.ru"} for n in ("Session_id", "yandexuid", "sessionid2")]
    assert client.post("/api/cookies", json={"cookies": cookies}).status_code == 200
    assert stat.S_IMODE(os.stat(webapp.paths.COOKIES_FILE).st_mode) == 0o600


@pytest.mark.parametrize("bad", ["/data/${HOME}/x", "/data/a\x00b", "/data/a\nb"])
def test_download_dir_with_expansions_or_control_chars_is_refused(bad):
    ok, _ = utils.is_safe_download_dir(bad)
    assert not ok


def test_download_dir_cannot_be_the_program_folder(client):
    for d in (webapp.paths.PROJECT, webapp.paths.PROJECT / "logs", webapp.paths.PROJECT / "webui_assets" / "x"):
        r = client.post("/api/config/download_dir", json={"download_dir": str(d)})
        assert r.status_code == 400, d
    ok = client.post("/api/config/download_dir", json={"download_dir": str(webapp.paths.PROJECT / "downloads")})
    assert ok.status_code == 200


def test_downloads_wait_for_a_running_sort(client, monkeypatch):
    """Сортировка переносит файлы: запуск скачивания посреди неё перепутал бы их."""
    monkeypatch.setattr(webapp.control, "organize_moving", lambda: True)
    res = client.post("/api/rescue/start").json()
    assert res["ok"] is False and "сортировк" in res["msg"]
    assert client.post("/api/config/download_dir", json={"download_dir": "/tmp/x"}).status_code == 409


def test_csrf_guard_security_headers_referer_and_form_content_types(client):
    """Referrer-Policy на всех ответах; чужой Referer и простые HTML-формы без доверенного заголовка блокируются."""
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert r_index.headers.get("referrer-policy") == "no-referrer"
    csp = r_index.headers.get("content-security-policy") or ""
    assert "default-src 'self'" in csp and "script-src 'self'" in csp and "frame-ancestors 'none'" in csp

    # /guide сохраняет свой собственный CSP
    r_guide = client.get("/guide")
    if r_guide.status_code == 200:
        assert r_guide.headers.get("referrer-policy") == "no-referrer"
        assert "default-src 'none'" in (r_guide.headers.get("content-security-policy") or "")

    # Чужой Referer на POST -> 403
    assert client.post("/api/start/stop", headers={"Referer": "https://evil.example/page"}).status_code == 403
    # Свой Referer -> проходит middleware
    assert client.post("/api/start/stop", headers={"Referer": "http://localhost:8000/"}).status_code == 200

    # Простые HTML-формы без Origin / Sec-Fetch-Site: same-origin / X-Yadisk-UI: 1 -> 403
    for ctype in ("application/x-www-form-urlencoded", "multipart/form-data; boundary=x", "text/plain; charset=utf-8"):
        r = client.post("/api/start/stop", content=b"a=1", headers={"Content-Type": ctype})
        assert r.status_code == 403, ctype

    # С доверенным заголовком — проходит
    assert client.post(
        "/api/start/stop",
        content=b"a=1",
        headers={"Content-Type": "text/plain", "X-Yadisk-UI": "1"},
    ).status_code == 200
    assert client.post(
        "/api/start/stop",
        content=b"a=1",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Sec-Fetch-Site": "same-origin"},
    ).status_code == 200


def test_pages_reads_app_version_dynamically_from_utils(client, monkeypatch):
    """pages.py читает utils.APP_VERSION динамически через модуль."""
    monkeypatch.setattr(utils, "APP_VERSION", "9.8.7-test")
    assert client.get("/api/hello").json()["version"] == "9.8.7-test"
    assert "9.8.7-test" in client.get("/").text


def test_inside_program_blocks_parent_project_and_arbitrary_subdirs_but_allows_downloads(client, tmp_path, monkeypatch):
    """Нельзя выбрать папку программы, её родителя или произвольную подпапку кроме downloads."""
    fake_proj = tmp_path / "app_root"
    (fake_proj / "downloads" / "sub").mkdir(parents=True)
    (fake_proj / "custom_dir").mkdir(parents=True)
    monkeypatch.setattr(webapp.paths, "PROJECT", fake_proj)

    for bad in (fake_proj, tmp_path, fake_proj / "custom_dir", fake_proj / "logs"):
        r = client.post("/api/config/download_dir", json={"download_dir": str(bad)})
        assert r.status_code == 400, bad
        ok_org, _ = webapp.control.is_safe_organize_path(str(bad))
        assert not ok_org, bad

    for good in (fake_proj / "downloads", fake_proj / "downloads" / "sub"):
        r = client.post("/api/config/download_dir", json={"download_dir": str(good)})
        assert r.status_code == 200, good
        ok_org, _ = webapp.control.is_safe_organize_path(str(good))
        assert ok_org, good


def test_support_scrub_and_info_hide_secrets_home_and_create_no_dbs(monkeypatch):
    """Отчёт для поддержки вырезает токены/куки/путь <HOME>/логин и не создаёт отсутствующие БД."""
    from pathlib import Path

    home = str(Path.home())
    checked = {"token": "y0_1234567890", "at": time.time(),
               "data": {"ok": True, "account": {"login": "alice_secret_login", "used": 10, "total": 100}}}
    for key, value in checked.items():  # проверено только что: иначе программа перепроверила бы ключ у Яндекса
        monkeypatch.setitem(webapp.access._token_check_cache, key, value)
    sample = (
        f"token=AQAA1234567890 sessguard=SG_VAL yandex_login=bob_user L=L_COOKIE_VAL\n"
        f"Cookie: Session_id=abc; foo=bar\n"
        f"path={home}\\Documents\\a.jpg user=alice_secret_login"
    )
    scrubbed = webapp.logs._scrub_support_text(sample)
    for secret in ("AQAA1234567890", "SG_VAL", "bob_user", "L_COOKIE_VAL", "Session_id=abc", home, "alice_secret_login"):
        assert secret not in scrubbed, f"leaked {secret!r} in {scrubbed!r}"
    assert "<HOME>" in scrubbed

    # support_info() не создаёт ни одной отсутствующей БД и скрывает логин и <HOME>
    monkeypatch.setenv("YA_DISK_TOKEN", "y0_1234567890")
    monkeypatch.setenv("DOWNLOAD_DIR", str(Path.home() / "yadisk_dl"))
    info = webapp.logs.support_info()
    assert info["config"]["login"] == "<REDACTED>"
    assert home not in info["config"]["download_dir"]
    for db_path in (
        webapp.paths.DB_FILE,
        webapp.paths.UNLIM_DB_FILE,
        webapp.paths.LINKS_DB_FILE,
        webapp.paths.UPLOAD_DB_FILE,
        webapp.paths.PEOPLE_DB_FILE,
    ):
        assert not db_path.exists(), f"support_info created {db_path}"
