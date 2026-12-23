"""Тесты общего модуля безлимита unlim_common."""

import json
import sqlite3

import pytest

import unlim_common as uc
from utils import EXIT_OUTAGE


def test_make_cid():
    cid = uc.make_cid("12345")
    assert cid.startswith("12345")
    assert len(cid) > len("12345")


def test_load_cookies_valid(tmp_path):
    cookies_path = tmp_path / "cookies.json"
    cookies_path.write_text(
        json.dumps([
            {"name": "Session_id", "value": "xyz"},
            {"name": "yandexuid", "value": "123"},
            {"name": "empty", "value": None},
            {"name": "empty_str", "value": ""},
        ]),
        encoding="utf-8",
    )
    loaded = uc.load_cookies(str(cookies_path))
    assert loaded == {"Session_id": "xyz", "yandexuid": "123"}


def test_load_cookies_missing(tmp_path):
    with pytest.raises(SystemExit):
        uc.load_cookies(str(tmp_path / "nonexistent.json"))


def test_load_cookies_invalid_format(tmp_path):
    cookies_path = tmp_path / "bad.json"
    cookies_path.write_text(json.dumps({"name": "val"}), encoding="utf-8")
    with pytest.raises(SystemExit):
        uc.load_cookies(str(cookies_path))


def test_load_cookies_malformed_entries(tmp_path):
    cookies_path = tmp_path / "cookies.json"
    cookies_path.write_text(
        json.dumps([
            "not a dict",
            12345,
            None,
            {"wrong_key": "val"},
            {"name": 999, "value": "abc"},
            {"name": "Session_id", "value": "valid_session"},
            {"name": "yandexuid", "value": 123},  # non-string value
        ]),
        encoding="utf-8",
    )
    loaded = uc.load_cookies(str(cookies_path))
    assert loaded == {"Session_id": "valid_session"}



def test_ensure_attempts_column(tmp_path):
    db_path = str(tmp_path / "test.db")
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE unlim_files (file_id TEXT PRIMARY KEY, name TEXT)"
    )
    con.commit()
    con.close()

    uc.ensure_attempts_column(db_path)

    con = sqlite3.connect(db_path)
    cols = {r[1] for r in con.execute("PRAGMA table_info(unlim_files)")}
    con.close()
    assert "attempts" in cols


def test_make_session(tmp_path):
    cookies = {"Session_id": "test_session", "yandexuid": "999"}
    session = uc.make_session(cookies=cookies)
    assert session.headers["User-Agent"] == uc.UA
    assert session.headers["Origin"] == uc.BASE
    assert session.cookies.get("Session_id", domain=".yandex.ru") == "test_session"


def test_get_sk_uid_auth_expired():
    class FakeResponse:
        url = "https://passport.yandex.ru/auth"
        status_code = 302
        text = "redirect to login"

    class FakeSession:
        def get(self, url, timeout=30):
            return FakeResponse()

    with pytest.raises(uc.AuthExpiredError):
        uc.get_sk_uid(FakeSession())


def test_get_sk_uid_success():
    class FakeResponse:
        url = "https://disk.yandex.ru/client/disk"
        status_code = 200
        text = '<html><script>{"sk":"my_test_sk","uid":"12345678"}</script></html>'

    class FakeSession:
        def get(self, url, timeout=30):
            return FakeResponse()

    sk, uid = uc.get_sk_uid(FakeSession())
    assert sk == "my_test_sk"
    assert uid == "12345678"


def test_get_all_clusters_pagination(monkeypatch):
    import unlim_download as ud

    calls = []

    def fake_api_call(s, sk, uid, method, params=None, retries=3):
        calls.append(params.copy())
        offset = params.get("offset", 0)
        if offset == 0:
            return {"items": [{"id": "c1"}, {"id": "c2"}]}
        elif offset == 2:
            return {"items": [{"id": "c3"}]}
        return {"items": []}

    monkeypatch.setattr(ud, "api_call", fake_api_call)
    clusters = ud.get_all_clusters(None, "sk", "uid", "psid", batch_size=2)
    assert len(clusters) == 3
    assert [c["id"] for c in clusters] == ["c1", "c2", "c3"]
    assert len(calls) == 2


@pytest.fixture()
def unlim_db(tmp_path, monkeypatch):
    import unlim_download as ud
    monkeypatch.setattr(ud, "DB_FILE", str(tmp_path / "unlim_state.db"))
    monkeypatch.setattr(ud, "_tls", __import__("threading").local())
    ud.db_init()
    return ud


def _unlim_item(name, size):
    return {"type": "file", "name": name, "path": f"/photounlim/{name}",
            "meta": {"size": size, "md5": "a" * 32, "mimetype": "image/jpeg"}}


def test_collect_via_list_pages_through_photounlim(unlim_db, monkeypatch, capsys):
    ud = unlim_db
    monkeypatch.setattr(ud, "LIST_PAGE", 2)
    root = {"type": "dir", "path": "/photounlim", "id": "/photounlim/"}
    pages = {0: [root, _unlim_item("a.jpg", 10), _unlim_item("b.jpg", 20)],
             2: [root, _unlim_item("c.jpg", 30)]}
    calls = []

    def fake_api_call(s, sk, uid, method, params=None, retries=3):
        assert method == "mpfs/list" and params["path"] == "/photounlim" and "size" in params["meta"]
        calls.append(params["offset"])
        return pages[params["offset"]]

    monkeypatch.setattr(ud, "api_call", fake_api_call)
    assert ud.collect_via_list(None, "sk", "uid") == 3
    assert calls == [0, 2]
    rows = ud.db().execute("SELECT file_id, name, size, md5, status FROM unlim_files ORDER BY name").fetchall()
    assert [tuple(r) for r in rows] == [
        ("/photounlim/a.jpg", "a.jpg", 10, "a" * 32, "pending"),
        ("/photounlim/b.jpg", "b.jpg", 20, "a" * 32, "pending"),
        ("/photounlim/c.jpg", "c.jpg", 30, "a" * 32, "pending"),
    ]
    assert "Найдено: 3 файлов" in capsys.readouterr().out  # строку читает Web UI


def test_collect_tells_rescue_about_folders_inside_unlim(unlim_db, monkeypatch, capsys):
    """Файлы во вложенных папках не собираются: Главная узнаёт об этом из строки nested_folders."""
    ud = unlim_db
    monkeypatch.setattr(ud, "LIST_PAGE", 3)
    root = {"type": "dir", "path": "/photounlim"}
    folders = [{"type": "dir", "path": f"/photounlim/{name}"} for name in ("Отпуск", "Дача", "Море", "Кот")]
    pages = {0: [root, *folders[:2], _unlim_item("a.jpg", 10)], 3: [root, *folders[2:]]}
    monkeypatch.setattr(ud, "api_call", lambda s, sk, uid, method, params=None, retries=3: pages[params["offset"]])
    assert ud.collect_via_list(None, "sk", "uid") == 1
    lines = [x for x in capsys.readouterr().out.splitlines() if x.startswith("nested_folders | ")]
    assert [json.loads(x.partition(" | ")[2]) for x in lines] == [
        {"count": 4, "examples": ["/photounlim/Отпуск", "/photounlim/Дача", "/photounlim/Море"]}]

    pages[0], pages[3] = [root, _unlim_item("a.jpg", 10)], []
    ud.collect_via_list(None, "sk", "uid")
    assert "nested_folders" not in capsys.readouterr().out


def test_collect_via_list_stops_when_yandex_repeats_pages(unlim_db, monkeypatch, capsys):
    """Яндекс отдаёт ту же страницу снова и снова: сбор не крутится бесконечно, «Найдено» не растёт."""
    ud = unlim_db
    monkeypatch.setattr(ud, "LIST_PAGE", 2)
    root = {"type": "dir", "path": "/photounlim"}
    calls = []

    def same_page(s, sk, uid, method, params=None, retries=3):
        calls.append(params["offset"])
        return [root, _unlim_item("a.jpg", 10), _unlim_item("b.jpg", 20)]

    monkeypatch.setattr(ud, "api_call", same_page)
    with pytest.raises(ud.ListBroken) as e:
        ud.collect_via_list(None, "sk", "uid")
    assert e.value.seen == 2 and "повторяет" in str(e.value)
    assert calls == [0, 2]
    assert ud.db().execute("SELECT COUNT(*) FROM unlim_files").fetchone()[0] == 2
    assert "Найдено: 4" not in capsys.readouterr().out


def test_collect_via_list_retries_a_page_in_the_middle(unlim_db, monkeypatch):
    """Сбой Яндекса на середине большого списка — повтор той же страницы, а не сбор с начала."""
    ud = unlim_db
    monkeypatch.setattr(ud, "LIST_PAGE", 2)
    monkeypatch.setattr(ud, "LIST_PAGE_PAUSES", (0, 0))
    root = {"type": "dir", "path": "/photounlim"}
    pages = {0: [root, _unlim_item("a.jpg", 10), _unlim_item("b.jpg", 20)], 2: [root, _unlim_item("c.jpg", 30)]}
    fails = {2: 2}
    calls = []

    def flaky(s, sk, uid, method, params=None, retries=3):
        off = params["offset"]
        calls.append(off)
        if fails.get(off):
            fails[off] -= 1
            raise RuntimeError("mpfs/list: HTTP 500")
        return pages[off]

    monkeypatch.setattr(ud, "api_call", flaky)
    assert ud.collect_via_list(None, "sk", "uid") == 3
    assert calls == [0, 2, 2, 2]


def test_collect_keeps_a_broken_list_and_does_not_mix_in_photoslice(unlim_db, monkeypatch, capsys):
    """Список оборвался посреди: найденное в базе, код 3 (не запоминать как полный), фотосрез не зовём."""
    ud = unlim_db
    monkeypatch.setattr(ud, "LIST_PAGE", 2)
    monkeypatch.setattr(ud, "LIST_PAGE_PAUSES", ())
    monkeypatch.setattr(ud, "load_cookies", lambda: {})
    monkeypatch.setattr(ud, "get_sk_uid", lambda s: ("sk", "uid"))
    photoslice = []
    monkeypatch.setattr(ud, "collect_via_photoslice", lambda *a: photoslice.append(1))
    root = {"type": "dir", "path": "/photounlim"}

    def broken_after_first(s, sk, uid, method, params=None, retries=3):
        if params["offset"]:
            raise RuntimeError("mpfs/list: HTTP 504")
        return [root, _unlim_item("a.jpg", 10), _unlim_item("b.jpg", 20)]

    monkeypatch.setattr(ud, "api_call", broken_after_first)
    assert ud.cmd_collect() == EXIT_OUTAGE
    assert not photoslice
    assert ud.db().execute("SELECT COUNT(*) FROM unlim_files").fetchone()[0] == 2
    out = capsys.readouterr().out
    assert "Уже найденное сохранено: 2 файла" in out
    assert "получен не полностью" in out


def test_photoslice_takes_only_unlim_files_and_no_second_copies(unlim_db, monkeypatch):
    """Фотосрез отдаёт все фото аккаунта: фото Диска и корзины не берём, найденное mpfs/list — не дублируем."""
    ud = unlim_db
    ud.db().execute("INSERT INTO unlim_files (file_id, name, size, status) "
                    "VALUES ('/photounlim/a.jpg', 'a.jpg', 10, 'downloaded')")
    items = [{"id": i, "name": i.rsplit("/", 1)[-1], "size": 1} for i in (
        "photounlim:/a.jpg", "photounlim:/b.jpg", "/disk/Фотокамера/c.jpg", "disk:/d.jpg", "/trash/e.jpg")]
    monkeypatch.setattr(ud, "api_call", lambda *a, **k: {"clusters": {"fetched": [{"id": "c1", "items": items}]}})
    assert ud.fetch_cluster_resources(None, "sk", "uid", "psid", [{"cluster_id": "c1", "size": 5}]) == 1
    ids = {r[0] for r in ud.db().execute("SELECT file_id FROM unlim_files")}
    assert ids == {"/photounlim/a.jpg", "photounlim:/b.jpg"}


def test_save_listed_files_does_not_duplicate_photoslice_rows(unlim_db):
    ud = unlim_db
    ud.db().execute("INSERT INTO unlim_files (file_id, name, size, status) "
                    "VALUES ('photounlim:/a.jpg', 'a.jpg', 0, 'downloaded')")
    assert ud.save_listed_files([_unlim_item("a.jpg", 10), _unlim_item("b.jpg", 20)]) == 1
    rows = {r["file_id"]: (r["size"], r["md5"], r["status"]) for r in ud.db().execute("SELECT * FROM unlim_files")}
    assert rows["photounlim:/a.jpg"] == (10, "a" * 32, "downloaded")  # дополнен, не задублирован
    assert rows["/photounlim/b.jpg"][2] == "pending"
    assert len(rows) == 2


def test_listing_forgets_trash_mark_of_a_restored_file(unlim_db):
    """Файл вернули из Корзины — он снова в списке Яндекса, и чистка снова может его предложить."""
    ud = unlim_db
    ud.save_listed_files([_unlim_item("a.jpg", 10)])
    ud.db().execute("UPDATE unlim_files SET status='downloaded', trashed_at=1")
    ud.save_listed_files([_unlim_item("a.jpg", 10)])
    row = ud.db().execute("SELECT status, trashed_at FROM unlim_files").fetchone()
    assert tuple(row) == ("downloaded", None)


def test_reset_failed_files_migrates_a_database_from_an_old_version(tmp_path):
    """Web UI сбрасывает ошибки до сбора списка: база без attempts не должна ронять его."""
    db_path = str(tmp_path / "unlim_state.db")
    con = sqlite3.connect(db_path)
    con.executescript(
        "CREATE TABLE unlim_files (file_id TEXT PRIMARY KEY, name TEXT, size INTEGER, md5 TEXT,"
        " status TEXT DEFAULT 'pending', local_path TEXT, error TEXT, worker_id INTEGER,"
        " assigned_at TIMESTAMP, downloaded_at TIMESTAMP);"
        "INSERT INTO unlim_files (file_id, status, error) VALUES ('1', 'failed', 'boom'), ('2', 'pending', NULL);"
    )
    con.close()

    assert uc.reset_failed_files(db_path) == 1

    con = sqlite3.connect(db_path)
    cols = {r[1] for r in con.execute("PRAGMA table_info(unlim_files)")}
    rows = con.execute("SELECT file_id, status, attempts, error FROM unlim_files ORDER BY file_id").fetchall()
    con.close()
    assert {"attempts", "storage_host", "preview_path"} <= cols
    assert rows == [("1", "pending", 0, None), ("2", "pending", 0, None)]


def test_reset_failed_files_without_a_file_list(tmp_path):
    """База есть, а таблицы файлов нет (воркер запускали до сбора списка) — сбрасывать нечего."""
    db_path = str(tmp_path / "unlim_state.db")
    uc.ensure_unlim_schema(db_path)  # так её создаёт воркер: только unlim_meta
    assert uc.reset_failed_files(db_path, include_in_progress=True) == 0


def test_old_photoslice_rows_outside_unlim_are_dropped(unlim_db, tmp_path, monkeypatch):
    """Фотосрез до октября 2026 отдавал все фото аккаунта, и с обычного Диска тоже.
    Их качает Диск — из очереди безлимита такие строки уходят, скачанное остаётся."""
    from utils import PREVIEW_DIRNAME

    ud = unlim_db
    monkeypatch.setattr(ud, "DOWNLOAD_DIR", str(tmp_path))
    preview = tmp_path / PREVIEW_DIRNAME / "_unlim" / "c.jpg.jpg"
    preview.parent.mkdir(parents=True)
    preview.write_bytes(b"jpeg")
    ud.db().executemany(
        "INSERT INTO unlim_files (file_id, name, size, status, preview_path) VALUES (?, ?, 0, ?, ?)",
        [("/photounlim/a.jpg", "a.jpg", "pending", None), ("photounlim:/b.jpg", "b.jpg", "failed", None),
         ("/disk/Фотокамера/c.jpg", "c.jpg", "pending", str(preview)), ("disk:/x.jpg", "x.jpg", "failed", None),
         ("/disk/y.jpg", "y.jpg", "downloaded", None), ("/disk/z.jpg", "z.jpg", "in_progress", None)],
    )
    assert ud.drop_rows_outside_unlim() == 2
    left = {r["file_id"]: r["status"] for r in ud.db().execute("SELECT file_id, status FROM unlim_files")}
    assert left == {"/photounlim/a.jpg": "pending", "photounlim:/b.jpg": "failed",
                    "/disk/y.jpg": "downloaded", "/disk/z.jpg": "in_progress"}
    assert not preview.exists()
    assert ud.drop_rows_outside_unlim() == 0


def test_collect_drops_old_rows_only_after_a_full_list(unlim_db, monkeypatch, capsys):
    ud = unlim_db
    monkeypatch.setattr(ud, "load_cookies", lambda: {})
    monkeypatch.setattr(ud, "get_sk_uid", lambda s: ("sk", "uid"))
    monkeypatch.setattr(ud, "collect_via_photoslice", lambda *a: None)
    ud.db().execute("INSERT INTO unlim_files (file_id, name, size, status) VALUES ('/disk/a.jpg', 'a.jpg', 0, 'pending')")

    def broken(*a, **k):
        raise RuntimeError("mpfs/list: HTTP 500")

    # Список не получен — неизвестно, что в безлимите: ничего не трогаем
    monkeypatch.setattr(ud, "api_call", broken)
    ud.cmd_collect()
    assert ud.db().execute("SELECT COUNT(*) FROM unlim_files").fetchone()[0] == 1

    # Безлимит пуст, список полный — старая строка Диска уходит из очереди
    monkeypatch.setattr(ud, "api_call", lambda *a, **k: [{"type": "dir", "path": "/photounlim"}])
    assert not ud.cmd_collect()
    assert ud.db().execute("SELECT COUNT(*) FROM unlim_files").fetchone()[0] == 0
    assert "их скачивает Диск" in capsys.readouterr().out


def test_changed_photo_goes_back_to_the_queue(unlim_db):
    """Фото изменили на Диске (другой MD5): скачанная копия устарела — качаем новую версию."""
    ud = unlim_db
    item = _unlim_item("a.jpg", 10)
    ud.save_listed_files([item])
    ud.db().execute("UPDATE unlim_files SET status='downloaded'")
    ud.save_listed_files([item])  # без изменений — остаётся скачанным
    assert ud.status_counts() == {"downloaded": 1}
    changed = dict(item, meta=dict(item["meta"], md5="b" * 32, size=12))
    ud.save_listed_files([changed])
    row = ud.db().execute("SELECT status, size, md5 FROM unlim_files").fetchone()
    assert tuple(row) == ("pending", 12, "b" * 32)


def test_relisting_writes_only_the_rows_that_changed(unlim_db):
    """Повторный сбор большого Безлимита почти ничего не меняет и не должен переписывать всю базу."""
    ud = unlim_db
    items = [dict(_unlim_item(f"{i}.jpg", 10), mtime=1_628_085_980) for i in range(20)]

    def written():
        before = ud.db().total_changes
        ud.save_listed_files(items)
        return ud.db().total_changes - before

    assert written() == 20 and written() == 0
    ud.db().execute("UPDATE unlim_files SET trashed_at = 1 WHERE name = '5.jpg'")  # вернули из Корзины
    items[3] = dict(items[3], meta=dict(items[3]["meta"], size=12))
    items[4] = dict(items[4], mtime=1_628_085_981)
    del items[6]["mtime"], items[7]["meta"]["md5"]  # Яндекс промолчал — прежнее не стираем
    assert written() == 3 and written() == 0
    rows = {r["name"]: r for r in ud.db().execute("SELECT * FROM unlim_files")}
    assert rows["3.jpg"]["size"] == 12 and rows["4.jpg"]["file_time"] == 1_628_085_981
    assert rows["5.jpg"]["trashed_at"] is None
    assert rows["6.jpg"]["file_time"] == 1_628_085_980 and rows["7.jpg"]["md5"] == "a" * 32


def test_listing_keeps_the_date_the_copy_will_get(unlim_db):
    """Дата съёмки (etime), а без неё — когда фото загрузили (mtime): её получит скачанная копия."""
    ud = unlim_db
    shot, uploaded = 1_439_180_741, 1_628_085_980
    ud.save_listed_files([
        dict(_unlim_item("a.jpg", 10), etime=shot, mtime=uploaded, ctime=uploaded),
        dict(_unlim_item("b.jpg", 10), mtime=uploaded, meta=dict(_unlim_item("b.jpg", 10)["meta"], etime=shot)),
        dict(_unlim_item("c.mp4", 20), mtime=uploaded),  # видео без даты съёмки
        dict(_unlim_item("d.jpg", 30), etime=0, mtime="мусор"),
        _unlim_item("e.jpg", 40),  # ответ без дат
    ])
    times = {name: when for name, when in ud.db().execute("SELECT name, file_time FROM unlim_files")}
    assert times == {"a.jpg": shot, "b.jpg": shot, "c.mp4": uploaded, "d.jpg": None, "e.jpg": None}
    ud.save_listed_files([_unlim_item("a.jpg", 10)])  # повтор без дат прежнюю не стирает
    assert ud.db().execute("SELECT file_time FROM unlim_files WHERE name='a.jpg'").fetchone()[0] == shot


def test_listing_asks_yandex_for_the_shot_date():
    import unlim_download as ud
    assert "etime" in ud.LIST_META.split(",")


def test_old_unlim_db_gets_the_date_columns(tmp_path):
    db = tmp_path / "unlim_state.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE unlim_files (file_id TEXT PRIMARY KEY, name TEXT, size INTEGER, status TEXT)")
    con.commit()
    con.close()
    uc.ensure_unlim_schema(str(db))
    con = sqlite3.connect(db)
    cols = {r[1] for r in con.execute("PRAGMA table_info(unlim_files)")}
    con.close()
    assert {"file_time", "dated"} <= cols


def test_collect_reports_a_full_disk_not_a_yandex_outage(unlim_db, monkeypatch, capsys):
    """База не записалась посреди списка (место кончилось): код 4 и «local_disk», а не «Яндекс не отвечает»."""
    import sqlite3

    ud = unlim_db
    monkeypatch.setattr(ud, "LIST_PAGE", 2)
    monkeypatch.setattr(ud, "load_cookies", lambda: {})
    monkeypatch.setattr(ud, "make_session", lambda cookies: type("S", (), {"close": lambda self: None})())
    monkeypatch.setattr(ud, "get_sk_uid", lambda s: ("sk", "uid"))
    root = {"type": "dir", "path": "/photounlim"}
    pages = {0: [root, _unlim_item("a.jpg", 10), _unlim_item("b.jpg", 20)], 2: [root, _unlim_item("c.jpg", 30)]}
    monkeypatch.setattr(ud, "api_call", lambda s, sk, uid, method, params=None, retries=3: pages[params["offset"]])
    real_save = ud.save_listed_files

    def save(items):
        if any(i["name"] == "c.jpg" for i in items):
            raise sqlite3.OperationalError("database or disk is full")
        return real_save(items)

    monkeypatch.setattr(ud, "save_listed_files", save)
    assert ud.cmd_collect() == ud.EXIT_DISK_FULL
    out = capsys.readouterr().out
    assert "local_disk |" in out and "server_50x" not in out and "фотосрез" not in out


def test_queue_knows_rows_from_the_old_photoslice_list(tmp_path):
    """Строки старого списка не из безлимита: сбор списка до скачивания уберёт их, иначе они
    ушли бы второй копией в _unlim."""
    import sqlite3

    from webapp.queue_db import unlim_has_rows_outside

    db = tmp_path / "unlim_state.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE unlim_files (file_id TEXT PRIMARY KEY, status TEXT)")
    con.executemany("INSERT INTO unlim_files VALUES (?, ?)",
                    [("/photounlim/a.jpg", "pending"), ("photounlim:/b.jpg", "pending"),
                     ("disk:/Фото/c.jpg", "downloaded")])
    con.commit()
    assert not unlim_has_rows_outside(db)
    con.execute("INSERT INTO unlim_files VALUES ('/disk/Фото/d.jpg', 'pending')")
    con.commit()
    con.close()
    assert unlim_has_rows_outside(db)


def test_load_cookies_supports_bom_and_text_formats(tmp_path):
    p = tmp_path / "cookies.json"
    p.write_text(
        "\ufeff" + json.dumps([
            {"name": "Session_id", "value": "s1", "domain": ".yandex.kz"},
            {"name": "yandexuid", "value": "u1", "domain": ".yandex.kz"},
            {"name": "sessionid2", "value": "s2", "domain": ".yandex.kz"},
        ]),
        encoding="utf-8",
    )
    loaded = uc.load_cookies(str(p))
    assert loaded == {"Session_id": "s1", "yandexuid": "u1", "sessionid2": "s2"}
    assert getattr(loaded, "base_url", None) == "https://disk.yandex.kz"
    sess = uc.make_session(loaded)
    assert sess.headers["Origin"] == "https://disk.yandex.kz"
    assert sess.cookies.get("Session_id", domain=".yandex.kz") == "s1"


def test_get_sk_uid_captcha_is_unavailable_not_auth_expired():
    class CaptchaResp:
        url = "https://disk.yandex.ru/showcaptcha?retpath=..."
        status_code = 403
        text = "<html>SmartCaptcha</html>"

    class FakeSession:
        def get(self, url, timeout=30):
            return CaptchaResp()

    with pytest.raises(uc.YandexUnavailableError):
        uc.get_sk_uid(FakeSession())


def test_get_sk_uid_guest_uid_zero_is_auth_expired():
    class GuestResp:
        url = "https://disk.yandex.ru/client/disk"
        status_code = 200
        text = '<html>{"sk":"u123","uid":"0"}</html>'

    class FakeSession:
        def get(self, url, timeout=30):
            return GuestResp()

    with pytest.raises(uc.AuthExpiredError):
        uc.get_sk_uid(FakeSession())


def test_get_sk_uid_escaped_and_photo_fallback():
    seen = []

    class Resp:
        def __init__(self, url, text):
            self.url = url
            self.status_code = 200
            self.text = text

    class FakeSession:
        def get(self, url, timeout=30):
            seen.append(url)
            if url.endswith("/client/disk"):
                return Resp(url, "<html>no state here</html>")
            return Resp(url, r'<html>\"sk\":\"esc_sk_9\",\"uid\":\"987654\"</html>')

    sk, uid = uc.get_sk_uid(FakeSession())
    assert (sk, uid) == ("esc_sk_9", "987654")
    assert len(seen) == 2 and seen[1].endswith("/client/photo")


def test_api_call_captcha_403_retries_and_bad_sk_raises_auth(monkeypatch):
    monkeypatch.setattr(uc.time, "sleep", lambda _: None)
    calls = []

    class Resp:
        def __init__(self, status_code, text, json_data=None):
            self.status_code = status_code
            self.text = text
            self.headers = {}
            self._json = json_data

        def json(self):
            return self._json

    class CaptchaThenOk:
        def post(self, url, params=None, json=None, timeout=120):
            calls.append(1)
            if len(calls) == 1:
                return Resp(403, "<html>showcaptcha smartcaptcha</html>")
            return Resp(200, "[]", [])

    assert uc.api_call(CaptchaThenOk(), "sk", "1", "mpfs/list") == []
    assert len(calls) == 2

    class BadSk:
        def post(self, url, params=None, json=None, timeout=120):
            return Resp(200, '{"error":{"id":"bad_sk"}}', {"error": {"id": "bad_sk"}})

    with pytest.raises(uc.AuthExpiredError):
        uc.api_call(BadSk(), "old_sk", "1", "mpfs/list")


def test_collect_via_list_refreshes_expired_sk_midway(unlim_db, monkeypatch):
    ud = unlim_db
    monkeypatch.setattr(ud, "LIST_PAGE", 2)
    root = {"type": "dir", "path": "/photounlim"}
    pages = {0: [root, _unlim_item("a.jpg", 10), _unlim_item("b.jpg", 20)],
             2: [root, _unlim_item("c.jpg", 30)]}
    sk_seen = []

    def fake_api_call(s, sk, uid, method, params=None, retries=3):
        sk_seen.append((params["offset"], sk))
        if params["offset"] == 2 and sk == "old_sk":
            raise uc.AuthExpiredError("HTTP 403")
        return pages[params["offset"]]

    monkeypatch.setattr(ud, "api_call", fake_api_call)
    monkeypatch.setattr(ud, "get_sk_uid", lambda s: ("fresh_sk", "uid"))
    assert ud.collect_via_list(object(), "old_sk", "uid") == 3
    assert sk_seen == [(0, "old_sk"), (2, "old_sk"), (2, "fresh_sk")]


def test_api_call_does_not_sleep_after_final_attempt_and_scrubs_urls(monkeypatch, caplog):
    import logging

    sleeps = []
    monkeypatch.setattr(uc.time, "sleep", sleeps.append)

    class Fail500:
        def post(self, url, params=None, json=None, timeout=120):
            return type(
                "R", (),
                {"status_code": 502, "text": "err https://s1.storage.yandex.net/secret?sig=TOPSECRET", "headers": {}},
            )()

    with caplog.at_level(logging.WARNING, logger="unlim"):
        with pytest.raises(RuntimeError) as exc:
            uc.api_call(Fail500(), "sk", "1", "mpfs/list", retries=3)
    assert len(sleeps) == 2  # спали только между попытками (после 1-й и 2-й), не после 3-й
    assert "TOPSECRET" not in str(exc.value)

    sleeps.clear()

    class BoomSess:
        def post(self, url, params=None, json=None, timeout=120):
            raise RuntimeError("broken https://s1.storage.yandex.net/p?token=SECRET2")

    with caplog.at_level(logging.WARNING, logger="unlim"):
        with pytest.raises(RuntimeError) as exc2:
            uc.api_call(BoomSess(), "sk", "1", "mpfs/list", retries=2)
    assert len(sleeps) == 1
    assert "SECRET2" not in str(exc2.value)
    assert any("mpfs/list ошибка" in r.getMessage() and "SECRET2" not in r.getMessage() for r in caplog.records)


def test_connect_unlim_db_isolation_none_and_closes_on_error(tmp_path, monkeypatch):
    db_path = str(tmp_path / "u.db")
    c = uc.connect_unlim_db(db_path)
    try:
        assert c.isolation_level is None
    finally:
        c.close()

    closed = []

    class BadConn:
        row_factory = None

        def execute(self, sql):
            raise sqlite3.OperationalError("pragma failed")

        def close(self):
            closed.append(1)

    monkeypatch.setattr(uc.sqlite3, "connect", lambda *a, **kw: BadConn())
    with pytest.raises(sqlite3.OperationalError, match="pragma failed"):
        uc.connect_unlim_db(db_path)
    assert closed == [1]


def test_make_session_sets_secure_cookies_and_missing_required_cookies_domain_alignment():
    s = uc.make_session({"Session_id": "s1", "yandexuid": "u1", "sessionid2": "s2"})
    cookies = list(s.cookies)
    assert cookies and all(c.secure for c in cookies)
    s.close()

    split_domains = [
        {"name": "Session_id", "value": "s1", "domain": ".yandex.ru"},
        {"name": "sessionid2", "value": "s2", "domain": ".yandex.ru"},
        {"name": "yandexuid", "value": "u1", "domain": ".yandex.com"},
    ]
    assert uc.missing_required_cookies(split_domains) == ["yandexuid"]

    mixed_foreign = [
        {"name": "Session_id", "value": "s1", "domain": ".yandex.ru"},
        {"name": "sessionid2", "value": "s2", "domain": ".yandex.ru"},
        {"name": "yandexuid", "value": "u1", "domain": "passport.yandex.ru"},
    ]
    assert uc.missing_required_cookies(mixed_foreign) == ["yandexuid"]

    all_single_domain = [
        {"name": "Session_id", "value": "s1", "domain": ".yandex.kz"},
        {"name": "sessionid2", "value": "s2", "domain": ".yandex.kz"},
        {"name": "yandexuid", "value": "u1", "domain": ".yandex.kz"},
    ]
    assert uc.missing_required_cookies(all_single_domain) == []


def test_unlim_verify_cache_logs_read_error_and_normalizes_writes(tmp_path, caplog):
    import logging

    from utils import path_key

    bad_db = tmp_path / "corrupt.db"
    bad_db.write_bytes(b"not a sqlite file")
    with caplog.at_level(logging.WARNING, logger="unlim"):
        assert uc.get_unlim_verify_cache(str(bad_db)) == {}
    assert any("unlim_verify_cache" in r.getMessage() for r in caplog.records)

    good_db = str(tmp_path / "good.db")
    p1 = str(tmp_path / "Sub" / "A.JPG")
    p2 = str(tmp_path / "Sub" / "." / "A.JPG")
    uc.save_unlim_verify_cache([(p1, 10, 100, "a" * 32), (p2, 10, 200, "b" * 32)], good_db)
    con = sqlite3.connect(good_db)
    rows = con.execute("SELECT local_path, mtime_ns, md5 FROM unlim_verify_cache").fetchall()
    con.close()
    assert rows == [(path_key(p1), 200, "b" * 32)]


def test_unlim_download_close_db_photoslice_partial_and_non_disk_sqlite_error(unlim_db, monkeypatch, capsys):
    from utils import EXIT_PARTIAL

    ud = unlim_db
    # 1. close_db() закрывает соединение и сбрасывает _tls.c
    assert ud.db() is not None
    ud.close_db()
    assert getattr(ud._tls, "c", None) is None

    # 2. collect_via_photoslice возвращает EXIT_OUTAGE при failed_batches > 0, даже если added_total > 0
    monkeypatch.setattr(ud, "CLUSTER_BATCH", 1)
    monkeypatch.setattr(ud, "init_snapshot", lambda s, sk, uid: "ps1")
    monkeypatch.setattr(ud, "get_all_clusters", lambda s, sk, uid, psid: [{"id": "c1", "size": 1}, {"id": "c2", "size": 1}])
    monkeypatch.setattr(ud.time, "sleep", lambda _: None)

    def flaky_clusters(s, sk, uid, psid, batch):
        if batch[0]["cluster_id"] == "c1":
            return 1
        raise RuntimeError("HTTP 502")

    monkeypatch.setattr(ud, "fetch_cluster_resources", flaky_clusters)
    assert ud.collect_via_photoslice(None, "sk", "uid") == EXIT_OUTAGE

    # 3. Не-дисковая sqlite3.Error не маскируется под server_50x
    monkeypatch.setattr(ud, "load_cookies", lambda: {})
    monkeypatch.setattr(ud, "make_session", lambda cookies: type("S", (), {"close": lambda self: None})())
    monkeypatch.setattr(ud, "get_sk_uid", lambda s: ("sk", "uid"))
    monkeypatch.setattr(ud, "api_call", lambda *a, **k: [{"type": "dir", "path": "/photounlim"}, _unlim_item("a.jpg", 10)])

    def malformed(_items):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(ud, "save_listed_files", malformed)
    assert ud.cmd_collect() == EXIT_PARTIAL
    out = capsys.readouterr().out
    assert "server_50x" not in out and "Ошибка локальной базы" in out
    assert getattr(ud._tls, "c", None) is None  # close_db() вызвался в finally
