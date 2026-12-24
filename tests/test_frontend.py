"""Проверки интерфейса 2.0 без браузера: синтаксис, id, действия, статика, тексты."""

import copy
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import utils
import webapp.access
import webapp.demo
import webapp.folders
import webapp.paths
import webapp.queue_db
import webapp.rescue_view
import webui

ASSETS = Path(webapp.paths.TEMPLATES_DIR)
APP_HTML = ASSETS / "app.html"
JS_FILES = sorted((ASSETS / "static" / "js").rglob("*.js"))


def _all_js() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in JS_FILES)


def test_there_is_a_new_ui():
    assert APP_HTML.exists()
    assert len(JS_FILES) >= 9


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
@pytest.mark.parametrize("path", JS_FILES, ids=lambda p: p.relative_to(ASSETS / "static" / "js").as_posix())
def test_js_syntax(path):
    res = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert res.returncode == 0, res.stderr


def test_every_byid_exists_in_markup_or_templates():
    html = APP_HTML.read_text(encoding="utf-8")
    js = _all_js()
    ids = set(re.findall(r"byId\('([^']+)'\)", js))
    defined = set(re.findall(r'id="([^"$]+)"', html)) | set(re.findall(r'id="([^"$]+)"', js))
    missing = sorted(i for i in ids if i not in defined)
    assert not missing, f"нет элементов с id: {missing}"


def test_every_data_action_has_a_handler():
    html = APP_HTML.read_text(encoding="utf-8")
    js = _all_js()
    used = set(re.findall(r'data-action="([a-z0-9-]+)"', html + js))
    registered = set(re.findall(r"App\.action\('([a-z0-9-]+)'", js))
    assert used, "в интерфейсе нет действий"
    assert not sorted(used - registered), f"нет обработчиков: {sorted(used - registered)}"


def test_static_references_exist_and_have_proper_types():
    html = APP_HTML.read_text(encoding="utf-8")
    refs = re.findall(r'(?:src|href)="(/static/[^"?]+)', html)
    assert refs
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    for ref in refs:
        assert (ASSETS / ref.removeprefix("/")).exists(), ref
        resp = client.get(ref)
        assert resp.status_code == 200, ref
        ctype = resp.headers["content-type"]
        assert ("javascript" in ctype) if ref.endswith(".js") else ("css" in ctype), (ref, ctype)


def test_no_markdown_file_names_in_ui_text():
    # .md — домен верхнего уровня: Telegram и браузеры делают из имени файла мёртвую ссылку
    text = APP_HTML.read_text(encoding="utf-8") + _all_js()
    assert not re.findall(r"\b[\w-]+\.md\b", text)


def test_sorting_never_promises_that_nothing_is_deleted():
    # «Разложить файлы» удаляет опустевшие папки и разбирает папки Диска — обещать обратное нельзя
    text = APP_HTML.read_text(encoding="utf-8") + _all_js()
    assert not re.search(r"ничего не удаля(ется|ет)", text, re.IGNORECASE)


def test_index_serves_the_ui_with_versioned_static():
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    page = client.get("/").text
    assert "/static/js/core.js?v=" in page and "__APP_VERSION__" not in page
    assert utils.APP_VERSION in page
    # Закладки на прежний интерфейс (удалён в 2.7.1) открывают этот же
    assert client.get("/", params={"ui": "old"}).text == page


def test_demo_states_are_complete(monkeypatch):
    monkeypatch.setenv("YADISK_DEMO", "1")
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    for state in webapp.demo.DEMO_STATES:
        st = client.get(f"/api/status?demo={state}").json()
        assert st["demo"] == state
        r = st["rescue"]
        assert r["headline"], state
        assert set(r["sources"]) == {"disk", "unlim"}
    # Без YADISK_DEMO демо выключено — настоящий статус
    monkeypatch.delenv("YADISK_DEMO")
    assert client.get("/api/status?demo=waiting").json()["demo"] is None


# Главная в node: заглушки DOM, на входе — /api/status, на выходе — разметка блоков
_HOME_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const nodes = {};
const el = () => ({ innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
  addEventListener() {}, setAttribute() {}, classList: { add() {}, remove() {}, toggle() {} } });
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: el,
  querySelectorAll: () => [], querySelector: () => null, getElementById: (id) => (nodes[id] = nodes[id] || el()) });
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
for (const f of ['core.js', 'shared.js', 'components.js', 'flag.js', 'screens/home.js']) require(path.join(process.env.JS_DIR, f));
window.App.screens.home.update(JSON.parse(require('fs').readFileSync(0, 'utf8')));
process.stdout.write(JSON.stringify({ stats: nodes['home-stats'].innerHTML, where: nodes['home-where'].innerHTML,
  space: nodes['home-space'].innerHTML, sources: nodes['home-sources'].innerHTML, actions: nodes['home-actions'].innerHTML }));
"""


def _render_home(status: dict) -> dict:
    res = subprocess.run(["node", "-e", _HOME_HARNESS], input=json.dumps(status), capture_output=True,
                         text=True, encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.replace("\u00a0", " "))


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_folder_size_says_more_when_not_fully_counted(monkeypatch):
    # Большую папку программа не успевает посчитать — «больше X», а не заниженная цифра без пометки
    monkeypatch.setenv("YADISK_DEMO", "1")
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    paused = client.get("/api/status?demo=stopped").json()
    assert paused["rescue"]["sources"]["disk"]["folder"]["size_partial"] is True
    html = _render_home(paused)
    assert "<small>больше</small> 31,0 ГБ" in html["stats"]  # плитка «В папке»
    assert "Уже в папке: больше 31,0 ГБ" in html["where"]    # «Где мои файлы»

    done = client.get("/api/status?demo=done").json()
    assert done["rescue"]["sources"]["disk"]["folder"]["size_partial"] is False
    html = _render_home(done)
    assert "31,0 ГБ" in html["stats"] and "больше" not in html["stats"]
    assert "Уже в папке: 31,0 ГБ" in html["where"]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_home_warns_about_space_and_counts_complete_folders(monkeypatch):
    monkeypatch.setenv("YADISK_DEMO", "1")
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    low = _render_home(client.get("/api/status?demo=low_space").json())
    assert "Места на диске может не хватить" in low["space"] and "свободно 40,0 ГБ" in low["space"]
    assert "Выбрать другую папку" not in low["space"]  # идёт скачивание: папку меняют после остановки
    assert "Скачаны целиком: <b>2</b> из 6 папок" in low["sources"] and 'href="#/details/disk"' in low["sources"]
    assert _render_home(client.get("/api/status?demo=downloading").json())["space"] == ""
    paused = client.get("/api/status?demo=stopped").json()
    paused["rescue"]["space"]["short"] = True
    assert "Выбрать другую папку" in _render_home(paused)["space"]
    full = client.get("/api/status?demo=disk_full").json()
    full["rescue"]["space"]["short"] = True
    assert _render_home(full)["space"] == ""  # про место уже говорит баннер «нужно действие»
    assert "Все папки скачаны целиком" in _render_home(client.get("/api/status?demo=done").json())["sources"]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_home_offers_setup_even_after_a_previous_run(monkeypatch):
    # Ключ и доступ удалили после прошлого запуска: состояние «нужно действие» или «готово»,
    # а кнопка всё равно ведёт в настройку, а не пропадает или зовёт качать без доступа
    monkeypatch.setenv("YADISK_DEMO", "1")
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    st = client.get("/api/status?demo=setup").json()
    assert st["rescue"]["action"]["id"] == "setup"
    for state in ("idle", "needs_action", "done", "stopped"):
        st["rescue"]["state"] = state
        actions = _render_home(st)["actions"]
        assert 'data-action="go-setup"' in actions and "rescue-start" not in actions, state


# Та же Главная, но на выходе — все блоки: заголовок, плашка состояния, кнопки
_HOME_NODES_HARNESS = _HOME_HARNESS.split("process.stdout.write")[0] + r"""
process.stdout.write(JSON.stringify(Object.fromEntries(Object.entries(nodes).map(([k, v]) => [k, v.innerHTML || v.textContent]))));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_home_asks_for_a_new_key_when_only_the_disk_was_downloading(monkeypatch):
    # Качали только Диск, Яндекс перестал принимать ключ: на Главной кнопка «Получить новый ключ»,
    # а не рассказ о первой настройке без единой кнопки
    monkeypatch.setenv("YADISK_DEMO", "1")
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    st = client.get("/api/status?demo=token").json()
    no = {"ok": False}
    run = {"running": False, "started_at": 100.0, "finished_at": 200.0, "state": "failed", "next_retry_at": None,
           "branches": {"disk": {"state": "needs_action", "action": "token",
                                 "reason": "Яндекс перестал принимать ключ доступа к Диску"},
                        "unlim": {"state": "off"}}}
    st["rescue"] = webapp.rescue_view.build_rescue_status(run, st["disk"]["db"], webapp.queue_db.empty_db_stats(),
                                                          no, no, st["config"])
    st["token"], st["cookies"] = no, no
    res = subprocess.run(["node", "-e", _HOME_NODES_HARNESS], input=json.dumps(st), capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    home = json.loads(res.stdout)
    assert 'data-action="go-access" data-field="token"' in home["home-actions"]
    assert "Получить новый ключ" in home["home-actions"]
    assert home["home-headline"] == "Яндекс перестал принимать ключ доступа к Диску"
    assert "Нужно ваше действие" in home["home-pill"]
    assert "Начать настройку" not in res.stdout and 'class="how"' not in home["home-stats"]
    # Скачанное Диском видно, карточка Диска ждёт действия, а не «не подключён»
    assert "Скачано" in home["home-stats"] and ">800<" in home["home-stats"]
    disk_card = home["home-sources"].split('class="card source"')[1]
    assert "нужно действие" in disk_card and "Подключить Диск" not in disk_card


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_home_explains_a_full_disk_instead_of_an_outage(monkeypatch):
    # Подписка кончилась, Яндекс закрыл API: не «Яндекс не отвечает» и не «получите новый ключ»,
    # а сколько занято, срок в 44 дня и кнопка «продолжить» после продления
    monkeypatch.setenv("YADISK_DEMO", "1")
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    st = client.get("/api/status?demo=overdraft").json()
    res = subprocess.run(["node", "-e", _HOME_NODES_HARNESS], input=json.dumps(st), capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    home = json.loads(res.stdout)
    assert home["home-headline"] == "Диск переполнен — Яндекс закрыл программам доступ к нему"
    assert "130 ГБ" in home["home-subline"] and "44 дня" in home["home-subline"]
    assert 'data-action="rescue-start"' in home["home-actions"] and "Я продлил подписку" in home["home-actions"]
    assert "https://disk.yandex.ru/client/disk" in home["home-actions"]
    assert "Получить новый ключ" not in res.stdout and "не отвечает" not in res.stdout


# «Нас поддерживают»: строка внизу главной и суммы — в node, без браузера
_THANKS_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const el = () => ({ innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
  addEventListener() {}, setAttribute() {}, classList: { add() {}, remove() {}, toggle() {} } });
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: el,
  querySelectorAll: () => [], querySelector: () => null, getElementById: () => el() });
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
for (const f of ['core.js', 'shared.js', 'components.js']) require(path.join(process.env.JS_DIR, f));
const App = window.App;
const out = { money: [App.money(500, 'RUB'), App.money(12.5, 'USD'), App.money(null, 'RUB')],
  initials: [App.initials('Анна П.'), App.initials('сергей')] };
App.supporters = JSON.parse(require('fs').readFileSync(0, 'utf8'));
out.strip = App.thanksStrip();
App.supporters = { supporters: [], people: 0 };
out.empty = App.thanksStrip();
App.supporters = null;
out.loading = App.thanksStrip();
process.stdout.write(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_thanks_strip_names_and_money():
    sp = {"people": 5, "supporters": [
        {"name": "Анна П.", "amount": 500, "currency": "RUB"}, {"name": "Аноним", "amount": 100, "currency": "RUB"},
        {"name": "<b>Сергей</b>", "amount": 300, "currency": "RUB"}, {"name": "Анна П.", "amount": 50, "currency": "RUB"},
        {"name": "Мария К.", "amount": 1000, "currency": "RUB"}]}
    res = subprocess.run(["node", "-e", _THANKS_HARNESS], input=json.dumps(sp), capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    strip = out["strip"]
    # Аноним и повторный донат не занимают место среди трёх имён; имена экранируются
    assert "Анна П., &lt;b&gt;Сергей&lt;/b&gt;, Мария К. и ещё 2" in strip
    assert 'href="#/support"' in strip and "<b>Сергей" not in strip
    # Пока никто не поддержал — тихое приглашение, пока список не загрузился — ничего
    assert "Имена поддержавших появляются здесь" in out["empty"] and 'href="#/support"' in out["empty"]
    assert out["loading"] == ""
    assert out["money"][0].endswith("₽") and "500" in out["money"][0]
    assert "12,50" in out["money"][1] and out["money"][1].endswith("$")
    assert out["money"][2] == ""
    assert out["initials"] == ["АП", "С"]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_thanks_strip_puts_top_supporters_first():
    sp = {"people": 4, "top": [{"name": "Мария К.", "sums": [{"amount": 1000, "currency": "RUB"}], "donations": 1}],
          "supporters": [{"name": "Анна П.", "amount": 100, "currency": "RUB"}, {"name": "Сергей", "amount": 50, "currency": "RUB"},
                         {"name": "Мария К.", "amount": 1000, "currency": "RUB"}, {"name": "Олег", "amount": 10, "currency": "RUB"}]}
    res = subprocess.run(["node", "-e", _THANKS_HARNESS], input=json.dumps(sp), capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    assert "Мария К., Анна П., Сергей и ещё 1" in json.loads(res.stdout)["strip"]


# «Помогло? Поддержите»: когда карточка появляется и когда молчит — в node, без браузера
_DONATE_HARNESS = _THANKS_HARNESS.split("App.supporters = JSON.parse")[0] + r"""
const r = (state, files, extra) => Object.assign({ state, summary: { downloaded_files: files, downloaded_bytes: files * 1e6 } }, extra || {});
const fresh = { donated: false, closed: [] };
const m = (x, seen) => { const v = App.donateMoment(x, seen || fresh); return v && `${v.kind}:${v.key}`; };
const res = {
  done_small: m(r('done', 12)), done_big: m(r('done', 12345)),
  run_small: m(r('running', 999)), run_1000: m(r('running', 1500)), wait_10000: m(r('waiting', 10001)),
  closed: m(r('running', 1500), { donated: false, closed: ['m-1000'] }),
  closed_next: m(r('running', 10500), { donated: false, closed: ['m-1000'] }),
  done_after_close: m(r('done', 1500), { donated: false, closed: ['m-1000'] }),
  donated: m(r('done', 50000), { donated: true, closed: [] }),
  action: m(r('needs_action', 5000, { action: { id: 'token' } })), idle: m(r('idle', 5000)),
  nothing: m(r('done', 0)), stopped: m(r('stopped', 5000)),
  card: App.donateCard(App.donateMoment(r('done', 12345), fresh), 'https://dalink.to/x'),
  card_ms: App.donateCard(App.donateMoment(r('running', 10001), fresh), ''),
};
process.stdout.write(JSON.stringify(res));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_donate_card_asks_once_per_milestone():
    res = subprocess.run(["node", "-e", _DONATE_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    # Числа ru-RU разделяются неразрывным пробелом
    out = json.loads(res.stdout.replace("\u00a0", " ").replace(" ", " "))
    # «Готово» — всегда повод спросить, во время скачивания — только на круглых числах
    assert out["done_small"] == "done:m-0" and out["done_big"] == "done:m-10000"
    assert out["run_small"] is None and out["run_1000"] == "milestone:m-1000"
    assert out["wait_10000"] == "milestone:m-10000"
    # «Не сейчас» закрывает порог: до следующего порога — тишина, «Готово» на нём же — тоже
    assert out["closed"] is None and out["closed_next"] == "milestone:m-10000"
    assert out["done_after_close"] is None
    # «Уже поддерживаю», нужное действие, простой, пауза и ноль файлов — не спрашиваем
    for key in ("donated", "action", "idle", "nothing", "stopped"):
        assert out[key] is None, key
    assert "Программа помогла?" in out["card"] and 'href="https://dalink.to/x"' in out["card"]
    assert 'data-action="donate-open"' in out["card"] and 'data-key="m-10000"' in out["card"]
    assert "Уже 10 000 файлов на вашем компьютере" in out["card_ms"]
    assert "https://dalink.to/davronsvv" in out["card_ms"]


def _demo_statuses(monkeypatch) -> dict:
    monkeypatch.setenv("YADISK_DEMO", "1")
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    return {state: client.get(f"/api/status?demo={state}").json() for state in webapp.demo.DEMO_STATES}


# Флажок «От автора»: когда он появляется, когда карточка сворачивается и когда раскрывается
# снова — в node, хранилище, часы и клики подменены
_FLAG_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
global.setTimeout = (fn) => { fn(); return 0; };
const nodes = {};
const clicks = [];
const el = () => ({ innerHTML: '', textContent: '', className: '', dataset: {}, style: {}, addEventListener() {},
  setAttribute() {}, querySelector: () => null, classList: { add() {}, remove() {}, toggle() {} } });
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: el,
  querySelectorAll: () => [], querySelector: () => null, getElementById: (id) => (nodes[id] = nodes[id] || el()),
  addEventListener: (type, fn) => { if (type === 'click') clicks.push(fn); } });
const store = {};
let broken = false;
global.localStorage = {
  getItem: (k) => { if (broken) throw new Error('нет доступа'); return k in store ? store[k] : null; },
  setItem: (k, v) => { if (broken) throw new Error('нет доступа'); store[k] = String(v); },
};
global.matchMedia = () => ({ matches: false, addEventListener() {} });
for (const f of ['core.js', 'shared.js', 'components.js', 'flag.js', 'screens/home.js', 'screens/support.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
const st = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const DAY = 86400;
const base = st.done.rescue.finished_at;
let now = base * 1000;
Date.now = () => now;
const at = (days) => { now = (base + days * DAY) * 1000; };
// Новое удачное скачивание, закончившееся через days дней после первого
const done = (days) => Object.assign({}, st.done,
  { rescue: Object.assign({}, st.done.rescue, { finished_at: base + days * DAY }) });
const home = (s, visit) => {
  App.state.status = s;
  if (visit) App.screens.home.show();
  App.screens.home.update(s);
  return { pennant: nodes['home-flag'].innerHTML, card: nodes['home-flag-card'].innerHTML,
    donate: nodes['home-donate'].innerHTML };
};
// Клик по ссылке карточки: браузер сам откроет её, обработчики только видят событие
const clickLink = () => clicks.forEach((fn) => fn({ target: { closest: (sel) => (sel.includes('a[data-ask]') ? {} : null) } }));
const out = { quiet: {} };
for (const k of ['downloading', 'waiting', 'stopped', 'disk_full', 'token', 'done_partial']) {
  const h = home(st[k], true);
  out.quiet[k] = h.pennant + h.card;
}
out.partial_donate = home(st.done_partial).donate;
App.state.offline = true;
const off = home(st.done);
out.quiet.offline = off.pennant + off.card;
App.state.offline = false;
out.store_quiet = store['ydb.flag'] || null;

out.first = home(st.done);
out.first_store = JSON.parse(store['ydb.flag']);
out.evil = home(Object.assign({}, st.done, { telegram_url: 'https://t.me/x"><img src=x onerror=alert(1)>' })).card;
home(st.done);
App.actions['flag-later']();
out.later = home(st.done);
App.actions['flag-toggle']();
out.reopened = home(st.done);
App.actions['flag-toggle']();
out.closed = home(st.done);

at(10); out.soon = home(done(10), true);
at(31); out.visits = [1, 2, 3, 4].map(() => home(done(31), true));

at(62); out.before_click = home(done(62), true).card;
clickLink();
out.after_click = home(done(62));
out.click_store = store['ydb.flag'];
at(62 + 31); out.after_31 = home(done(62 + 31), true);
at(62 + 91); out.after_91 = home(done(62 + 91), true);

App.screens.support.mount(el());
App.screens.support.update(st.done);
out.apps = nodes['support-apps'].innerHTML;
out.note = nodes['support-flag'].innerHTML;
App.actions['app-owned']({ dataset: { app: 'vk' }, closest: () => null });
App.actions['app-owned']({ dataset: { app: '__proto__' }, closest: () => null });
App.screens.support.update(st.done);
out.apps_vk_owned = nodes['support-apps'].innerHTML;
out.card_vk_owned = home(done(62 + 91)).card;
App.actions['app-owned']({ dataset: { app: 'icloud' }, closest: () => null });
App.screens.support.update(st.done);
out.apps_none = nodes['support-apps'].innerHTML;
App.actions['flag-hide']();
App.screens.support.update(st.done);
out.note_hidden = nodes['support-flag'].innerHTML;
out.hidden = home(done(62 + 91));
App.actions['flag-hide']();
out.unhidden = home(done(62 + 91));
out.final_store = JSON.parse(store['ydb.flag']);

broken = true;  // приватный режим: хранилище бросает исключения
at(400); out.broken = home(done(400), true);
App.actions['flag-later']();
out.broken_later = home(done(400));
process.stdout.write(JSON.stringify(out));
"""

_FLAG_CARD_TEXT = "О сбоях Яндекса и ВК пишу в канале. Программы бесплатные, взнос любой суммы — по желанию."
_VK_URL = "https://github.com/PXSYS13/vk_backup"
_ICLOUD_URL = "https://github.com/PXSYS13/icloud_backup"


def _plain_links(html: str) -> list[str]:
    links = re.findall(r"<a [^>]*>", html)
    assert all('target="_blank"' in a and 'rel="noopener noreferrer"' in a for a in links), links
    return links


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_author_flag_after_a_finished_download(monkeypatch):
    statuses = _demo_statuses(monkeypatch)
    res = subprocess.run(["node", "-e", _FLAG_HARNESS], input=json.dumps(statuses), capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    # Идёт скачивание, ждём Яндекса, пауза, нужно действие, часть не скачалась, программа не
    # отвечает — флажка нет, и браузер ничего не запоминает
    assert out["quiet"] == dict.fromkeys(out["quiet"], ""), out["quiet"]
    assert out["store_quiet"] is None
    # «Скачано почти всё» по-прежнему спрашивает своей плашкой: флажок её не заменяет
    assert "Программа помогла?" in out["partial_donate"]

    # Первое удачное скачивание: флажок переливается, под главной карточкой — «Будем на связи»
    first = out["first"]
    assert 'class="pennant glow"' in first["pennant"] and "От автора" in first["pennant"]
    assert 'aria-expanded="true" aria-controls="flag-card"' in first["pennant"]
    card = first["card"]
    for text in ("Будем на связи", _FLAG_CARD_TEXT, "Подписаться</a>", "Поддержать</a>",
                 'data-action="flag-later">Не сейчас', "А ВКонтакте? VK Backup"):
        assert text in card, text
    assert f'href="{utils.TELEGRAM_CHANNEL}"' in card and f'href="{utils.DONATION_URL}"' in card
    assert f'href="{_VK_URL}"' in card and _ICLOUD_URL not in card
    assert len(_plain_links(card)) == 3
    assert first["donate"] == ""  # вторая просьба «Программа помогла?» рядом не появляется
    assert out["first_store"]["visits"] == 1
    assert "&quot;&gt;&lt;img" in out["evil"] and "<img" not in out["evil"]

    # «Не сейчас»: остаётся только флажок, он раскрывает и сворачивает карточку
    later = out["later"]
    assert later["card"] == "" and 'aria-expanded="false"' in later["pennant"]
    assert "glow" not in later["pennant"] and "aria-controls" not in later["pennant"]
    assert "Будем на связи" in out["reopened"]["card"] and 'aria-expanded="true"' in out["reopened"]["pennant"]
    assert "glow" not in out["reopened"]["pennant"] and out["closed"]["card"] == ""

    # Новое скачивание раньше чем через 30 дней — только флажок. Через 31 день карточка раскрывается
    # снова и держится три захода на Главную; на четвёртом остаётся флажок
    assert out["soon"]["card"] == "" and "От автора" in out["soon"]["pennant"]
    assert [bool(v["card"]) for v in out["visits"]] == [True, True, True, False]
    assert "glow" in out["visits"][0]["pennant"] and "glow" not in out["visits"][1]["pennant"]
    assert all("От автора" in v["pennant"] for v in out["visits"])

    # Переход в канал или к донату сворачивает карточку; браузер помнит время, а не куда нажали
    assert "Будем на связи" in out["before_click"]
    assert out["after_click"]["card"] == "" and "От автора" in out["after_click"]["pennant"]
    assert json.loads(out["click_store"])["clickedAt"]
    assert not re.search(r"t\.me|donationalerts|telegram|donat|href|http", out["click_store"])
    # После перехода карточка ждёт 90 дней, а не 30
    assert out["after_31"]["card"] == "" and "Будем на связи" in out["after_91"]["card"]

    # «Поддержать»: другие программы автора, «Уже есть» прячет карточку и тут, и во флажке
    apps = out["apps"]
    assert "Другие программы автора" in apps and len(_plain_links(apps)) == 2
    assert f'href="{_VK_URL}"' in apps and f'href="{_ICLOUD_URL}"' in apps
    assert "Бэкап ВКонтакте: переписки, фото, стена и друзья из официального архива ВК, без пароля." in apps
    assert ("Скачивает всю медиатеку iCloud Фото на компьютер, если вы больше не платите за iCloud+. "
            "Бета-версия.") in apps
    assert apps.count("Скачать</a>") == 2 and apps.count('data-action="app-owned"') == 2
    assert _VK_URL not in out["apps_vk_owned"] and _ICLOUD_URL in out["apps_vk_owned"]
    assert _VK_URL not in out["card_vk_owned"] and "Будем на связи" in out["card_vk_owned"]
    assert out["apps_none"] == ""
    # «Скрыть флажок» — переключатель: флажка нет совсем, второе нажатие возвращает его
    assert "Программа никуда не сообщает, нажали ли вы на ссылку." in out["note"]
    assert 'data-action="flag-hide" aria-pressed="false"' in out["note"] and "Скрыть флажок" in out["note"]
    assert 'aria-pressed="true"' in out["note_hidden"]
    assert out["hidden"] == {"pennant": "", "card": "", "donate": ""}
    assert "От автора" in out["unhidden"]["pennant"]
    # В хранилище одна запись: время, счётчик и отметки
    final = out["final_store"]
    assert set(final) <= {"lastFullAt", "lastBackupId", "visits", "expanded", "dismissed", "clickedAt", "hidden", "owned", "seasonShown"}
    assert final["owned"] == {"vk": True, "icloud": True}
    assert all(v is None or isinstance(v, (bool, int, float)) for k, v in final.items() if k not in ("owned", "seasonShown"))
    assert final.get("seasonShown") is None or re.fullmatch(r"ny-\d{4}", final["seasonShown"])
    # Хранилище недоступно — флажок работает и помнит до перезагрузки страницы
    assert "Будем на связи" in out["broken"]["card"] and out["broken_later"]["card"] == ""


def test_author_flag_makes_no_requests_and_no_popups():
    js = (ASSETS / "static" / "js" / "flag.js").read_text(encoding="utf-8")
    # Флажок ничего не запрашивает и не открывает сам: ссылки открывает человек, без окон и уведомлений
    for banned in ("fetch(", "App.api", "XMLHttpRequest", "sendBeacon", "WebSocket", "EventSource", "new Image",
                   "window.open", "App.toast", "App.confirm", "Notification", "style="):
        assert banned not in js, banned
    assert _plain_links(js)
    registered = set(re.findall(r"App\.action\('([a-z0-9-]+)'", _all_js()))
    assert {"flag-toggle", "flag-later", "flag-hide", "app-owned"} <= registered
    # Переливается не больше двух раз, а при «меньше движения» анимаций нет вовсе
    css = (ASSETS / "static" / "app.css").read_text(encoding="utf-8")
    glow = re.search(r"\.pennant\.glow\{animation:[^;}]*\s(\d+)\}", css)
    assert glow and int(glow.group(1)) <= 2
    assert re.search(r"@media \(prefers-reduced-motion:reduce\)\{\s*\*,\*::before,\*::after\{animation:none !important", css)


# Уведомления браузера: о чём сообщить, когда состояние сменилось, — в node, без браузера
_NOTIFY_HARNESS = _THANKS_HARNESS.split("App.supporters = JSON.parse")[0] + r"""
const R = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const m = (a, b, fired) => {
  const v = App.notifyMoment(a ? R[a] : null, R[b], fired || []);
  return v && { key: v.key, title: v.title, body: v.body, sticky: !!v.sticky };
};
const waitKey = m('downloading', 'waiting').key;
const res = {
  first: m(null, 'done'), done: m('downloading', 'done'), done_again: m('done', 'done'),
  done_next_poll: m('done', 'done_next_poll'), wait_next_poll: m('waiting', 'waiting_next_poll'),
  partial: m('waiting', 'done_partial'), token: m('downloading', 'token'), cookies: m('downloading', 'cookies'),
  full: m('downloading', 'disk_full'), lost_key: m('downloading', 'lost_key'), still: m('token', 'cookies'),
  wait: m('downloading', 'waiting'), wait_next_round: m('downloading', 'waiting', [waitKey]),
  wait_still: m('waiting', 'waiting'), crash: m('downloading', 'crash'), outage: m('downloading', 'outage'),
  quiet: ['ready', 'setup', 'listing', 'low_space', 'stopped'].map((x) => m('downloading', x)),
  marks: Object.fromEntries(['token', 'done', 'downloading', 'waiting', 'setup'].map((x) => [x, App.titleMark(R[x], false)])),
  offline: App.titleMark(R.downloading, true),
};
process.stdout.write(JSON.stringify(res));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_notification_once_per_transition(monkeypatch):
    r = {state: st["rescue"] for state, st in _demo_statuses(monkeypatch).items()}
    # Перезапуск после сбоя и «Яндекс не отвечает» программа повторит сама — звать человека незачем
    r["crash"] = copy.deepcopy(r["waiting"])
    r["crash"]["sources"]["disk"]["wait_kind"] = "crash"
    r["outage"] = copy.deepcopy(r["waiting"])
    for src in r["outage"]["sources"].values():
        src["wait_kind"] = "outage"
    # Ключ перестал работать, а Безлимит не подключён: вместо действия сервер присылает «настройку»
    r["lost_key"] = copy.deepcopy(r["token"])
    r["lost_key"]["action"] = r["setup"]["action"]
    # Следующий опрос демо: время начала пересчитано, состояние то же
    for state in ("done", "waiting"):
        r[f"{state}_next_poll"] = dict(r[state], started_at=r[state]["started_at"] + 1.5)
    res = subprocess.run(["node", "-e", _NOTIFY_HARNESS], input=json.dumps(r), capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    # Первый опрос после загрузки страницы — тишина: человек и так смотрит на экран
    assert out["first"] is None
    assert out["done"]["title"] == "Готово: все файлы сохранены" and out["done"]["sticky"]
    assert out["done"]["body"] == r["done"]["subline"] and "в папке" in out["done"]["body"]
    assert out["done_again"] is None and out["done_next_poll"] is None and out["wait_next_poll"] is None
    assert out["partial"]["title"] == "Скачано почти всё" and "Не скачались" in out["partial"]["body"]
    # Нужно действие — заголовок и текст те же, что на Главной
    for state in ("token", "cookies", "disk_full"):
        key = "full" if state == "disk_full" else state
        action = r[state]["action"]
        assert out[key] == {"key": "action", "title": action["title"], "body": action["text"], "sticky": True}, state
    assert out["token"]["title"] == "Яндекс перестал принимать ключ доступа к Диску"
    assert out["full"]["title"] == "На диске закончилось место" and "Свободно" in out["full"]["body"]
    assert out["lost_key"]["title"] == "Нужно ваше действие"
    assert out["still"] is None  # одно действие сменилось другим — человек уже у компьютера
    # «Всё доступное скачано» — один раз за запуск, хотя повторы идут каждые 30 минут
    assert out["wait"]["title"] == "Всё доступное скачано, ждём Яндекса" and not out["wait"]["sticky"]
    assert out["wait"]["body"] == r["waiting"]["subline"] and "Ждут Яндекса" in out["wait"]["body"]
    for key in ("wait_next_round", "wait_still", "crash", "outage"):
        assert out[key] is None, key
    assert out["quiet"] == [None] * 5  # готов, настройка, сбор списка, скачивание, пауза
    assert out["marks"] == {"token": "● Нужно действие", "done": "✓ Готово", "downloading": "", "waiting": "",
                            "setup": ""}
    assert out["offline"] == "● Программа не отвечает"


# Опрос статуса → уведомление и метка во вкладке: Notification, разрешение, хранилище и фокус подменены
_WATCH_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '#/settings', pathname: '/' };
const el = () => ({ innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
  addEventListener() {}, setAttribute() {}, classList: { add() {}, remove() {}, toggle() {} } });
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: el,
  querySelectorAll: () => [], querySelector: () => null, getElementById: () => el(),
  title: 'Бэкап Яндекс.Диска', visibilityState: 'hidden', hasFocus: () => false });
const store = {};
global.localStorage = { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
global.isSecureContext = true;
let focused = 0;
global.focus = () => { focused += 1; };
const shown = [];
global.Notification = class {
  constructor(title, opts) { Object.assign(this, { title, opts, closed: false }); shown.push(this); }
  close() { this.closed = true; }
};
Notification.permission = 'default';
let asked = 0;
Notification.requestPermission = () => { asked += 1; Notification.permission = 'granted'; return Promise.resolve('granted'); };
for (const f of ['core.js', 'shared.js', 'components.js']) require(path.join(process.env.JS_DIR, f));
const App = window.App;
const S = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const steps = {};
const step = (name, prev, cur, offline) => {
  const before = shown.length;
  App.watchStatus(prev && S[prev], cur && S[cur], !!offline);
  steps[name] = { notified: shown.slice(before).map((n) => n.title), title: document.title };
};
(async () => {
  step('first', null, 'token');
  const before = App.notify.enabled();
  const answer = await App.notify.enable();
  step('token_again', 'token', 'token');
  step('back', 'token', 'downloading');
  step('token', 'downloading', 'token');
  step('offline', null, null, true);
  step('waiting', 'downloading', 'waiting');
  step('waiting_next_round', 'downloading', 'waiting');
  Object.assign(document, { visibilityState: 'visible', hasFocus: () => true });
  step('done_on_screen', 'waiting', 'done');
  Object.assign(document, { visibilityState: 'hidden', hasFocus: () => false });
  step('done_again', 'waiting', 'done');
  step('done_next_poll', 'done', 'done_next_poll');
  const action = shown.find((n) => n.opts.tag === 'yadisk-action');
  action.onclick();
  App.notify.disable();
  step('disabled', 'downloading', 'cookies');
  const saved = JSON.parse(store['yadisk-notify']);
  global.localStorage = { getItem() { throw new Error('blocked'); }, setItem() { throw new Error('blocked'); } };
  App.notifyPrefs.save({ on: true, fired: [] });
  process.stdout.write(JSON.stringify({ before, answer, asked, steps, focused, hash: location.hash,
    closed: action.closed, shown: shown.map((n) => [n.title, n.opts.tag, n.opts.requireInteraction]),
    saved, blocked: App.notifyPrefs.get() }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_status_watch_notifies_once_and_marks_the_tab(monkeypatch):
    st = _demo_statuses(monkeypatch)
    st["done_next_poll"] = copy.deepcopy(st["done"])
    st["done_next_poll"]["rescue"]["started_at"] += 1.5  # демо пересчитывает время начала на каждом опросе
    res = subprocess.run(["node", "-e", _WATCH_HARNESS], input=json.dumps(st), capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    steps = out["steps"]
    base = "Бэкап Яндекс.Диска"
    # Разрешение спрашивают только по нажатию переключателя, сразу приходит пробное уведомление
    assert out["before"] is False and out["answer"] == "granted" and out["asked"] == 1
    # Первый опрос: метка во вкладке есть, уведомления нет
    assert steps["first"] == {"notified": [], "title": f"● Нужно действие — {base}"}
    assert steps["token_again"]["notified"] == [] and steps["back"] == {"notified": [], "title": base}
    assert steps["token"]["notified"] == ["Яндекс перестал принимать ключ доступа к Диску"]
    assert steps["offline"] == {"notified": [], "title": f"● Программа не отвечает — {base}"}
    assert steps["waiting"]["notified"] == ["Всё доступное скачано, ждём Яндекса"]
    assert steps["waiting_next_round"]["notified"] == []
    # Человек смотрит на вкладку — не мешаем, но «Готово» этого запуска уже не повторится
    assert steps["done_on_screen"] == {"notified": [], "title": f"✓ Готово — {base}"}
    assert steps["done_again"]["notified"] == [] and steps["done_next_poll"]["notified"] == []
    assert steps["disabled"] == {"notified": [], "title": f"● Нужно действие — {base}"}
    assert out["shown"] == [
        ["Уведомления включены", "yadisk-test", False],
        ["Яндекс перестал принимать ключ доступа к Диску", "yadisk-action", True],
        ["Всё доступное скачано, ждём Яндекса", "yadisk-wait", False],
    ]
    # Нажатие на уведомление: вкладка на виду, открыта Главная
    assert out["focused"] == 1 and out["closed"] is True and out["hash"] == "#/home"
    assert out["saved"]["on"] is False and [k.split(":")[0] for k in out["saved"]["fired"]] == ["wait", "done"]
    # Хранилище недоступно — выбор живёт до перезагрузки страницы, без ошибок
    assert out["blocked"] == {"on": True, "fired": []}


# «Папки» в «Подробнее» у Диска: список, сводка и переход внутрь папки — в node, fetch подменён
_FOLDERS_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const nodes = {};
const el = () => ({ innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
  addEventListener() {}, setAttribute() {}, classList: { add() {}, remove() {}, toggle() {} } });
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: el,
  querySelectorAll: () => [], querySelector: () => null, getElementById: (id) => (nodes[id] = nodes[id] || el()) });
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
const pages = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const asked = [];
global.fetch = async (url) => {
  const want = new URL(url, 'http://localhost').searchParams.get('path');
  if (want) asked.push(want);
  return { ok: true, status: 200, json: async () => pages[want] || { items: [], reasons: {}, total: 0 } };
};
for (const f of ['core.js', 'shared.js', 'components.js', 'screens/details.js']) require(path.join(process.env.JS_DIR, f));
const App = window.App;
const tick = () => new Promise((r) => setTimeout(r, 20));
(async () => {
  App.screens.details.mount(el());
  App.screens.details.show({ source: 'disk' });
  await tick();
  const root = nodes['det-folders'].innerHTML;
  App.actions['fp-open']({ dataset: { path: 'disk:/Фото' } });
  await tick();
  process.stdout.write(JSON.stringify({ root, inner: nodes['det-folders'].innerHTML, asked }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_details_shows_which_folders_are_complete():
    pages = {p: webapp.folders.demo_folder_progress(p) for p in ("disk:/", "disk:/Фото")}
    res = subprocess.run(["node", "-e", _FOLDERS_HARNESS], input=json.dumps(pages), capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    root, inner = out["root"], out["inner"]
    assert out["asked"] == ["disk:/", "disk:/Фото"]
    assert "<b>Весь Диск</b>" in root and "Скачаны целиком: <b>3</b> из 6 папок" in root
    assert root.count("скачана целиком") == 3 and "ждут Яндекса: 1 330" in root.replace("\xa0", " ")
    # «Работа»: 12 не скачались и 20 ждут Яндекса — видны оба числа, сумма сходится с Главной
    plain = root.replace("\xa0", " ")
    assert "не скачались: 12" in plain and "ждут Яндекса: 20" in plain
    assert 'data-action="fp-open" data-path="disk:/Фото"' in root  # в «Фото» есть подпапки
    assert root.count('data-action="open-disk-folder"') == 2  # «Музыку» уже перенесли
    assert "в папке скачивания её уже нет" in root
    assert 'data-path="disk:/">Весь Диск</button>' in inner and "<b>Фото</b>" in inner
    assert "Файлы прямо в этой папке" in inner and "2022" in inner and "не скачались" not in inner


# «Вышла версия X.Y.Z» и «Обновить программу»: плашки на Главной и в «Помощи», экран перезапуска,
# перезагрузка страницы за новой версией — в node, DOM и хранилища подменены
_UPDATE_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
let reloads = 0;
global.location = { search: '', hash: '', pathname: '/', reload: () => { reloads += 1; } };
const nodes = {};
const el = () => {
  const cls = new Set();
  return { innerHTML: '', textContent: '', className: '', dataset: {}, style: {}, addEventListener() {}, setAttribute() {},
    classList: { add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c),
      toggle: (c, on) => { if (on === undefined ? !cls.has(c) : on) cls.add(c); else cls.delete(c); } } };
};
const meta = { content: process.env.PAGE_VERSION };
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: el,
  querySelectorAll: () => [], querySelector: (q) => (q.includes('app-version') ? meta : null),
  getElementById: (id) => (nodes[id] = nodes[id] || el()) });
const store = {};
const session = {};
let broken = false;
global.localStorage = {
  getItem: (k) => { if (broken) throw new Error('нет доступа'); return k in store ? store[k] : null; },
  setItem: (k, v) => { if (broken) throw new Error('нет доступа'); store[k] = String(v); },
};
global.sessionStorage = { getItem: (k) => (k in session ? session[k] : null), setItem: (k, v) => { session[k] = String(v); } };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
for (const f of ['core.js', 'shared.js', 'components.js', 'flag.js', 'data/faq.js', 'screens/home.js', 'screens/help.js']) require(path.join(process.env.JS_DIR, f));
const App = window.App;
App.toast = () => {};
const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const home = (s) => { App.state.status = s; App.screens.home.update(s); return nodes['home-update'].innerHTML; };
const help = (s) => { App.state.status = s; App.screens.help.update(s); return nodes['help-update'].innerHTML; };
App.screens.help.mount(el());
const out = { version: App.version };
for (const [name, s] of Object.entries(cases)) out[name] = { home: home(s), help: help(s) };
const st = cases.update;
// «Скрыть до следующей версии»: эта версия больше не показывается, следующая — снова
App.actions['update-hide']({ dataset: { version: st.update.latest } });
out.stored = store['yadisk-update-hidden'];
out.hidden = home(st);
out.hidden_failed = home(cases.failed);
out.hidden_running = home(cases.running);
out.help_after_hide = help(st);
out.next = home(Object.assign({}, st, { update: Object.assign({}, st.update, { latest: '99.0.0' }) }));
// «Программа обновлена» — до «Понятно»
App.actions['updated-ok']({ dataset: { version: cases.updated.updated.to } });
out.updated_after_ok = home(cases.updated);
// Приватный режим: хранилище бросает исключения, а скрытие помнится до перезагрузки страницы
broken = true;
const v98 = Object.assign({}, st, { update: Object.assign({}, st.update, { latest: '98.0.0' }) });
out.broken = home(v98);
App.actions['update-hide']({ dataset: { version: '98.0.0' } });
out.broken_hidden = home(v98);
// Перезапуск: пока сервер не отвечает — экран «Перезапускаю программу», через 90 с — что делать
const overlay = document.getElementById('update-overlay');
const restarting = { update_job: { state: 'restarting', to: '2.7.4', launcher: 'webui.command' } };
App.watchRestart(restarting);
out.overlay_online = overlay.classList.contains('hidden');
App.watchRestart(null);
out.overlay_offline = !overlay.classList.contains('hidden');
out.overlay_title = nodes['update-overlay-title'].textContent;
out.overlay_text = nodes['update-overlay-text'].textContent;
const realNow = Date.now;
Date.now = () => realNow() + 91 * 1000;
App.watchRestart(null);
out.late_title = nodes['update-overlay-title'].textContent;
out.late_text = nodes['update-overlay-text'].textContent;
Date.now = realNow;
App.watchRestart({ update_job: null });
out.overlay_after = overlay.classList.contains('hidden');
// Сервер ответил новой версией — страница перезагружается один раз, без круга
out.same = App.reloadIfUpdated({ app_version: process.env.PAGE_VERSION });
out.newer = App.reloadIfUpdated({ app_version: '99.1.0' });
out.again = App.reloadIfUpdated({ app_version: '99.1.0' });
out.reloads = reloads;
process.stdout.write(JSON.stringify(out));
"""


def _with(st: dict, **install) -> dict:
    return {**st, "update": {**st["update"], "install": {**st["update"]["install"], **install}}}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_update_banner_button_steps_and_restart(monkeypatch):
    monkeypatch.setenv("YADISK_DEMO", "1")
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})

    def get(state: str) -> dict:
        return client.get(f"/api/status?demo={state}").json()

    st = get("update")
    latest = st["update"]["latest"]
    failed = get("update_failed")
    cases = {
        "update": st,
        "manual": _with(st, restart="manual", launcher="webui.command"),
        "busy": _with(st, busy="Сначала остановите скачивание: кнопка «Остановить» на Главной."),
        "git": _with(st, ok=False, why="Программа запущена из копии git — обновите её командой git pull."),
        "action": {**st, "rescue": {**st["rescue"], "action": {"id": "token"}}},
        "none": {**st, "update": None},
        "running": get("update_running"),
        "running_action": {**get("update_running"), "rescue": {**st["rescue"], "action": {"id": "token"}}},
        "restart_manual": get("update_manual"),
        "failed": failed,
        "failed_broken": {**failed, "update_job": {**failed["update_job"], "rolled_back": False,
                                                   "error": "Прежние файлы лежат в папке update_backup/x"}},
        "updated": get("updated"),
    }
    res = subprocess.run(["node", "-e", _UPDATE_HARNESS], input=json.dumps(cases), capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js"),
                                                "PAGE_VERSION": utils.APP_VERSION})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["version"] == utils.APP_VERSION  # из <meta name="app-version">
    shown = out["update"]["home"]
    assert f"Вышла версия {latest}" in shown and f"У вас версия {utils.APP_VERSION}" in shown
    # Кнопка ставит сама: архив вручную не нужен, человеку обещано, что данные останутся
    assert 'data-action="update-install"' in shown and "Обновить программу" in shown and "disabled" not in shown
    assert "перезапустится" in shown and "настройки останутся" in shown and "main.zip" not in shown
    assert f'href="{st["update"]["url"]}"' in shown and "Что нового" in shown
    assert f'data-action="update-hide" data-version="{latest}"' in shown
    # В «Помощи» то же, но без «Скрыть»: туда приходят с проблемой, а новая версия может её решать
    assert f"Вышла версия {latest}" in out["update"]["help"] and "update-hide" not in out["update"]["help"]
    assert "update-install" in out["update"]["help"]
    # Старый лаунчер: перезапускать придётся самому — сказано заранее и чем
    assert "перезапустить" in out["manual"]["home"] and "webui.command" in out["manual"]["home"]
    # Пока качается — кнопка неактивна, рядом сказано почему
    assert 'data-action="update-install" disabled' in out["busy"]["home"]
    assert "Сначала остановите скачивание" in out["busy"]["home"]
    # Кнопкой нельзя (копия из git) — по-старому, архив вручную и причина
    git = out["git"]["home"]
    assert "update-install" not in git and "git pull" in git
    assert 'href="https://github.com/PXSYS13/yadisk_backup/releases/latest/download/yadisk_backup-main.zip"' in git
    assert "поверх старой папки" in git and "прогресс скачивания сохранятся" in git
    # Пока нужно действие — плашки о версии нет; новой версии нет — тоже
    assert out["action"]["home"] == "" and out["none"]["home"] == "" and out["none"]["help"] == ""
    # Идущее обновление видно всегда: шаги, текущий — с подробностью, и просьба не закрывать окно
    running = out["running"]["home"]
    assert "Обновляю программу до версии" in running and "Не закрывайте чёрное окно" in running
    assert '<li class="done">' in running and '<li class="now">' in running and "18 из 42" in running
    assert "Перезапускаю программу" in running  # будущий шаг виден заранее
    assert out["running_action"]["home"] == running and out["running"]["help"] == running
    manual = out["restart_manual"]["home"]
    assert "установлена" in manual and "webui.bat" in manual and "скачивание не запустится" in manual
    bad = out["failed"]["home"]
    assert "Обновить не получилось" in bad and "Всё вернул как было" in bad
    assert 'data-action="update-install"' in bad and "Попробовать ещё раз" in bad and "main.zip" in bad
    broken = out["failed_broken"]["home"]
    assert "update_backup/x" in broken and "update-install" not in broken and "main.zip" not in broken
    assert "Написать в Telegram" in broken
    upd = out["updated"]["home"]
    assert f"Программа обновлена до версии {utils.APP_VERSION}" in upd and "update_backup/" in upd
    assert 'data-action="updated-ok"' in upd and out["updated"]["help"] == ""
    assert out["updated_after_ok"] == ""
    # «Скрыть до следующей версии»: и плашку, и ошибку обновления этой версии; идущее — нет
    assert out["stored"] == latest and out["hidden"] == "" and out["hidden_failed"] == ""
    assert out["hidden_running"] == running
    assert f"Вышла версия {latest}" in out["help_after_hide"]
    assert "Вышла версия 99.0.0" in out["next"]
    assert "Вышла версия 98.0.0" in out["broken"] and out["broken_hidden"] == ""
    # Экран перезапуска: только пока сервер молчит; через 90 с — что делать, с именем лаунчера
    assert out["overlay_online"] is True and out["overlay_offline"] is True
    assert out["overlay_title"] == "Перезапускаю программу" and "2.7.4" in out["overlay_text"]
    assert out["late_title"] == "Программа не запустилась сама" and "webui.command" in out["late_text"]
    assert out["overlay_after"] is True
    # Новая версия ответила — перезагрузка за ней, но один раз
    assert out["same"] is False and out["newer"] is True and out["again"] is False and out["reloads"] == 1


# Ядро: перерисовка без лишних записей, склонения, демо и обновление статуса — в node, fetch подменён
_CORE_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const el = () => ({ innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
  addEventListener() {}, setAttribute() {}, classList: { add() {}, remove() {}, toggle() {} } });
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: el,
  querySelectorAll: () => [], querySelector: () => null, getElementById: () => el() });
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
const fetches = [];
const answers = [];
global.fetch = (url, opts) => {
  fetches.push(`${(opts && opts.method) || 'GET'} ${url}`);
  return new Promise((resolve) => answers.push(resolve));
};
require(path.join(process.env.JS_DIR, 'core.js'));
const App = window.App;
const later = () => new Promise((r) => setTimeout(r, 0));
(async () => {
  const out = {};
  // Браузер записывает разметку по-своему (<path/> → <path></path>): та же разметка — DOM не трогаем
  let writes = 0;
  const box = { set innerHTML(v) { writes++; this.v = v; }, get innerHTML() { return String(this.v).replace('/>', '></path>'); } };
  const svg = '<svg><path d="M0 0"/></svg>';
  App.html(box, svg);
  App.html(box, svg);
  out.same = writes;
  App.forgetHtml(box);
  App.html(box, svg);
  out.forgotten = writes;
  out.filesOf = [1, 2, 5, 11, 21, 0].map(App.fmt.filesOf);
  // Демо показывает придуманные данные — кнопки не уходят в настоящую программу
  App.state.status = { demo: 'waiting' };
  const blocked = await App.api.post('/api/rescue/start');
  out.demo = { ok: blocked.ok, sent: fetches.length };
  App.state.status = null;
  // Кнопка что-то поменяла, пока запрос статуса был в пути: его ответ не рисуем, спрашиваем снова
  const shown = [];
  App.render = () => shown.push(App.state.status && App.state.status.n);
  const reply = (n) => answers.shift()({ ok: true, status: 200, json: async () => ({ n }) });
  const first = App.refresh();
  App.refresh();
  reply(1);
  await later();
  reply(2);
  await first;
  out.shown = shown;
  out.asked = fetches.length;
  process.stdout.write(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_core_repaints_only_changes_and_keeps_fresh_status():
    res = subprocess.run(["node", "-e", _CORE_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["same"] == 1 and out["forgotten"] == 2
    assert out["filesOf"] == ["1 файла", "2 файлов", "5 файлов", "11 файлов", "21 файла", "0 файлов"]
    assert out["demo"] == {"ok": False, "sent": 0}
    assert out["shown"] == [2] and out["asked"] == 2


# App.html правит блок на месте: крошечный DOM с детьми и атрибутами, <template> отдаёт готовое дерево
_MORPH_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const stub = () => ({ innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
  addEventListener() {}, setAttribute() {}, classList: { add() {}, remove() {}, toggle() {} } });
const node = (name, attrs = {}, kids = []) => ({ nodeType: 1, nodeName: name, a: { ...attrs }, childNodes: kids,
  get attributes() { return Object.entries(this.a).map(([name, value]) => ({ name, value })); },
  hasAttribute(n) { return n in this.a; }, getAttribute(n) { return n in this.a ? this.a[n] : null; },
  setAttribute(n, v) { this.a[n] = v; }, removeAttribute(n) { delete this.a[n]; },
  replaceChildren(...k) { this.childNodes = k; }, get firstChild() { return this.childNodes[0] || null; } });
const text = (v) => ({ nodeType: 3, nodeName: '#text', nodeValue: v });
const trees = {
  one: () => [node('DIV', { class: 'bar', title: 'было' }, [node('SPAN', { style: 'width:10%' })]),
    node('B', {}, [text('1')]), node('UL', {}, [node('LI')])],
  two: () => [node('DIV', { class: 'bar' }, [node('SPAN', { style: 'width:20%' })]),
    node('B', {}, [text('2')]), node('UL', {}, [node('LI'), node('LI')])],
  three: () => [node('P')],
};
let hasInput = false;
global.document = Object.assign(stub(), { documentElement: stub(), body: stub(),
  createElement: (tag) => (tag !== 'template' ? stub() : { set innerHTML(m) {
    this.content = Object.assign(node('#fragment', {}, trees[m]()), { querySelector: () => (hasInput ? {} : null) }); } }),
  querySelectorAll: () => [], querySelector: () => null, getElementById: () => stub() });
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
global.fetch = () => new Promise(() => {});
require(path.join(process.env.JS_DIR, 'core.js'));
const App = window.App;
let writes = 0;
const box = node('SECTION');
Object.defineProperty(box, 'innerHTML', { set(m) { writes++; this.childNodes = trees[m](); } });
App.html(box, 'one');
const [bar, count, list] = box.childNodes;
const [span] = bar.childNodes;
const [item] = list.childNodes;
App.html(box, 'two');
const out = {
  kept: box.childNodes[0] === bar && bar.childNodes[0] === span && box.childNodes[1] === count && box.childNodes[2] === list,
  width: span.a.style, text: count.childNodes[0].nodeValue, title: 'title' in bar.a,
  list: list.childNodes.length, listNew: list.childNodes[0] !== item, writes,
};
App.html(box, 'three');
out.other = writes;
App.html(box, 'one');
hasInput = true;
App.html(box, 'two');
out.input = writes;
process.stdout.write(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_core_html_updates_nodes_in_place():
    """Цифра сменилась на опросе — узлы те же: фокус, наведение и анимация полос не слетают."""
    res = subprocess.run(["node", "-e", _MORPH_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    # Те же узлы, новые ширина и текст, лишний атрибут снят; целиком блок записан один раз
    assert out["kept"] is True and out["width"] == "width:20%" and out["text"] == "2" and out["title"] is False
    assert out["writes"] == 1
    # У списка другое строение — заменён только он
    assert out["list"] == 2 and out["listNew"] is True
    # Другое строение всего блока и блок с полями ввода записываются целиком
    assert out["other"] == 2 and out["input"] == 4


# «Проверка скачанных файлов» в «Подробнее»: карточка читает строки verify_* из журнала задачи
_VERIFY_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const nodes = {};
const el = () => ({ innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
  addEventListener() {}, setAttribute() {}, classList: { add() {}, remove() {}, toggle() {} } });
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: el,
  querySelectorAll: () => [], querySelector: () => null, getElementById: (id) => (nodes[id] = nodes[id] || el()) });
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
const inp = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const posted = [];
const confirms = [];
global.fetch = async (url, opts) => {
  const body = opts && opts.method === 'POST' ? JSON.parse(opts.body) : null;
  if (body) posted.push([url, body]);
  const data = !url.startsWith('/api/verify/requeue') ? (url.startsWith('/api/status') ? null : { items: [], reasons: {}, total: 0 })
    : body.what === 'damaged' ? { ok: true, count: 2, moved: 2, kept: 0, msg: 'ok' } : { ok: true, count: 3, moved: 0, kept: 0, msg: 'ok' };
  return { ok: true, status: 200, json: async () => data };
};
for (const f of ['core.js', 'shared.js', 'components.js', 'screens/details.js']) require(path.join(process.env.JS_DIR, f));
const App = window.App;
App.toast = () => {};
const d = App.screens.details;
const S = (tasks, running = false) => Object.assign({}, inp.base, { tasks, pipeline: { running } });
const verifyTask = (lines, running, extra = {}) => ({ disk: Object.assign({ kind: 'disk_verify', running,
  finished_at: running ? null : inp.at, exit_code: running ? null : 1, was_stopped: false, log_tail: lines }, extra) });
const snap = () => ({ main: nodes['det-verify'].innerHTML, actions: nodes['det-verify-actions'].innerHTML,
  list: nodes['det-verify-list'].innerHTML });
(async () => {
  d.mount(el());
  d.show({ source: 'disk' });
  const out = {};
  d.update(S({})); out.idle = snap();
  d.update(S({}, true)); out.idle_busy = snap();
  d.update(S(verifyTask(['21:23:03  ' + inp.progress], true))); out.running = snap();
  d.update(S(verifyTask(['21:23:03  ' + inp.progress, '21:23:09  ' + inp.summary], false))); out.result = snap();
  d.update(S(verifyTask([inp.summary], false), true)); out.result_busy = snap();
  d.update(S(verifyTask([inp.ok], false))); out.ok = snap();
  d.update(S(verifyTask([], false, { was_stopped: true, exit_code: null }))); out.stopped = snap();
  d.update(S({ disk: { kind: 'disk_scan', running: true, log_tail: [] } })); out.listing = snap();
  d.update(S(verifyTask([inp.unchecked], false))); out.unchecked = snap();
  d.update(S(verifyTask([inp.allgone], false))); out.allgone = snap();
  App.confirm = async (o) => { confirms.push(`${o.title} ${o.text}`); return true; };
  d.update(S(verifyTask([inp.summary], false)));
  await App.actions['verify-requeue']({ dataset: { source: 'disk', what: 'damaged', count: '2', bytes: '8640000', at: String(inp.at) } });
  d.update(S(verifyTask([inp.summary], false))); out.replaced = snap();
  await App.actions['verify-requeue']({ dataset: { source: 'disk', what: 'missing', count: '3', bytes: '1560327', at: String(inp.at) } });
  d.update(S(verifyTask([inp.summary], false))); out.requeued = snap();
  d.update(S(verifyTask([inp.summary], false), true)); out.requeued_busy = snap();
  out.posted = posted.filter(([url]) => url.startsWith('/api/verify'));
  out.confirms = confirms;
  process.stdout.write(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_details_verify_card_states():
    import verify

    summary = {"checked": 32, "ok": 27, "missing": 3, "size": 1, "md5": 1, "unreadable": 0, "no_md5": 1,
               "unchecked": 0, "bytes": 32_101_855, "bad_bytes": 10_200_327, "missing_bytes": 1_560_327,
               "damaged_bytes": 8_640_000, "all_missing": False, "seconds": 3,
               "examples": {"missing": [{"path": "disk:/Фото/нет.jpg", "size": 700},
                                        {"path": "disk:/Фото/IMG_0001.JPG", "size": 21_000, "taken": True}],
                            "size": [{"path": "disk:/Видео/Свадьба.mp4", "size": 8_000_000, "local_size": 3_100_000}],
                            "md5": [{"path": "disk:/Фото/IMG_1102.JPG", "size": 640_000}]}}
    ok = dict(summary, checked=28, ok=28, missing=0, size=0, md5=0, bad_bytes=0, examples={})
    progress = {"stage": "md5", "done": 3, "total": 27, "bytes_done": 1_610_612_736,
                "bytes_total": 4_316_856_824, "eta_sec": 125, "found": 0}
    inp = {"base": {"rescue": {"sources": {"disk": {"files": {"done": 32, "selected": 37}}}},
                    "disk": {"db": {"recent": []}}},
           "at": 1760891234.5, "summary": verify.summary_line(summary), "ok": verify.summary_line(ok),
           "progress": verify.progress_line(progress),
           "unchecked": verify.summary_line(dict(ok, checked=0, ok=0, unchecked=1200)),
           "allgone": verify.summary_line(dict(summary, ok=0, missing=32, size=0, md5=0, all_missing=True))}
    res = subprocess.run(["node", "-e", _VERIFY_HARNESS], input=json.dumps(inp), capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.replace("\xa0", " "))

    idle = out["idle"]
    assert "читает каждый файл целиком" in idle["main"]
    assert 'data-action="verify-start"' in idle["actions"] and "disabled" not in idle["actions"]
    # Пока качается — кнопка неактивна и сказано почему
    assert " disabled>" in out["idle_busy"]["actions"]
    assert "Можно, когда скачивание остановлено или закончено" in out["idle_busy"]["actions"]

    running = out["running"]
    assert "Сверяю содержимое с Яндексом (MD5): 1,5 ГБ из 4,0 ГБ" in running["main"]
    assert "37% · осталось ≈ 2 мин · пока всё в порядке" in running["main"]
    assert 'data-action="verify-stop"' in running["actions"]

    result = out["result"]
    assert "Проверено 32 файла. Не хватает 3 файлов, повреждено 2" in result["main"]
    assert "У 1 файла Яндекс не сообщил контрольную сумму" in result["main"]
    # Повреждённые и недостающие — разные кнопки: недостающие человек мог убрать сам
    assert 'data-what="damaged" data-count="2" data-bytes="8640000"' in result["actions"]
    assert 'data-what="missing" data-count="3" data-bytes="1560327"' in result["actions"]
    assert "Заменить повреждённые (2)" in result["actions"] and "Скачать недостающие (3)" in result["actions"]
    primary = result["actions"].split('class="primary"', 1)[1].split("</button>", 1)[0]
    assert result["actions"].count('class="primary"') == 1 and 'data-what="damaged"' in primary
    assert "Проверить ещё раз" in result["actions"]
    assert "«_заменённые»" in result["main"] and "«Сортировкой»" in result["main"]
    assert "/Фото/нет.jpg" in result["list"] and "disk:/" not in result["list"]
    assert "на диске 3,0 МБ, у Яндекса 7,6 МБ" in result["list"]
    assert result["list"].count("на его месте другой файл с тем же именем") == 1
    assert result["actions"].count(" disabled>") == 0 and out["result_busy"]["actions"].count(" disabled>") == 3

    assert "Проверено 28 файлов — всё в порядке" in out["ok"]["main"] and out["ok"]["list"] == ""
    assert "verify-requeue" not in out["ok"]["actions"]
    assert "Проверка остановлена" in out["stopped"]["main"]
    assert "Сейчас собирается список файлов" in out["listing"]["actions"]
    # Безлимит старых версий: файлы скачаны, но где лежат — не записано
    assert "У 1 200 файлов программа старой версии не записала" in out["unchecked"]["main"]
    assert "verify-start" not in out["unchecked"]["actions"]
    # Ни одного файла на месте — диск отключён или файлы разложены: качать всё заново не предлагаем
    assert "диск с папкой отключён" in out["allgone"]["main"]
    assert 'data-what="missing"' not in out["allgone"]["actions"] and "Проверить ещё раз" in out["allgone"]["actions"]

    # «Заменить повреждённые» → в очереди, старые копии в «_заменённые», недостающие — своей кнопкой
    assert out["posted"] == [["/api/verify/requeue", {"source": "disk", "what": "damaged"}],
                             ["/api/verify/requeue", {"source": "disk", "what": "missing"}]]
    damaged, missing = out["confirms"]
    assert damaged.startswith("Заменить повреждённые: 2 файла?") and "«_заменённые»" in damaged and "8,2 МБ" in damaged
    assert missing.startswith("Скачать недостающие: 3 файла?") and "«Сортировкой»" in missing
    replaced = out["replaced"]
    assert "2 файла снова в очереди" in replaced["main"] and "в папке «_заменённые»" in replaced["main"]
    assert 'data-what="missing"' in replaced["actions"] and 'data-what="damaged"' not in replaced["actions"]
    assert 'data-action="rescue-start"' in replaced["actions"]
    # «Скачать сейчас» — здесь же: после «Готово» на Главной нет «Продолжить»
    assert "5 файлов снова в очереди. Нажмите «Скачать сейчас»" in out["requeued"]["main"]
    assert 'data-action="rescue-start"' in out["requeued"]["actions"] and 'href="#/home"' in out["requeued"]["actions"]
    assert "verify-requeue" not in out["requeued"]["actions"] and "verify-start" not in out["requeued"]["actions"]
    assert "Скачивание уже идёт" in out["requeued_busy"]["main"] and "rescue-start" not in out["requeued_busy"]["actions"]


def test_help_answers_deleted_files_with_real_buttons():
    """«Случайно удалил файлы…»: «Помощь» и README называют кнопки так, как они подписаны в программе."""
    ui = "\n".join(p.read_text(encoding="utf-8") for p in JS_FILES if p.name not in ("help.js", "faq.js"))
    reasons = (Path(webapp.paths.PROJECT) / "webapp" / "queue_db.py").read_text(encoding="utf-8")
    help_js = (
        (ASSETS / "static" / "js" / "data" / "faq.js").read_text(encoding="utf-8")
        + "\n"
        + (ASSETS / "static" / "js" / "screens" / "help.js").read_text(encoding="utf-8")
    )
    readme = (Path(webapp.paths.PROJECT) / "README.md").read_text(encoding="utf-8")
    for text in (help_js, readme):
        assert "Случайно удалил файлы, пока шло скачивание" in text
        assert "30 дней" in text and "Корзин" in text and "«Восстановить»" in text
        for label in ("Подробнее", "Проверить скачанные файлы", "Скачать недостающие", "Скачать сейчас",
                      "Повторить не скачавшиеся", "Заменить повреждённые"):
            assert f"«{label}»" in text and label in ui, label
        assert "_заменённые" in text
        assert "«Файла больше нет на Диске»" in text and "Файла больше нет на Диске" in reasons


_FILES_HARNESS = r"""
const path = require('path');
const inp = JSON.parse(require('fs').readFileSync(0, 'utf8'));
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '#/details/disk', pathname: '/' };
const nodes = {};
const el = () => ({ innerHTML: '', textContent: '', className: '', value: '', href: '', dataset: {}, style: {},
  addEventListener() {}, setAttribute() {}, scrollIntoView() {},
  classList: { add() {}, remove() {}, toggle() {} } });
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: el,
  querySelectorAll: () => [], querySelector: () => null, getElementById: (id) => (nodes[id] = nodes[id] || el()) });
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
for (const f of ['core.js', 'shared.js', 'components.js', 'screens/details.js']) require(path.join(process.env.JS_DIR, f));
const App = window.App;
const asked = [];
App.api.get = async (url) => {
  asked.push(url);
  if (url.includes('/files?')) {
    const status = new URL('http://x' + url).searchParams.get('status') || 'not_downloaded';
    return { ok: true, data: inp[status] || inp.not_downloaded };
  }
  return { ok: true, data: { ok: true, items: [], total: 0, failed: 0, reasons: {}, folders: [], empty: true } };
};
const tick = () => new Promise((r) => setTimeout(r, 20));
(async () => {
  App.screens.details.mount(el());
  App.screens.details.show({ source: 'disk' });
  await tick();
  const notDone = { tabs: nodes['det-files-tabs'].innerHTML, body: nodes['det-files-body'].innerHTML,
    csv: nodes['det-export-csv'].href, txt: nodes['det-export-txt'].href };
  App.actions['files-filter']({ dataset: { status: 'downloaded' } });
  await tick();
  const done = { tabs: nodes['det-files-tabs'].innerHTML, body: nodes['det-files-body'].innerHTML,
    csv: nodes['det-export-csv'].href };
  App.actions['fp-files']({ dataset: { path: 'disk:/Фото' } });
  await tick();
  const filtered = { folder: nodes['det-files-folder'].innerHTML, csv: nodes['det-export-csv'].href };
  App.screens.details.show({ source: 'unlim' });
  await tick();
  const afterSwitch = { csv: nodes['det-export-csv'].href };
  process.stdout.write(JSON.stringify({ notDone, done, filtered, afterSwitch, asked }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_details_file_list_tabs_folder_filter_and_export_links():
    import webapp.file_list

    payload = {
        "not_downloaded": webapp.file_list.demo_file_list("disk", status="not_downloaded"),
        "downloaded": webapp.file_list.demo_file_list("disk", status="downloaded"),
    }
    res = subprocess.run(["node", "-e", _FILES_HARNESS], input=json.dumps(payload), capture_output=True,
                         text=True, encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert "Не скачанные" in out["notDone"]["tabs"] and "Скачанные" in out["notDone"]["tabs"]
    assert "IMG_2042.JPG" in out["notDone"]["body"]
    assert "format=csv" in out["notDone"]["csv"] and "status=not_downloaded" in out["notDone"]["csv"]
    assert "format=txt" in out["notDone"]["txt"]
    assert "Договор аренды.pdf" in out["done"]["body"]
    assert "status=downloaded" in out["done"]["csv"]
    assert "/Фото" in out["filtered"]["folder"] and "folder=disk%3A%2F" in out["filtered"]["csv"]
    assert "status=not_downloaded" in out["afterSwitch"]["csv"] and "/api/unlim/files/export" in out["afterSwitch"]["csv"]


# Новогоднее оформление: сезон с 1 декабря по 14 января, отсчёт до праздника, ключ сезона и пасхалка
_FESTIVE_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const nodes = {};
const el = () => {
  const cls = new Set();
  return { innerHTML: '', textContent: '', className: '', title: '', dataset: {}, style: {},
    addEventListener() {}, setAttribute() {}, removeAttribute() {},
    classList: { add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c),
      toggle: (c, on) => { if (on === undefined ? !cls.has(c) : on) cls.add(c); else cls.delete(c); } } };
};
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: el,
  querySelectorAll: () => [], querySelector: () => null, getElementById: (id) => (nodes[id] = nodes[id] || el()) });
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
require(path.join(process.env.JS_DIR, 'core.js'));
const App = window.App;
const F = App.festive;
const days = [[2026, 10, 30], [2026, 11, 1], [2026, 11, 3], [2026, 11, 29], [2026, 11, 31], [2027, 0, 1], [2027, 0, 14], [2027, 0, 15]];
const dec = new Date(2026, 11, 3, 12);
const nov = new Date(2026, 10, 30, 12);
const toasts = [];
App.toast = (msg, kind, ms) => toasts.push({ msg, kind, ms });
let pulseTimer = null;
const realSetTimeout = global.setTimeout;
global.setTimeout = (fn, ms) => { pulseTimer = { fn, ms }; return 42; };
global.clearTimeout = () => { pulseTimer = null; };
const RealDate = Date;
function withDate(y, m, d, fn) {
  global.Date = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : [y, m, d, 12])); }
  };
  try { return fn(); } finally { global.Date = RealDate; }
}
withDate(2026, 11, 3, () => F.paint());
const paintedIn = {
  side: nodes['side-festive'].innerHTML,
  sideTitle: nodes['side-festive'].title,
  bar: nodes['home-festive-bar'].innerHTML,
};
App.actions['festive-wish']();
const pulseOn = ['side-festive', 'home-festive-bar', 'garland'].map((id) => nodes[id].classList.contains('festive-pulse'));
const pulseMs = pulseTimer && pulseTimer.ms;
if (pulseTimer) pulseTimer.fn();
const pulseOff = ['side-festive', 'home-festive-bar', 'garland'].map((id) => nodes[id].classList.contains('festive-pulse'));
App.actions['festive-wish']();
withDate(2026, 10, 30, () => F.paint());
const barOut = nodes['home-festive-bar'].innerHTML;
global.setTimeout = realSetTimeout;
process.stdout.write(JSON.stringify({
  days: days.map(([y, m, d]) => {
    const t = new Date(y, m, d, 12);
    return [F.season(t), F.greeting(t).title, F.greeting(t).sub, F.seasonKey(t)];
  }),
  isSeasonDate: {
    dec1: F.isSeasonDate('2026-12-01', dec),
    jan14: F.isSeasonDate('2027-01-14', dec),
    nov30: F.isSeasonDate('2026-11-30', dec),
    jan15: F.isSeasonDate('2027-01-15', dec),
    nullVal: F.isSeasonDate(null, dec),
    outside: F.isSeasonDate('2026-12-01', nov),
  },
  icons: { gift: App.icon('gift'), star: App.icon('star'), info: App.icon('info') },
  wishesCount: Array.isArray(F.WISHES) ? F.WISHES.length : 0,
  toasts,
  pulseOn,
  pulseMs,
  pulseOff,
  paintedIn,
  barOut,
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_festive_season_and_countdown():
    res = subprocess.run(["node", "-e", _FESTIVE_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    days = out["days"]
    assert [s for s, _, _, _ in days] == [False, True, True, True, True, True, True, False]
    assert [k for _, _, _, k in days] == [None, "ny-2026", "ny-2026", "ny-2026", "ny-2026", "ny-2026", "ny-2026", None]
    assert days[1][1:3] == ["С наступающим 2027!", "До Нового года 31 день"]
    assert days[2][2] == "До Нового года 29 дней"
    assert days[3][2] == "До Нового года 3 дня"
    assert days[4][2] == "Новый год — уже этой ночью"
    assert days[5][1] == "С Новым 2027 годом!"
    assert out["isSeasonDate"] == {
        "dec1": True,
        "jan14": True,
        "nov30": False,
        "jan15": False,
        "nullVal": False,
        "outside": False,
    }
    icons = out["icons"]
    for name in ("gift", "star"):
        assert "<svg" in icons[name] and icons[name] != icons["info"], name
    assert "<rect" in icons["gift"] and "<polygon" in icons["star"]
    assert out["wishesCount"] >= 6
    assert len(out["toasts"]) == 2 and out["toasts"][0]["msg"] != out["toasts"][1]["msg"]
    assert out["toasts"][0]["kind"] == "ok" and out["toasts"][0]["ms"] == 4200
    assert out["pulseOn"] == [True, True, True] and out["pulseMs"] == 1500
    assert out["pulseOff"] == [False, False, False]
    assert out["paintedIn"]["sideTitle"] == "Нажмите для новогоднего пожелания"
    assert "С наступающим 2027!" in out["paintedIn"]["side"]
    bar = out["paintedIn"]["bar"]
    assert 'class="festive-wish-btn" data-action="festive-wish"' in bar
    assert 'class="festive-support-link" href="#/support"' in bar and "Поддержать" in bar
    assert out["barOut"] == ""


_SEASONAL_DONATE_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const nodes = {};
const mkEl = () => {
  const cls = new Set();
  let childIco = null;
  return {
    innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
    addEventListener() {}, setAttribute() {}, removeAttribute() {},
    querySelector: (q) => (q === '.ico' ? (childIco = childIco || mkEl()) : null),
    _ico: () => childIco,
    classList: {
      add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c),
      toggle: (c, on) => { if (on === undefined ? !cls.has(c) : on) cls.add(c); else cls.delete(c); },
    },
  };
};
global.document = Object.assign(mkEl(), {
  documentElement: mkEl(), body: mkEl(), createElement: mkEl,
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl()),
});
const store = {};
global.localStorage = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
};
global.matchMedia = () => ({ matches: false, addEventListener() {} });
for (const f of ['core.js', 'shared.js', 'components.js']) require(path.join(process.env.JS_DIR, f));
const App = window.App;
const RealDate = Date;
function withDate(y, m, d, fn) {
  global.Date = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : [y, m, d, 12])); }
  };
  try { return fn(); } finally { global.Date = RealDate; }
}
const r = (state, files, extra) => Object.assign({ state, summary: { downloaded_files: files, downloaded_bytes: files * 1e6 } }, extra || {});
const keyOf = (m) => (m ? `${m.kind}:${m.key}` : null);

store['yadisk-donate'] = JSON.stringify({ donated: true, closed: ['m-0'] });
const normalized = App.donateSeen.get();
const doneReengage = App.donateMoment(r('done', 12), { donated: true, closed: ['m-0'] }, 'ny-2026');
const runReengage = App.donateMoment(r('running', 1500), { donated: true, closed: ['m-1000'], season: [] }, 'ny-2026');
const runSmall = App.donateMoment(r('running', 999), { donated: true, closed: [], season: [] }, 'ny-2026');
const alreadySeason = App.donateMoment(r('done', 12), { donated: true, closed: [], season: ['ny-2026'] }, 'ny-2026');
const cardDec = withDate(2026, 11, 10, () => App.donateCard(doneReengage, 'https://dalink.to/x', 'ny-2026'));
const cardJan = withDate(2027, 0, 5, () => App.donateCard(doneReengage, 'https://dalink.to/x', 'ny-2026'));

const sideInEmpty = withDate(2026, 11, 10, () => {
  App.supporters = { people: 0, supporters: [] };
  App.renderHeader({}, false);
  return {
    hidden: nodes['side-thanks'].classList.contains('hidden'),
    festive: nodes['side-thanks'].classList.contains('festive'),
    text: nodes['side-thanks-text'].textContent,
    ico: nodes['side-thanks']._ico() ? nodes['side-thanks']._ico().innerHTML : '',
  };
});
const sideInFive = withDate(2026, 11, 10, () => {
  App.supporters = { people: 5, supporters: [{ name: 'Анна', amount: 500, currency: 'RUB' }] };
  App.renderHeader({}, false);
  return {
    hidden: nodes['side-thanks'].classList.contains('hidden'),
    festive: nodes['side-thanks'].classList.contains('festive'),
    text: nodes['side-thanks-text'].textContent,
    strip: App.thanksStrip(),
  };
});
const sideOutFive = withDate(2026, 9, 10, () => {
  App.supporters = { people: 5, supporters: [{ name: 'Анна', amount: 500, currency: 'RUB' }] };
  App.renderHeader({}, false);
  return {
    hidden: nodes['side-thanks'].classList.contains('hidden'),
    festive: nodes['side-thanks'].classList.contains('festive'),
    text: nodes['side-thanks-text'].textContent,
    ico: nodes['side-thanks']._ico() ? nodes['side-thanks']._ico().innerHTML : '',
    strip: App.thanksStrip(),
  };
});
process.stdout.write(JSON.stringify({
  normalized,
  doneReengage: keyOf(doneReengage),
  runReengage: keyOf(runReengage),
  runSmall: keyOf(runSmall),
  alreadySeason: keyOf(alreadySeason),
  cardDec, cardJan, sideInEmpty, sideInFive, sideOutFive,
  giftIcon: App.icon('gift'), heartIcon: App.icon('heart'), treeIcon: App.icon('tree'),
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_seasonal_donate_reengages_previous_donors():
    res = subprocess.run(["node", "-e", _SEASONAL_DONATE_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["normalized"] == {"donated": True, "closed": ["m-0"], "season": []}
    assert out["doneReengage"] == "season:ny-2026"
    assert out["runReengage"] == "season:ny-2026"
    assert out["runSmall"] is None
    assert out["alreadySeason"] is None
    dec = out["cardDec"]
    assert "banner donate festive" in dec
    assert 'data-kind="season"' in dec and 'data-key="ny-2026"' in dec
    assert "С наступающим! Поддержите проект к Новому году" in dec
    assert "Больше всех помогли" in dec and "доске поздравлений" in dec
    assert "Уже поддержал в этом сезоне" in dec
    assert "С Новым годом! Поддержите проект" in out["cardJan"]
    assert out["sideInEmpty"]["hidden"] is False and out["sideInEmpty"]["festive"] is True
    assert out["sideInEmpty"]["text"] == "Новогодний сбор"
    assert out["sideInEmpty"]["ico"] == out["giftIcon"]
    assert out["sideInFive"]["text"] == "Новогодний сбор · 5 помощников"
    assert 'class="thanks-strip festive"' in out["sideInFive"]["strip"]
    assert out["treeIcon"] in out["sideInFive"]["strip"]
    assert out["sideOutFive"]["festive"] is False
    assert out["sideOutFive"]["text"] == "Спасибо 5 помощникам"
    assert out["sideOutFive"]["ico"] == out["heartIcon"]
    assert 'class="thanks-strip"' in out["sideOutFive"]["strip"]
    assert out["heartIcon"] in out["sideOutFive"]["strip"]


_SEASONAL_HOME_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const nodes = {};
const mkEl = () => {
  const cls = new Set();
  return {
    innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
    addEventListener() {}, setAttribute() {}, removeAttribute() {},
    querySelector: () => null,
    classList: {
      add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c),
      toggle: (c, on) => { if (on === undefined ? !cls.has(c) : on) cls.add(c); else cls.delete(c); },
    },
  };
};
global.document = Object.assign(mkEl(), {
  documentElement: mkEl(), body: mkEl(), createElement: mkEl,
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl()),
});
const store = {};
global.localStorage = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
};
global.matchMedia = () => ({ matches: false, addEventListener() {} });
const RealDate = Date;
let fixedNow = new RealDate(2026, 11, 5, 12).getTime();
global.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : [fixedNow])); }
  static now() { return fixedNow; }
};
for (const f of ['core.js', 'shared.js', 'components.js', 'flag.js', 'screens/home.js']) require(path.join(process.env.JS_DIR, f));
const App = window.App;
App.toast = () => {};
const stDone = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const DAY = 86400;
const octId = Math.floor(new RealDate(2026, 9, 15, 12).getTime() / 1000);
const decId = Math.floor(new RealDate(2026, 11, 5, 12).getTime() / 1000);
const withFin = (fin) => Object.assign({}, stDone, { rescue: Object.assign({}, stDone.rescue, { finished_at: fin }) });

// 1. Осенний бэкап: карточка автора свёрнута, пользователь уже донатил → сезонный #home-donate появляется
store['ydb.flag'] = JSON.stringify({ lastFullAt: octId * 1000, lastBackupId: octId, visits: 3, expanded: null, dismissed: octId, clickedAt: null });
store['yadisk-donate'] = JSON.stringify({ donated: true, closed: ['m-0'] });
App.state.status = withFin(octId);
App.screens.home.update(App.state.status);
const autumnCollapsed = {
  flagCard: nodes['home-flag-card'].innerHTML,
  donate: nodes['home-donate'].innerHTML,
  visual: nodes['home-visual'].innerHTML,
  heroCls: nodes['home-hero'].className,
};

// Закрываем сезонный баннер кнопкой «Уже поддержал в этом сезоне» → donated сохраняется, season содержит ny-2026
App.actions['donate-done']({ dataset: { key: 'ny-2026', kind: 'season' } });
const afterCloseStore = JSON.parse(store['yadisk-donate']);
App.screens.home.update(App.state.status);
const afterCloseDonate = nodes['home-donate'].innerHTML;

// 2. Осенний бэкап + скрытый флажок (hidden: true), новый сезон не закрыт → сезонный #home-donate появляется
store['ydb.flag'] = JSON.stringify({ hidden: true, lastFullAt: octId * 1000, lastBackupId: octId });
store['yadisk-donate'] = JSON.stringify({ donated: true, closed: ['m-0'], season: [] });
App.screens.home.update(withFin(octId));
const autumnHiddenDonate = nodes['home-donate'].innerHTML;

// 3. Новый декабрьский бэкап при недавнем осеннем клике (10 дней назад, кулдаун 90 дней) → разовый сезонный сброс
const novClick = Math.floor(new RealDate(2026, 10, 25, 12).getTime() / 1000);
store['ydb.flag'] = JSON.stringify({ lastFullAt: novClick * 1000, lastBackupId: novClick, visits: 3, dismissed: novClick, clickedAt: novClick * 1000 });
store['yadisk-donate'] = JSON.stringify({ donated: true, closed: ['m-0'], season: [] });
App.screens.home.update(withFin(decId));
const decReset = {
  flagCard: nodes['home-flag-card'].innerHTML,
  donate: nodes['home-donate'].innerHTML,
  flagStore: JSON.parse(store['ydb.flag']),
};

// Ещё один декабрьский бэкап через 5 дней в том же сезоне → кулдаун снова действует
fixedNow = new RealDate(2026, 11, 10, 12).getTime();
App.actions['flag-later']();
App.screens.home.update(withFin(decId + 5 * DAY));
const decSecond = {
  flagCard: nodes['home-flag-card'].innerHTML,
  donate: nodes['home-donate'].innerHTML,
};

// Calm-режим отключает festive-burst на #home-hero
store['yadisk-festive'] = 'off';
App.screens.home.update(withFin(decId + 5 * DAY));
const calmHeroCls = nodes['home-hero'].className;

process.stdout.write(JSON.stringify({
  autumnCollapsed, afterCloseStore, afterCloseDonate, autumnHiddenDonate, decReset, decSecond, calmHeroCls,
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_seasonal_home_donate_and_flag_cooldown_reset(monkeypatch):
    done_status = _demo_statuses(monkeypatch)["done"]
    res = subprocess.run(["node", "-e", _SEASONAL_HOME_HARNESS], input=json.dumps(done_status), capture_output=True,
                         text=True, encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    ac = out["autumnCollapsed"]
    assert ac["flagCard"] == ""
    assert 'data-kind="season"' in ac["donate"] and 'data-key="ny-2026"' in ac["donate"]
    assert "hero-art ok festive" in ac["visual"] and "festive-star" in ac["visual"]
    assert "festive-burst" in ac["heroCls"]
    assert out["afterCloseStore"] == {"donated": True, "closed": ["m-0"], "season": ["ny-2026"]}
    assert out["afterCloseDonate"] == ""
    assert 'data-kind="season"' in out["autumnHiddenDonate"]
    # Разовый сброс 90-дневного кулдауна флажка в декабре; пока #flag-card открыт, #home-donate молчит
    assert "Будем на связи" in out["decReset"]["flagCard"]
    assert "праздничную доску в разделе «Поддержать»" in out["decReset"]["flagCard"]
    assert out["decReset"]["donate"] == ""
    assert out["decReset"]["flagStore"]["seasonShown"] == "ny-2026"
    # Второй бэкап в том же сезоне уважает обычный кулдаун
    assert out["decSecond"]["flagCard"] == ""
    assert out["decSecond"]["donate"] == ""
    assert "festive-burst" not in out["calmHeroCls"]


_SUPPORT_SCREEN_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '#/support', pathname: '/' };
const nodes = {};
const makeEl = (id) => {
  const classes = new Set();
  return {
    id: id || '',
    innerHTML: '',
    textContent: '',
    href: '',
    src: '',
    className: '',
    dataset: {},
    style: {},
    addEventListener() {},
    setAttribute() {},
    removeAttribute() {},
    classList: {
      add(...xs) { xs.forEach((c) => classes.add(c)); },
      remove(...xs) { xs.forEach((c) => classes.delete(c)); },
      toggle(c, force) {
        if (force === undefined) { if (classes.has(c)) classes.delete(c); else classes.add(c); }
        else if (force) classes.add(c); else classes.delete(c);
      },
      contains(c) { return classes.has(c); },
    },
  };
};
global.document = Object.assign(makeEl('doc'), {
  documentElement: makeEl('html'),
  body: makeEl('body'),
  createElement: makeEl,
  querySelectorAll: () => [],
  querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || makeEl(id)),
});
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
for (const f of ['core.js', 'shared.js', 'components.js', 'flag.js', 'screens/support.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
const RealDate = Date;
function withDate(y, m, d, fn) {
  global.Date = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : [y, m, d, 12])); }
  };
  try { return fn(); } finally { global.Date = RealDate; }
}
const root = makeEl('screen-support');
App.screens.support.mount(root);
const mountedHtml = root.innerHTML;
const status = { app_version: '3.4.0', donation_url: 'https://dalink.to/davronsvv', telegram_url: 'https://t.me/davronsv' };
const supportersWithGoal = {
  updated: '2026-12-03',
  people: 4,
  top_min_rub: 500,
  season: { key: 'ny-2026', year: 2026, donations: 3, people: 2, wishes: 2, rub: 2400, goal_rub: 20000 },
  top: [
    { name: 'Анна', donations: 2, since: '2026-10-10', sums: [{ amount: 1500, currency: 'RUB' }] },
    { name: 'Олег', donations: 1, since: '2026-10-15', sums: [{ amount: 1000, currency: 'RUB' }] },
  ],
  supporters: [
    { name: 'Сергей', amount: 400, currency: 'RUB', date: '2026-12-03', message: null },
    { name: 'Анна', amount: 1000, currency: 'RUB', date: '2026-12-02', message: 'С наступающим!' },
    { name: 'Аноним', amount: 1000, currency: 'RUB', date: '2026-12-01', message: 'Удачи в 2027!' },
    { name: 'Олег', amount: 1000, currency: 'RUB', date: '2026-10-15', message: 'Осенний донат' },
  ],
};

const inSeasonGoal = withDate(2026, 11, 3, () => {
  App.supporters = supportersWithGoal;
  App.screens.support.update(status);
  return {
    heroFestive: nodes['support-hero'].classList.contains('festive'),
    heroTitle: nodes['support-hero-title'].textContent,
    goalHtml: nodes['support-season-goal'].innerHTML,
    goalHidden: nodes['support-season-goal'].classList.contains('hidden'),
    previewHidden: nodes['support-wish-preview'].classList.contains('hidden'),
    seasonWrapHidden: nodes['support-season-wrap'].classList.contains('hidden'),
    seasonList: nodes['support-season-list'].innerHTML,
    topHtml: nodes['support-top'].innerHTML,
    listHtml: nodes['support-list'].innerHTML,
  };
});

const inSeasonNoGoal = withDate(2026, 11, 3, () => {
  App.supporters = Object.assign({}, supportersWithGoal, {
    season: { key: 'ny-2026', year: 2026, donations: 3, people: 2, wishes: 2, rub: 2400, goal_rub: null },
  });
  App.screens.support.update(status);
  return {
    goalHtml: nodes['support-season-goal'].innerHTML,
    goalHidden: nodes['support-season-goal'].classList.contains('hidden'),
  };
});

const outOfSeason = withDate(2026, 9, 15, () => {
  App.supporters = Object.assign({}, supportersWithGoal, { season: null });
  App.screens.support.update(status);
  return {
    heroFestive: nodes['support-hero'].classList.contains('festive'),
    heroTitle: nodes['support-hero-title'].textContent,
    goalHidden: nodes['support-season-goal'].classList.contains('hidden'),
    previewHidden: nodes['support-wish-preview'].classList.contains('hidden'),
    seasonWrapHidden: nodes['support-season-wrap'].classList.contains('hidden'),
  };
});

process.stdout.write(JSON.stringify({ mountedHtml, inSeasonGoal, inSeasonNoGoal, outOfSeason }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_support_screen_renders_season_goal_and_wishes():
    res = subprocess.run(["node", "-e", _SUPPORT_SCREEN_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.replace("\u00a0", " ").replace(" ", " "))
    # QR alt больше не привязан жёстко к dalink.to/davronsvv
    assert 'alt="QR-код: поддержать проект через DonationAlerts"' in out["mountedHtml"]
    g = out["inSeasonGoal"]
    assert g["heroFestive"] is True
    assert "Новогодний сбор" in g["heroTitle"]
    assert g["goalHidden"] is False and "2 400 ₽" in g["goalHtml"] and "20 000 ₽" in g["goalHtml"] and "12%" in g["goalHtml"]
    assert 'role="progressbar"' in g["goalHtml"] and 'aria-valuenow="12"' in g["goalHtml"]
    assert g["previewHidden"] is False and g["seasonWrapHidden"] is False
    # В «Новогодние поздравления» записи с текстом идут первыми, осенняя запись не попадает
    assert g["seasonList"].index("С наступающим!") < g["seasonList"].index("Сергей")
    assert "Осенний донат" not in g["seasonList"]
    # В топе бейдж «НГ» только у Анны (она донатила в декабре), не у Олега
    top_anna, top_oleg = g["topHtml"].split("Олег", 1)
    assert "season-badge" in top_anna and "season-badge" not in top_oleg
    # В общем списке осенняя карточка Олега без сезонного бейджа
    assert "season-badge" in g["listHtml"]
    assert "season-badge" not in g["listHtml"].split("Олег", 1)[1]
    # Без goal_rub показывается счётчик участников без пустого прогресс-бара
    ng = out["inSeasonNoGoal"]
    assert ng["goalHidden"] is False and "season-counter" in ng["goalHtml"] and "season-progress" not in ng["goalHtml"]
    # Вне сезона возвращается обычный вид
    o = out["outOfSeason"]
    assert o["heroFestive"] is False and o["heroTitle"] == "Поддержать проект"
    assert o["goalHidden"] is True and o["previewHidden"] is True and o["seasonWrapHidden"] is True


_FESTIVE_TREE_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '#/support', pathname: '/' };
const nodes = {};
const makeEl = (id) => {
  const classes = new Set();
  return {
    id: id || '', innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
    addEventListener() {}, setAttribute() {}, removeAttribute() {},
    querySelector: () => null,
    classList: {
      add(...xs) { xs.forEach((c) => classes.add(c)); },
      remove(...xs) { xs.forEach((c) => classes.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (classes.has(c)) classes.delete(c); else classes.add(c); } else if (f) classes.add(c); else classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
  };
};
global.document = Object.assign(makeEl('doc'), {
  documentElement: makeEl('html'), body: makeEl('body'), createElement: makeEl,
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || makeEl(id)),
});
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
for (const f of ['core.js', 'shared.js', 'festive.js', 'components.js']) require(path.join(process.env.JS_DIR, f));
const App = window.App;
const toasts = [];
App.toast = (msg) => toasts.push(msg);
const html = App.festive.art.communityTreeHtml([
  { name: 'Анна П.', amount: 500, currency: 'RUB', message: 'С Новым годом!' },
], 1);
App.actions['tree-ornament']({ dataset: { idx: '0' } });
const filledCap = nodes['support-tree-caption'].textContent;
App.actions['tree-ornament']({ dataset: { idx: '-1' } });
const emptyCap = nodes['support-tree-caption'].textContent;
process.stdout.write(JSON.stringify({
  html,
  full: App.festive.art.communityTreeHtml(Array.from({ length: 20 }, (_, i) => ({ name: 'Гость ' + i })), 20),
  scene: App.festive.art.sceneSvg(),
  mini: App.festive.art.miniTreeSvg(),
  filledCap,
  emptyCap,
  toasts,
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_festive_community_tree_and_art_helpers():
    res = subprocess.run(["node", "-e", _FESTIVE_TREE_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.replace("\u00a0", " ").replace(" ", " "))
    assert "season-tree-svg" in out["html"] and 'data-action="tree-ornament"' in out["html"]
    assert "АП" in out["html"] and "fx-mini-tree" in out["mini"]
    # Игрушки — настоящие кнопки (работают с клавиатуры); одна игрушка и одно «ваше место»
    assert out["html"].count("<button") == 2 and 'aria-label="Ваше место на ёлке"' in out["html"]
    # Мест на ёлке 12: лишние имена не рисуются, подпись говорит об этом честно
    assert out["full"].count("<button") == 12 and "поддержали 20 раз" in out["full"]
    # Футер — архитектурное украшение: скрыт от экранных дикторов, с кристаллами и мягким боке, без мультяшного снеговика
    assert 'aria-hidden="true"' in out["scene"] and "fx-crystal-shimmer" in out["scene"] and "fx-l " in out["scene"]
    assert "fx-trunk" not in out["mini"] and "fx-sm-wave" not in out["scene"]
    assert "Анна П." in out["filledCap"] and "С Новым годом!" in out["filledCap"]
    assert "Свободное место на ёлке" in out["emptyCap"]
    assert len(out["toasts"]) == 2


def test_festive_css_moves_only_when_switched_on():
    """Праздничный блок: движение только при data-festive="on" (в «calm» всё стоит), снег под страницей."""
    css = (ASSETS / "static" / "app.css").read_text(encoding="utf-8")
    block = css[css.index("Новогоднее оформление"):]
    rules = re.sub(r"@keyframes[^{]+\{(?:[^{}]*\{[^{}]*\})*\s*\}", "", block)
    animated = [sel for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", rules) if "animation" in body]
    assert animated
    for selectors in animated:
        for sel in selectors.split(","):
            assert 'data-festive="on"' in sel, sel.strip()
    # Снег поверх содержимого закрывал просмотр фото: canvas живёт под страницей, .app без z-index
    assert re.search(r"\.festive-canvas\{[^}]*z-index:-1", block)
    assert not re.search(r"\.app\{[^}]*z-index", block)
    assert not re.search(r"\.main>\*[^{]*\{[^}]*z-index", block)
    assert "transition:all" not in block


_THEME_INIT_HARNESS = r"""
const path = require('path');
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(path.join(process.env.JS_DIR, 'theme-init.js'), 'utf8');
function runCase({ stored, darkMedia, throwStorage }) {
  const attrs = {};
  const ctx = {
    document: { documentElement: { setAttribute: (k, v) => { attrs[k] = v; } } },
    localStorage: {
      getItem: () => { if (throwStorage) throw new Error('blocked'); return stored; },
    },
    matchMedia: () => ({ matches: !!darkMedia }),
  };
  ctx.window = ctx;
  vm.runInNewContext(code, ctx);
  return attrs['data-theme'];
}
process.stdout.write(JSON.stringify({
  savedDark: runCase({ stored: 'dark', darkMedia: false }),
  savedLight: runCase({ stored: 'light', darkMedia: true }),
  mediaDark: runCase({ stored: null, darkMedia: true }),
  mediaLight: runCase({ stored: null, darkMedia: false }),
  brokenDark: runCase({ stored: 'light', darkMedia: true, throwStorage: true }),
}));
"""


_CSRF_HEADER_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const el = () => ({ innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
  addEventListener() {}, setAttribute() {}, classList: { add() {}, remove() {}, toggle() {} } });
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: el,
  querySelectorAll: () => [], querySelector: () => null, getElementById: () => el() });
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
const seen = [];
global.fetch = async (url, opts) => {
  seen.push({ url, method: opts.method, headers: opts.headers });
  return { ok: true, status: 200, json: async () => ({ ok: true }) };
};
require(path.join(process.env.JS_DIR, 'core.js'));
(async () => {
  await window.App.api.get('/api/status');
  await window.App.api.post('/api/settings', { gentle: true });
  process.stdout.write(JSON.stringify(seen));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_csp_no_inline_scripts_theme_init_and_csrf_header():
    html = APP_HTML.read_text(encoding="utf-8")
    # Ни одного встроенного <script> в app.html — совместимо с CSP script-src 'self'
    scripts = re.findall(r"<script\b[^>]*>.*?</script>", html, re.DOTALL | re.IGNORECASE)
    assert scripts
    for tag in scripts:
        open_tag, body = tag.split(">", 1)
        body = body.rsplit("</script>", 1)[0].strip()
        assert 'src="/static/js/' in open_tag, tag
        assert body == "", tag
    head = html.split("</head>", 1)[0]
    assert '<script src="/static/js/theme-init.js?v=__APP_VERSION__"></script>' in head

    res = subprocess.run(["node", "-e", _THEME_INIT_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == {
        "savedDark": "dark",
        "savedLight": "light",
        "mediaDark": "dark",
        "mediaLight": "light",
        "brokenDark": "dark",
    }

    res_hdr = subprocess.run(["node", "-e", _CSRF_HEADER_HARNESS], capture_output=True, text=True, encoding="utf-8",
                             env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res_hdr.returncode == 0, res_hdr.stderr
    reqs = json.loads(res_hdr.stdout)
    assert reqs[0]["headers"] == {"X-Yadisk-UI": "1"}
    assert reqs[1]["headers"] == {"X-Yadisk-UI": "1", "Content-Type": "application/json"}


_SHARED_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const keyListeners = new Set();
const makeFocusEl = (name) => ({
  name,
  disabled: false,
  isConnected: true,
  focused: 0,
  focus() { this.focused += 1; global.document.activeElement = this; },
  closest: () => null,
});
const trigger = makeFocusEl('trigger');
const b1 = makeFocusEl('b1');
const b2 = makeFocusEl('b2');
const modal1 = {
  querySelectorAll: () => [b1, b2],
  contains: (x) => x === b1 || x === b2,
};
const lbClose = makeFocusEl('lbClose');
const modal2 = {
  querySelectorAll: () => [lbClose],
  contains: (x) => x === lbClose,
};
const el = () => ({ innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
  addEventListener() {}, setAttribute() {}, classList: { add() {}, remove() {}, toggle() {} } });
global.document = Object.assign(el(), {
  documentElement: el(), body: el(), createElement: el,
  activeElement: trigger,
  querySelectorAll: () => [], querySelector: () => null, getElementById: () => el(),
  addEventListener: (t, fn) => { if (t === 'keydown') keyListeners.add(fn); },
  removeEventListener: (t, fn) => { if (t === 'keydown') keyListeners.delete(fn); },
});
const store = {};
let broken = false;
global.localStorage = {
  getItem: (k) => { if (broken) throw new Error('blocked'); return k in store ? store[k] : null; },
  setItem: (k, v) => { if (broken) throw new Error('blocked'); store[k] = String(v); },
};
global.matchMedia = () => ({ matches: false, addEventListener() {} });
for (const f of ['core.js', 'shared.js']) require(path.join(process.env.JS_DIR, f));
const App = window.App;

const fireKey = (key, shiftKey = false) => {
  let prevented = false;
  for (const fn of [...keyListeners]) fn({ key, shiftKey, preventDefault: () => { prevented = true; } });
  return prevented;
};

(async () => {
  const safe = {
    https: App.safeHref('https://example.com/a?x=1'),
    http: App.safeHref('http://127.0.0.1:8000/guide'),
    rel: App.safeHref('/api/logs/bundle'),
    hash: App.safeHref('#/support'),
    js: App.safeHref('javascript:alert(1)'),
    jsCase: App.safeHref('  JaVaScRiPt:alert(1)', '/fallback'),
    data: App.safeHref('data:text/html,<script>alert(1)</script>'),
    vbs: App.safeHref('vbscript:msgbox(1)'),
    protoRel: App.safeHref('//evil.example/x'),
    ctrl: App.safeHref('java\nscript:alert(1)'),
  };

  App.storage.setJson('k1', { a: 42 });
  const stOk = App.storage.getJson('k1', null);
  broken = true;
  App.storage.setJson('k2', { b: 7 });
  const stBroken = App.storage.getJson('k2', null);
  const stFallback = App.storage.get('missing', 'def');

  const calls = [];
  const resolvers = [];
  const fn = App.coalesce((arg) => new Promise((r) => {
    calls.push(arg);
    resolvers.push(r);
  }));
  const p1 = fn('first');
  fn('second');
  fn('third');
  resolvers.shift()();
  await new Promise((r) => setTimeout(r, 0));
  resolvers.shift()();
  await p1;

  // Focus trap + nested lightbox stack
  let c1 = 0; let c2 = 0;
  let r1 = null; let r2 = null;
  r1 = App.trapFocus(modal1, () => { c1 += 1; r1(); });
  const afterOpen1 = document.activeElement.name;
  fireKey('Tab', true); // Shift+Tab from first -> last
  const afterShiftTab = document.activeElement.name;
  fireKey('Tab', false); // Tab from last -> first
  const afterTab = document.activeElement.name;
  r2 = App.trapFocus(modal2, () => { c2 += 1; r2(); });
  const afterOpen2 = document.activeElement.name;
  fireKey('Escape'); // closes only modal2
  const afterEscTop = document.activeElement.name;
  fireKey('Escape'); // closes modal1 -> returns to trigger
  const afterEscBase = document.activeElement.name;

  process.stdout.write(JSON.stringify({
    safe, stOk, stBroken, stFallback, calls,
    trap: { afterOpen1, afterShiftTab, afterTab, afterOpen2, afterEscTop, afterEscBase, c1, c2, listenersLeft: keyListeners.size },
    beat: App.heartbeatHtml({ running: true, lastActivityAt: 100, now: 112 }),
    dt: App.fmtDateTime(1760891234, '—'),
    dtEmpty: App.fmtDateTime(null, '—'),
  }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_shared_helpers_safe_href_storage_coalesce_and_trap_focus():
    res = subprocess.run(["node", "-e", _SHARED_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["safe"] == {
        "https": "https://example.com/a?x=1",
        "http": "http://127.0.0.1:8000/guide",
        "rel": "/api/logs/bundle",
        "hash": "#/support",
        "js": "#",
        "jsCase": "/fallback",
        "data": "#",
        "vbs": "#",
        "protoRel": "#",
        "ctrl": "#",
    }
    assert out["stOk"] == {"a": 42}
    assert out["stBroken"] == {"b": 7}
    assert out["stFallback"] == "def"
    assert out["calls"] == ["first", "third"]
    assert out["trap"] == {
        "afterOpen1": "b1",
        "afterShiftTab": "b2",
        "afterTab": "b1",
        "afterOpen2": "lbClose",
        "afterEscTop": "b1",
        "afterEscBase": "trigger",
        "c1": 1,
        "c2": 1,
        "listenersLeft": 0,
    }
    assert "Программа работает" in out["beat"] and "12 сек назад" in out["beat"]
    assert re.search(r"\d{2}\.\d{2}", out["dt"]) and out["dtEmpty"] == "—"


_DONATE_ICON_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const nodes = {};
const mkEl = () => {
  const cls = new Set();
  return {
    innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
    addEventListener() {}, setAttribute() {}, removeAttribute() {},
    querySelector: () => null,
    classList: {
      add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c),
      toggle: (c, on) => { if (on === undefined ? !cls.has(c) : on) cls.add(c); else cls.delete(c); },
    },
  };
};
global.document = Object.assign(mkEl(), {
  documentElement: mkEl(), body: mkEl(), createElement: mkEl,
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl()),
});
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
for (const f of ['core.js', 'shared.js', 'festive.js', 'components.js']) require(path.join(process.env.JS_DIR, f));
const App = window.App;
const card = App.donateCard({ kind: 'season', key: 'ny-2026', milestone: 1000, files: 1500, bytes: 1e6 }, 'https://dalink.to/x', 'ny-2026');
const badUrlCard = App.donateCard({ kind: 'done', key: 'm-0', milestone: 0, files: 10, bytes: 100 }, 'javascript:alert(1)', null);
App.renderHeader({ app_version: '3.4.0', token: { ok: true }, cookies: { ok: false }, config: { download_dir: 'D:\\dl', download_dir_set: true } }, false);
process.stdout.write(JSON.stringify({
  card,
  badUrlCard,
  giftIcon: App.icon('gift'),
  footerText: nodes['footer-text'].textContent,
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_donate_card_keeps_mini_tree_out_of_primary_button_and_header_updates_footer():
    res = subprocess.run(["node", "-e", _DONATE_ICON_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    card = out["card"]
    b_icon = card.split('<span class="b-icon">', 1)[1].split("</span>", 1)[0]
    btn_primary = card.split('<a class="btn primary"', 1)[1].split("</a>", 1)[0]
    assert "fx-mini-tree" in b_icon
    assert "fx-mini-tree" not in btn_primary
    assert out["giftIcon"] in btn_primary
    assert "javascript:" not in out["badUrlCard"] and 'href="https://dalink.to/davronsvv"' in out["badUrlCard"]
    assert out["footerText"] == "Бэкап Яндекс.Диска 3.4.0"


_UPLOAD_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '#/upload', pathname: '/' };
const nodes = {};
const mkEl = (id) => {
  const cls = new Set();
  return {
    id: id || '', innerHTML: '', textContent: '', className: '', value: '', checked: false, disabled: false,
    max: 100, dataset: {}, style: {},
    addEventListener() {}, setAttribute() {}, removeAttribute() {},
    classList: {
      add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c),
      toggle: (c, on) => { if (on === undefined ? !cls.has(c) : on) cls.add(c); else cls.delete(c); },
    },
  };
};
global.document = Object.assign(mkEl('doc'), {
  documentElement: mkEl('html'), body: mkEl('body'), createElement: mkEl,
  activeElement: null,
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl(id)),
});
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
const fetched = [];
global.fetch = async (url) => {
  fetched.push(url);
  if (url === '/api/upload/status') {
    return {
      ok: true, status: 200,
      json: async () => ({
        running: false, mode: 'idle', cookies: { present: true, ok: true },
        config: { source_dir: 'C:\\OldDir', max_workers: 2, chunk_mb: 16, strict_quota_guard: true, watch_mode: false },
        stats: { media_files: 120, total_files: 120, uploaded: 10, pending: 110, failed: 0 },
        events: [],
      }),
    };
  }
  if (url.startsWith('/api/upload/files')) {
    const sp = new URL('http://x' + url).searchParams;
    const offset = Number(sp.get('offset') || 0);
    const limit = Number(sp.get('limit') || 50);
    const total = 120;
    const count = Math.max(0, Math.min(limit, total - offset));
    const items = Array.from({ length: count }, (_, i) => ({
      rel_path: `img_${offset + i + 1}.jpg`, media_kind: 'photo', size: 1024, status: 'pending',
    }));
    return { ok: true, status: 200, json: async () => ({ items, total, offset, limit }) };
  }
  return { ok: true, status: 200, json: async () => ({ ok: true }) };
};
for (const f of ['core.js', 'shared.js', 'components.js', 'screens/upload.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
const tick = () => new Promise((r) => setTimeout(r, 20));
(async () => {
  const root = mkEl('screen-upload');
  App.screens.upload.mount(root);
  const mountedHtml = root.innerHTML;
  App.uploadPrefillDir('D:\\Sorted\\People');
  App.screens.upload.show();
  await tick();
  const afterPrefill = nodes['up-src'].value;
  const page1 = {
    count: nodes['up-files-count'].textContent,
    info: nodes['up-files-page-info'].textContent,
    prev: nodes['up-files-prev'].disabled,
    next: nodes['up-files-next'].disabled,
  };
  App.actions['up-files-page']({ dataset: { dir: 'next' } });
  await tick();
  const page2 = {
    count: nodes['up-files-count'].textContent,
    info: nodes['up-files-page-info'].textContent,
    prev: nodes['up-files-prev'].disabled,
    next: nodes['up-files-next'].disabled,
  };
  App.actions['up-files-page']({ dataset: { dir: 'next' } });
  await tick();
  const page3 = {
    count: nodes['up-files-count'].textContent,
    info: nodes['up-files-page-info'].textContent,
    prev: nodes['up-files-prev'].disabled,
    next: nodes['up-files-next'].disabled,
  };
  App.actions['up-files-page']({ dataset: { dir: 'prev' } });
  await tick();
  const backTo2 = {
    count: nodes['up-files-count'].textContent,
    info: nodes['up-files-page-info'].textContent,
  };
  process.stdout.write(JSON.stringify({ mountedHtml, afterPrefill, page1, page2, page3, backTo2, fetched }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_upload_pagination_and_prefill_dir():
    res = subprocess.run(["node", "-e", _UPLOAD_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.replace("\u00a0", " "))
    assert 'class="btn small" href="/api/upload/export.csv"' in out["mountedHtml"]
    assert "btn-link" not in out["mountedHtml"]
    assert out["afterPrefill"] == "D:\\Sorted\\People"
    assert out["page1"] == {"count": "Показано 1–50 из 120", "info": "Стр. 1 из 3", "prev": True, "next": False}
    assert out["page2"] == {"count": "Показано 51–100 из 120", "info": "Стр. 2 из 3", "prev": False, "next": False}
    assert out["page3"] == {"count": "Показано 101–120 из 120", "info": "Стр. 3 из 3", "prev": False, "next": True}
    assert out["backTo2"] == {"count": "Показано 51–100 из 120", "info": "Стр. 2 из 3"}
    file_urls = [u for u in out["fetched"] if u.startswith("/api/upload/files")]
    assert any("offset=50" in u for u in file_urls) and any("offset=100" in u for u in file_urls)


_PEOPLE_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '#/people', pathname: '/' };
const nodes = {};
const mkEl = (tag) => {
  const cls = new Set();
  const attrs = {};
  const listeners = {};
  const children = [];
  return {
    tagName: (tag || 'DIV').toUpperCase(),
    id: '', innerHTML: '', textContent: '', className: '', value: '', checked: false, disabled: false,
    max: 100, dataset: {}, style: { setProperty() {} }, children,
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    async trigger(type, ev = {}) { for (const fn of (listeners[type] || [])) await fn(ev); },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
    removeAttribute(k) { delete attrs[k]; },
    append(...xs) { children.push(...xs); },
    appendChild(x) { children.push(x); return x; },
    replaceChildren(...xs) { children.length = 0; children.push(...xs); },
    querySelectorAll: () => [],
    querySelector: () => null,
    contains: () => false,
    focus() { global.document.activeElement = this; },
    classList: {
      add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c),
      toggle: (c, on) => { if (on === undefined ? !cls.has(c) : on) cls.add(c); else cls.delete(c); },
    },
    _attrs: attrs,
  };
};
global.document = Object.assign(mkEl('doc'), {
  documentElement: mkEl('html'), body: mkEl('body'),
  activeElement: null,
  createElement: (tag) => mkEl(tag),
  createDocumentFragment: () => mkEl('frag'),
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => {
    if (!nodes[id]) { nodes[id] = mkEl('div'); nodes[id].id = id; }
    return nodes[id];
  },
});
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
let failSettings = false;
global.fetch = async (url, opts) => {
  if (url === '/api/people/settings' && opts && opts.method === 'POST') {
    if (failSettings) return { ok: false, status: 409, json: async () => ({ detail: 'Идёт задача' }) };
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  }
  if (url === '/api/people/status') {
    return {
      ok: true, status: 200,
      json: async () => ({
        running: false, available: true, phase: 'idle',
        config: { source_dir: 'D:\\Photos', model_pack: 'antelopev2', prefer_gpu: true, target_dir: '' },
        stats: { photos: 10, scanned: 10, videos: 0, faces_active: 5, faces_assigned: 5, persons_total: 1, persons_named: 1, errors: 0 },
        model: { ready: true, pack: 'antelopev2', providers: ['CPUExecutionProvider'], gpu_available: false },
        events: [],
      }),
    };
  }
  if (url.startsWith('/api/people/persons')) {
    return {
      ok: true, status: 200,
      json: async () => ({ items: [{ id: 1, name: 'Маша', is_named: true, is_ignored: false, face_count: 5, media_count: 4, cover_face_id: 11 }] }),
    };
  }
  return { ok: true, status: 200, json: async () => ({ items: [] }) };
};
for (const f of [
  'core.js', 'shared.js', 'components.js',
  'screens/people/state.js', 'screens/people/scan.js', 'screens/people/studio.js',
  'screens/people/plan.js', 'screens/people/sort.js',
]) require(path.join(process.env.JS_DIR, f));
const App = window.App;
App.toast = () => {};
const tick = () => new Promise((r) => setTimeout(r, 20));
(async () => {
  const root = mkEl('section');
  App.screens.people.mount(root);
  const html = root.innerHTML;
  App.screens.people.show();
  await tick();

  // Ошибка сохранения model_pack / prefer_gpu должна откатывать контролы к сохранённым значениям
  failSettings = true;
  const packEl = nodes['ppl-model-pack'];
  const gpuEl = nodes['ppl-prefer-gpu'];
  document.activeElement = packEl;
  packEl.value = 'buffalo_l';
  await packEl.trigger('change');
  const revertedPack = packEl.value;
  document.activeElement = gpuEl;
  gpuEl.checked = false;
  await gpuEl.trigger('change');
  const revertedGpu = gpuEl.checked;

  // Переключение шагов и подвкладок обновляет aria-selected / aria-pressed
  App.actions['ppl-step']({ dataset: { step: '2' } });
  await tick();
  const tab2Selected = nodes['ppl-tab-2'].getAttribute('aria-selected');
  App.actions['ppl-subtab']({ dataset: { subtab: 'bridges' } });
  const subBridgesPressed = nodes['ppl-subtab-bridges'].getAttribute('aria-pressed');
  const subAllPressed = nodes['ppl-subtab-all'].getAttribute('aria-pressed');

  // Кнопка сохранения карточки в Face Wall имеет aria-label
  App.actions['ppl-subtab']({ dataset: { subtab: 'all' } });
  const frag = nodes['ppl-wall-grid'].children[0];
  const card = frag && frag.children[0];
  const body = card && card.children[1];
  const form = body && body.children[1];
  const saveBtn = form && form.children[2];

  process.stdout.write(JSON.stringify({
    html,
    revertedPack,
    revertedGpu,
    tab2Selected,
    subBridgesPressed,
    subAllPressed,
    saveBtnAria: saveBtn && saveBtn.getAttribute('aria-label'),
  }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_people_split_modules_a11y_and_settings_revert():
    people_dir = ASSETS / "static" / "js" / "screens" / "people"
    assert not (ASSETS / "static" / "js" / "screens" / "people.js").exists()
    assert sorted(p.name for p in people_dir.glob("*.js")) == [
        "plan.js", "scan.js", "sort.js", "state.js", "studio.js",
    ]
    res = subprocess.run(["node", "-e", _PEOPLE_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    html = out["html"]
    for i in range(1, 5):
        assert f'id="ppl-tab-{i}"' in html and f'aria-controls="ppl-panel-{i}"' in html
        assert f'id="ppl-panel-{i}"' in html and f'role="tabpanel" aria-labelledby="ppl-tab-{i}"' in html
    assert out["revertedPack"] == "antelopev2"
    assert out["revertedGpu"] is True
    assert out["tab2Selected"] == "true"
    assert out["subBridgesPressed"] == "true" and out["subAllPressed"] == "false"
    assert out["saveBtnAria"] == "Сохранить имя и год рождения"


_FESTIVE_MODES_AND_SUMMARY_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '?festive=1', hash: '#/home', pathname: '/' };
const nodes = {};
const mkEl = (id) => {
  const cls = new Set();
  const attrs = {};
  return {
    id: id || '', innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
    addEventListener() {}, removeEventListener() {},
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    querySelector: () => null,
    querySelectorAll: () => [],
    focus() {},
    classList: {
      add(...xs) { xs.forEach((c) => cls.add(c)); },
      remove(...xs) { xs.forEach((c) => cls.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (cls.has(c)) cls.delete(c); else cls.add(c); } else if (f) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
  };
};
const rootEl = mkEl('html');
global.document = Object.assign(mkEl('doc'), {
  documentElement: rootEl, body: mkEl('body'), createElement: mkEl,
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl(id)),
});
const store = {};
global.localStorage = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
};
global.matchMedia = () => ({ matches: false, addEventListener() {} });

for (const f of ['core.js', 'shared.js', 'festive_gl.js', 'festive.js', 'year_summary.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;

// ?festive=1 включает сезон даже летом
const summer = new Date(2026, 6, 15, 12);
const seasonPreview = App.festive.season(summer);

// Цикл трёх честных режимов: on -> calm -> plain -> on + звук гирлянды
App.festive.paint();
const soundInit = App.festive.garlandSoundOn();
const soundBtnInit = nodes['garland-sound'].innerHTML;
App.festive.toggleGarlandSound();
const soundAfter = App.festive.garlandSoundOn();
const soundBtnAfter = nodes['garland-sound'].innerHTML;
App.festive.toggleGarlandSound();
const m0 = {
  attr: rootEl.getAttribute('data-festive'),
  label: nodes['festive-toggle'].innerHTML,
  sum: nodes['side-summary'].innerHTML,
  snowSide: nodes['side-snowball'].innerHTML,
  snowBar: nodes['home-festive-bar'].innerHTML,
  snowApi: typeof App.festive.snowballSalvo === 'function' && typeof App.festive.throwSnowball === 'function',
  snowCount: App.festive.snowballCount(),
};
App.festive.toggle();
const m1 = { attr: rootEl.getAttribute('data-festive'), label: nodes['festive-toggle'].innerHTML, calm: App.festive.calm(), snowBar: nodes['home-festive-bar'].innerHTML };
App.festive.toggle();
const m2 = { attr: rootEl.getAttribute('data-festive'), label: nodes['festive-toggle'].innerHTML, bar: nodes['home-festive-bar'].innerHTML };
App.festive.toggle();
const m3 = { attr: rootEl.getAttribute('data-festive'), calm: App.festive.calm() };

// Модалка «Итоги года» + текстовая сводка
const sampleSummary = {
  year: 2026, next_year: 2027, demo: true, has_data: true,
  total_files: 19765, total_bytes: 87700000000, total_bytes_text: '81,7 ГБ',
  rank: { title: 'Хранитель семейного архива', subtitle: 'Всё надёжно сохранено локально.' },
  sources: { disk: { files: 6015, bytes_text: '24,8 ГБ' }, unlim: { files: 13602, bytes_text: '55,7 ГБ' }, links: { links: 3, files: 148, bytes_text: '1,2 ГБ' }, uploads: { files: 420, bytes_text: '2,3 ГБ' } },
  categories: [{ key: 'photos', label: 'Фото', files: 15200, pct: 77 }, { key: 'videos', label: 'Видео', files: 1480, pct: 8 }],
  people: { named: 14, total_persons: 18, faces: 8420, scanned_media: 12480 },
  highlights: { busiest_month_label: 'Ноябрь 2026', busiest_month_files: 4812, oldest_photo_year: 2014, largest_file_text: '4,0 ГБ' },
};
App.api.get = async () => ({ ok: true, data: sampleSummary });
(async () => {
  await App.yearSummary.open();
  const modalHtml = nodes['ys-modal-body'].innerHTML;
  const rootHiddenOpen = nodes['year-summary-root'].classList.contains('hidden');
  App.actions['year-summary-theme']({ dataset: { theme: 'aurora' } });
  const auroraModalHtml = nodes['ys-modal-body'].innerHTML;
  const shareText = App.yearSummary.buildShareText(sampleSummary);
  App.yearSummary.close();
  const rootHiddenClosed = nodes['year-summary-root'].classList.contains('hidden');
  process.stdout.write(JSON.stringify({ seasonPreview, soundInit, soundBtnInit, soundAfter, soundBtnAfter, m0, m1, m2, m3, modalHtml, auroraModalHtml, rootHiddenOpen, rootHiddenClosed, shareText }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_festive_three_modes_preview_flag_and_year_summary_modal():
    res = subprocess.run(["node", "-e", _FESTIVE_MODES_AND_SUMMARY_HARNESS], capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.replace("\u00a0", " "))
    assert out["seasonPreview"] is True
    assert out["soundInit"] is True and "<svg" in out["soundBtnInit"]
    assert out["soundAfter"] is False and out["soundBtnAfter"] != out["soundBtnInit"]
    assert out["m0"]["attr"] == "on" and "Убрать снег и гирлянду" in out["m0"]["label"]
    assert "Открытка вашего архива" in out["m0"]["sum"]
    assert "Кинуть снежок" in out["m0"]["snowSide"]
    assert "festive-snow-btn" in out["m0"]["snowBar"] and out["m0"]["snowApi"] is True and out["m0"]["snowCount"] == 0
    assert out["m1"]["attr"] == "calm" and out["m1"]["calm"] is True and "Обычный вид" in out["m1"]["label"]
    assert "festive-snow-btn" not in out["m1"]["snowBar"]
    assert out["m2"]["attr"] == "plain" and "Включить Новый год" in out["m2"]["label"] and out["m2"]["bar"] == ""
    assert out["m3"]["attr"] == "on" and out["m3"]["calm"] is False
    assert out["rootHiddenOpen"] is False and out["rootHiddenClosed"] is True
    assert "Хранитель семейного архива" in out["modalHtml"]
    assert "Скачать открытку (PNG)" in out["modalHtml"]
    assert 'data-action="year-summary-theme" data-theme="aurora"' in out["modalHtml"]
    assert 'ys-theme-btn active" aria-pressed="true" data-action="year-summary-theme" data-theme="aurora"' in out["auroraModalHtml"]
    assert "14" in out["modalHtml"] and "Ноябрь 2026" in out["modalHtml"]
    assert "Итоги 2026 года" in out["shareText"] and "81,7 ГБ" in out["shareText"]


_LANE_C_UX_POLISH_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '?festive=1', hash: '#/support', pathname: '/' };
const nodes = {};
const copied = [];
Object.defineProperty(global, 'navigator', {
  value: { clipboard: { writeText: async (txt) => { copied.push(txt); } } },
  configurable: true,
});

const mkEl = (id) => {
  const cls = new Set();
  const attrs = {};
  const listeners = {};
  const el = {
    id: id || '',
    innerHTML: '',
    textContent: '',
    href: '',
    src: '',
    value: '',
    title: '',
    className: '',
    dataset: {},
    style: {},
    children: [],
    appendChild(c) { this.children.push(c); return c; },
    replaceChildren(...xs) { this.children = xs; },
    remove() {},
    closest() { return null; },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener() {},
    async trigger(type, ev = {}) {
      for (const fn of listeners[type] || []) await fn(Object.assign({ target: el, preventDefault() {} }, ev));
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    querySelector: () => null,
    querySelectorAll: () => [],
    focus() { global.document.activeElement = el; },
    classList: {
      add(...xs) { xs.forEach((c) => cls.add(c)); },
      remove(...xs) { xs.forEach((c) => cls.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (cls.has(c)) cls.delete(c); else cls.add(c); } else if (f) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
  };
  return el;
};

const rootEl = mkEl('html');
global.document = Object.assign(mkEl('doc'), {
  documentElement: rootEl,
  body: mkEl('body'),
  activeElement: null,
  createElement: (tag) => mkEl(tag),
  querySelectorAll: () => [],
  querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl(id)),
});
const store = {};
global.localStorage = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
};
global.matchMedia = () => ({ matches: false, addEventListener() {} });

for (const f of [
  'core.js', 'shared.js', 'components.js', 'flag.js', 'festive_gl.js', 'festive.js',
  'year_summary.js', 'screens/home.js', 'screens/support.js',
]) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
const RealDate = Date;
function withDate(y, m, d, fn) {
  global.Date = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : [y, m, d, 12])); }
    static now() { return argsNow(y, m, d); }
  };
  try { return fn(); } finally { global.Date = RealDate; }
}
const argsNow = (y, m, d) => new RealDate(y, m, d, 12).getTime();

const mockTreeSlot = mkEl('tree-slot');
nodes['support-tree'] = mkEl('support-tree');
nodes['support-tree'].querySelector = (sel) => (sel === '.tree-ornament[data-idx="-1"]' ? mockTreeSlot : null);
const mockAuroraBtn = mkEl('ys-aurora-btn');
nodes['ys-modal-body'] = mkEl('ys-modal-body');
nodes['ys-modal-body'].querySelector = (sel) => (sel === '.ys-theme-btn[data-theme="aurora"]' ? mockAuroraBtn : null);

(async () => {
  // 1. Порядок домашнего экрана + Ctrl-клик по donateCard + flag.safeHref
  const homeRoot = mkEl('screen-home');
  App.screens.home.mount(homeRoot);
  const homeMountedHtml = homeRoot.innerHTML;
  const doneSec = Math.floor(argsNow(2026, 11, 3) / 1000);
  const flagSafeOut = withDate(2026, 11, 3, () => {
    const stEvil = {
      app_version: '3.4.0',
      telegram_url: 'javascript:alert(1)',
      donation_url: 'javascript:evil()',
      rescue: { running: false, state: 'done', finished_at: doneSec, summary: { complete: true, downloaded_files: 1250, downloaded_bytes: 5368709120 } },
      sources: {},
    };
    App.state.status = stEvil;
    App.screens.home.show();
    App.screens.home.update(stEvil);
    return {
      card: nodes['home-flag-card'].innerHTML,
      donate: nodes['home-donate'].innerHTML,
    };
  });

  // 2. Интерактивный конструктор пожелания, личный якорь и склонения при people=1 на #/support
  const supRoot = mkEl('screen-support');
  App.screens.support.mount(supRoot);
  const supportRes = await withDate(2026, 11, 3, async () => {
    const status = {
      app_version: '3.4.0',
      donation_url: 'https://dalink.to/davronsvv',
      telegram_url: 'https://t.me/davronsv',
      rescue: { summary: { downloaded_files: 1250, downloaded_bytes: 5368709120 } },
    };
    App.state.status = status;
    App.supporters = {
      updated: '2026-12-03',
      people: 1,
      top_min_rub: 500,
      season: { key: 'ny-2026', year: 2026, donations: 1, people: 1, wishes: 1, rub: 300, goal_rub: null },
      top: [],
      supporters: [{ name: 'Анна', amount: 300, currency: 'RUB', date: '2026-12-03', message: 'Удачи!' }],
    };
    App.screens.support.update(status);
    App.actions['support-wish-preset']({ dataset: { amount: '1000' } });
    nodes['support-wish-name'].value = 'Иван Петров';
    await nodes['support-wish-name'].trigger('input');
    nodes['support-wish-msg'].value = 'Спасибо за архив!';
    await nodes['support-wish-msg'].trigger('input');
    await App.actions['support-wish-copy']();
    return {
      anchorHidden: nodes['support-value-anchor'].classList.contains('hidden'),
      anchorHtml: nodes['support-value-anchor'].innerHTML,
      goalHtml: nodes['support-season-goal'].innerHTML,
      countText: nodes['support-count'].textContent,
      wishCardHtml: nodes['support-wish-card'].innerHTML,
      slotInitials: mockTreeSlot.textContent,
      slotPreviewing: mockTreeSlot.classList.contains('previewing'),
      slotTitle: mockTreeSlot.title,
      copied: copied.slice(),
    };
  });

  // 3. Склонение количества донатов на ёлке при total=22
  const tree22Html = App.festive.art.communityTreeHtml([{ name: 'Анна', amount: 300, currency: 'RUB' }], 22);

  // 4. Январское поздравление, заголовок загрузки/ошибки и фокус на кнопке темы в «Итогах года»
  const summarySample = {
    year: 2026, next_year: 2027, has_data: true,
    total_files: 100, total_bytes_text: '1 ГБ',
    rank: { title: 'Хранитель', subtitle: 'Субтитр' },
    sources: {}, categories: [], people: {}, highlights: {},
  };
  let loadingHtml = '';
  App.api.get = async () => {
    loadingHtml = nodes['ys-modal-body'].innerHTML;
    return { ok: true, data: summarySample };
  };
  await App.yearSummary.open();
  const supportBtnInModal = nodes['ys-modal-body'].innerHTML;
  document.activeElement = null;
  App.actions['year-summary-theme']({ dataset: { theme: 'aurora' } });
  const auroraFocused = document.activeElement === mockAuroraBtn;
  App.yearSummary.close();

  App.api.get = async () => ({ ok: false, error: 'Сбой' });
  await App.yearSummary.open();
  const errorHtml = nodes['ys-modal-body'].innerHTML;
  App.yearSummary.close();

  const janShare = withDate(2027, 0, 7, () => App.yearSummary.buildShareText(summarySample));

  process.stdout.write(JSON.stringify({
    homeMountedHtml,
    flagSafeOut,
    supportRes,
    tree22Html,
    loadingHtml,
    supportBtnInModal,
    auroraFocused,
    errorHtml,
    janShare,
  }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_support_wish_builder_pluralization_january_and_theme_focus():
    res = subprocess.run(["node", "-e", _LANE_C_UX_POLISH_HARNESS], capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.replace("\u00a0", " "))
    hm = out["homeMountedHtml"]
    assert hm.index('id="home-sources"') < hm.index('id="home-donate"')
    assert "javascript:" not in out["flagSafeOut"]["card"]
    assert "https://t.me/davronsv" in out["flagSafeOut"]["card"]
    assert "https://dalink.to/davronsvv" in out["flagSafeOut"]["card"]
    sr = out["supportRes"]
    assert sr["anchorHidden"] is False and "1 250" in sr["anchorHtml"] and "бесплатно и без подписок" in sr["anchorHtml"]
    assert "поддержал 1 человек и оставил 1 поздравление" in sr["goalHtml"]
    assert sr["countText"] == "Спасибо 1 человеку, который помог проекту"
    assert "1 000 ₽" in sr["wishCardHtml"] and "Иван Петров" in sr["wishCardHtml"] and "Спасибо за архив!" in sr["wishCardHtml"]
    assert sr["slotInitials"] == "ИП" and sr["slotPreviewing"] is True and "Иван Петров" in sr["slotTitle"]
    assert sr["copied"] == ["Иван Петров: Спасибо за архив!"]
    assert "поддержали 22 раза" in out["tree22Html"]
    assert 'id="ys-modal-title"' in out["loadingHtml"]
    assert 'id="ys-modal-title"' in out["errorHtml"]
    assert 'class="btn btn-festive-gold" data-action="year-summary-support"' in out["supportBtnInModal"]
    assert out["auroraFocused"] is True
    assert "С Новым 2027 годом!" in out["janShare"] and "С наступающим" not in out["janShare"]


_OFFLINE_WHISPER_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '#/sort', pathname: '/' };
const scheduledTimers = [];
const realSetTimeout = global.setTimeout;
global.setTimeout = (fn, ms) => {
  scheduledTimers.push(ms);
  return realSetTimeout(fn, ms);
};
const nodes = {};
const mkEl = (id) => {
  const cls = new Set();
  const listeners = {};
  const el = {
    id: id || '', innerHTML: '', textContent: '', value: '', checked: false, disabled: false,
    max: 100, dataset: {}, style: {}, children: [],
    appendChild(c) { this.children.push(c); return c; },
    replaceChildren(...xs) { this.children = xs; },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    async trigger(type, ev = {}) {
      for (const fn of listeners[type] || []) await fn(Object.assign({ target: el, preventDefault() {} }, ev));
    },
    setAttribute() {}, removeAttribute() {},
    querySelector: () => null, querySelectorAll: () => [],
    classList: {
      add(...xs) { xs.forEach((c) => cls.add(c)); },
      remove(...xs) { xs.forEach((c) => cls.delete(c)); },
      toggle(c, on) { if (on === undefined ? !cls.has(c) : on) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
  };
  return el;
};
global.document = Object.assign(mkEl('doc'), {
  documentElement: mkEl('html'), body: mkEl('body'), activeElement: null,
  createElement: (tag) => mkEl(tag), createDocumentFragment: () => mkEl('frag'),
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl(id)),
});
const store = {};
global.localStorage = { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } };
global.matchMedia = () => ({ matches: false, addEventListener() {} });

const fetched = [];
global.fetch = async (url) => {
  fetched.push(url);
  if (url === '/api/upload/status') {
    return {
      ok: true, status: 200,
      json: async () => ({
        running: false, mode: 'done', cookies: { present: true, ok: true },
        config: { source_dir: 'D:\\Photos' },
        stats: { media_files: 10, total_files: 10, uploaded: 10, pending: 0, failed: 0 },
        live: { phase: 'done' }, events: [],
      }),
    };
  }
  if (url === '/api/people/status') {
    return {
      ok: true, status: 200,
      json: async () => ({
        running: false, available: true, phase: 'idle',
        config: { source_dir: 'D:\\Photos' }, stats: { persons_total: 1 }, events: [],
      }),
    };
  }
  return { ok: true, status: 200, json: async () => ({ items: [], total: 0, offset: 0, limit: 50 }) };
};

for (const f of [
  'core.js', 'shared.js', 'components.js',
  'screens/sort.js', 'screens/upload.js', 'screens/setup.js',
  'screens/people/state.js', 'screens/people/scan.js', 'screens/people/studio.js',
  'screens/people/plan.js', 'screens/people/sort.js',
]) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
App.toast = () => {};
const tick = () => new Promise((r) => realSetTimeout(r, 20));

(async () => {
  const whisperBefore = App.quietWhisper('Архив проверен.');
  App.donateSeen.save({ donated: true, closed: [], season: [] });
  const whisperAfterDonated = App.quietWhisper('Архив проверен.');
  App.donateSeen.save({ donated: false, closed: [], season: [] });

  // Сортировка: тихий шёпот, кнопка «Открыть папку» и блокировка офлайн
  App.screens.sort.mount(mkEl('screen-sort'));
  const sortStatus = {
    config: { download_dir: 'D:\\DL' },
    tasks: { organize: { running: false, started_at: 100, log_tail: ['organize_result | {"moved":5,"errors":0,"cleaned":1}'] } },
  };
  App.state.offline = false;
  App.screens.sort.update(sortStatus);
  const sortDoneHtml = nodes['sort-out'].innerHTML;
  App.state.offline = true;
  App.screens.sort.update(sortStatus);
  const sortOfflineDisabled = nodes['sort-report-btn'].disabled && nodes['sort-stop-btn'].disabled;

  // Upload: офлайн-режим не шлёт опросы, отключает кнопки, сохраняет счётчики
  App.state.offline = false;
  App.screens.upload.mount(mkEl('screen-upload'));
  App.screens.upload.show();
  await tick();
  const upWhisperDone = nodes['up-whisper'].innerHTML;
  const upKpisBefore = nodes['up-kpis'].innerHTML;
  const upFetchesBefore = fetched.length;
  App.state.offline = true;
  App.screens.upload.update();
  const upFetchesOffline = fetched.length - upFetchesBefore;
  const upOfflineDisabled = nodes['up-start-btn'].disabled && nodes['up-scan-btn'].disabled;
  const upKpisPreserved = nodes['up-kpis'].innerHTML === upKpisBefore;

  // People: офлайн-режим не опрашивает /api/people/status и отключает кнопки
  App.state.offline = false;
  App.screens.people.mount(mkEl('screen-people'));
  App.screens.people.show();
  await tick();
  const pplFetchesBefore = fetched.length;
  App.state.offline = true;
  App.screens.people.update();
  const pplFetchesOffline = fetched.length - pplFetchesBefore;
  const pplOfflineDisabled = nodes['ppl-scan-btn'].disabled;

  // Setup: access-saved с warn=true не планирует авто-переход
  App.state.offline = false;
  App.state.route = 'setup';
  const setupRoot = mkEl('screen-setup');
  App.screens.setup.mount(setupRoot);
  scheduledTimers.length = 0;
  await setupRoot.trigger('access-saved', { detail: { kind: 'folder', warn: true } });
  const warnTimers = scheduledTimers.slice();
  await setupRoot.trigger('access-saved', { detail: { kind: 'token', warn: false } });
  const okTimers = scheduledTimers.slice();

  process.stdout.write(JSON.stringify({
    whisperBefore, whisperAfterDonated, sortDoneHtml, sortOfflineDisabled,
    upWhisperDone, upFetchesOffline, upOfflineDisabled, upKpisPreserved,
    pplFetchesOffline, pplOfflineDisabled, warnTimers, okTimers,
  }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_whispers_offline_mode_and_setup_warn_delay():
    res = subprocess.run(["node", "-e", _OFFLINE_WHISPER_HARNESS], capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert 'href="#/support"' in out["whisperBefore"] and out["whisperAfterDonated"] == ""
    assert 'data-action="open-folder"' in out["sortDoneHtml"] and 'href="#/support"' in out["sortDoneHtml"]
    assert out["sortOfflineDisabled"] is True
    assert 'href="#/support"' in out["upWhisperDone"]
    assert out["upFetchesOffline"] == 0 and out["upOfflineDisabled"] is True and out["upKpisPreserved"] is True
    assert out["pplFetchesOffline"] == 0 and out["pplOfflineDisabled"] is True
    assert out["warnTimers"] == []
    assert 900 in out["okTimers"]


_NY_GAME_AND_SUPPORT_FILTER_HARNESS = r"""
const path = require('path');
const nodes = {};
function makeEl(id) {
  if (nodes[id]) return nodes[id];
  const cls = new Set();
  const listeners = {};
  const attrs = {};
  const el = {
    id, value: '', disabled: false, dataset: {}, _innerHTML: '', textContent: '',
    title: '', href: '',
    style: { setProperty() {}, removeProperty() {} },
    classList: {
      add: (...c) => c.forEach((x) => cls.add(x)),
      remove: (...c) => c.forEach((x) => cls.delete(x)),
      toggle: (c, on) => (on === undefined ? (cls.has(c) ? cls.delete(c) : cls.add(c)) : (on ? cls.add(c) : cls.delete(c))),
      contains: (c) => cls.has(c),
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    removeEventListener() {},
    async trigger(ev, extra = {}) {
      for (const fn of (listeners[ev] || [])) await fn(Object.assign({ target: el }, extra));
    },
    querySelectorAll: () => [],
    querySelector: () => null,
    getContext: () => ({
      setTransform() {}, fillRect() {}, clearRect() {}, beginPath() {}, closePath() {},
      moveTo() {}, lineTo() {}, arc() {}, arcTo() {}, ellipse() {}, stroke() {}, fill() {},
      clip() {}, save() {}, restore() {}, translate() {}, rotate() {}, roundRect() {},
      fillText() {}, measureText: (s) => ({ width: String(s || '').length * 10 }),
      createLinearGradient: () => ({ addColorStop() {} }),
      createRadialGradient: () => ({ addColorStop() {} }),
    }),
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 560, height: 340 }),
    focus() {}, scrollIntoView() {},
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return el._innerHTML; },
    set(v) {
      el._innerHTML = String(v);
      const idRe = /\bid="([^"]+)"/g;
      let m;
      while ((m = idRe.exec(el._innerHTML)) !== null) {
        if (!nodes[m[1]]) nodes[m[1]] = makeEl(m[1]);
      }
    },
  });
  nodes[id] = el;
  return el;
}

const mem = {};
global.localStorage = { getItem: (k) => (k in mem ? mem[k] : null), setItem: (k, v) => { mem[k] = String(v); } };
global.location = { search: '?game=1', hash: '#/home' };
global.window = global;
global.addEventListener = () => {};
global.removeEventListener = () => {};
global.scrollTo = () => {};
global.navigator = {};
global.matchMedia = () => ({ matches: false });
global.requestAnimationFrame = () => 1;
global.cancelAnimationFrame = () => {};
global.document = {
  documentElement: Object.assign(makeEl('__html'), { setAttribute() {}, getAttribute: () => 'on', removeAttribute() {} }),
  getElementById: (id) => nodes[id] || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
  body: { appendChild() {} },
  createElement: () => makeEl('__dyn_' + Math.random()),
};

for (const id of ['ny-game-root', 'year-summary-root', 'screen-support', 'toast', 'dialog-root', 'side-game', 'home-festive-bar']) {
  makeEl(id);
}
for (const f of ['core.js', 'shared.js', 'components.js', 'flag.js', 'year_summary.js', 'ny_game.js', 'screens/support.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
const RealDate = Date;
global.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : [2026, 11, 4, 12])); }
};
try {
  const ranks = [0, 600, 1300, 2200].map((s) => App.nyGame.rankForScore(s).title);
  // Правила счёта: серия поднимает множитель, промах опускает на ступень, 503 сбрасывает
  const R = App.nyGame.rules;
  let g = R.newScore();
  for (const k of ['photo', 'photo', 'photo', 'gold']) g = R.caught(g, k);
  const hit = R.caught({ ...g, streak: 14 }, 'err503');
  const rules = {
    score: g.score, mult: R.multiplier(g.streak), bestStreak: g.bestStreak, maxMult: R.multiplier(99),
    missed: R.multiplier(R.missed({ ...g, streak: 7 }, 'photo').streak),
    missedLow: R.missed({ ...g, streak: 2 }, 'gold').streak,
    missedBad: R.missed({ ...g, streak: 7 }, 'err503').streak,
    hit: [hit.score, hit.streak, hit.hits],
    bonusKeepsScore: R.caught(g, 'ice') === g,
    clean: [R.cleanBonus({ ...g, photo: 9, gold: 1 }), R.cleanBonus({ ...g, photo: 9, gold: 1, hits: 1 }), R.cleanBonus(g)],
    kinds: [0, 0.6, 0.8, 0.93, 0.99].map((r) => R.kindFor(r, false)),
    finaleKinds: [0.5, 0.95].map((r) => R.kindFor(r, true)),
  };
  App.nyGame.open();
  const openedHtml = nodes['ny-game-root'].innerHTML;
  const playHtml = nodes['ny-game-body'].innerHTML;
  App.nyGame.finishRound();
  const doneHtml = nodes['ny-game-body'].innerHTML;

  // Переход из игры на «Поддержать» должен предзаполнить пожелание в конструкторе
  App.screens.support.mount(nodes['screen-support']);
  const mountedSupportHtml = nodes['screen-support'].innerHTML;
  App.supporters = {
    updated: '2026-12-04',
    people: 3,
    top_min_rub: 500,
    season: { key: 'ny-2026', year: 2026, donations: 2, people: 2, wishes: 1, rub: 1300, goal_rub: 20000 },
    top: [],
    supporters: [
      { name: 'Анна', amount: 1000, currency: 'RUB', date: '2026-12-03', message: 'С Новым годом!' },
      { name: 'Борис', amount: 300, currency: 'RUB', date: '2026-12-02', message: null },
      { name: 'Олег', amount: 500, currency: 'RUB', date: '2026-10-15', message: 'Осенний привет' },
    ],
  };
  App.screens.support.update({ app_version: '3.5.0' });
  const seasonFilterVisibleWithItems = !nodes['support-filter-season'].classList.contains('hidden');
  App.actions['ny-game-donate']();
  App.screens.support.update({ app_version: '3.5.0' });
  const msgAfterGame = nodes['support-wish-msg'].value;
  const wishCardHtml = nodes['support-wish-card'].innerHTML;
  const gameCtaHtml = nodes['support-game-cta'].innerHTML;

  // Фильтры и поиск по списку поддерживающих
  App.actions['supporters-filter']({ dataset: { filter: 'wishes' } });
  const wishesHtml = nodes['support-list'].innerHTML;
  App.actions['supporters-filter']({ dataset: { filter: 'season' } });
  const seasonHtml = nodes['support-list'].innerHTML;
  // Если сезонных донатов нет, фильтр «К Новому году» скрывается и активный фильтр сбрасывается на «Все»
  App.supporters = {
    updated: '2026-12-04',
    people: 1,
    top_min_rub: 500,
    season: { key: 'ny-2026', year: 2026, donations: 0, people: 0, wishes: 0, rub: 0, goal_rub: 20000 },
    top: [],
    supporters: [
      { name: 'Олег', amount: 500, currency: 'RUB', date: '2026-10-15', message: 'Осенний привет' },
    ],
  };
  App.screens.support.update({ app_version: '3.5.0' });
  const seasonFilterHiddenNoSeasonItems = nodes['support-filter-season'].classList.contains('hidden');
  const noSeasonFallbackHtml = nodes['support-list'].innerHTML;

  App.supporters = {
    updated: '2026-12-04',
    people: 3,
    top_min_rub: 500,
    season: { key: 'ny-2026', year: 2026, donations: 2, people: 2, wishes: 1, rub: 1300, goal_rub: 20000 },
    top: [],
    supporters: [
      { name: 'Анна', amount: 1000, currency: 'RUB', date: '2026-12-03', message: 'С Новым годом!' },
      { name: 'Борис', amount: 300, currency: 'RUB', date: '2026-12-02', message: null },
      { name: 'Олег', amount: 500, currency: 'RUB', date: '2026-10-15', message: 'Осенний привет' },
    ],
  };
  App.screens.support.update({ app_version: '3.5.0' });
  App.actions['supporters-filter']({ dataset: { filter: 'all' } });
  nodes['support-search'].value = 'Борис';
  nodes['support-search'].trigger('input');
  const searchBorisHtml = nodes['support-list'].innerHTML;
  nodes['support-search'].value = 'несуществующий_ник';
  nodes['support-search'].trigger('input');
  const searchEmptyHtml = nodes['support-list'].innerHTML;

  process.stdout.write(JSON.stringify({
    ranks, rules, openedHtml, playHtml, doneHtml, mountedSupportHtml, msgAfterGame, wishCardHtml, gameCtaHtml,
    seasonFilterVisibleWithItems, wishesHtml, seasonHtml, seasonFilterHiddenNoSeasonItems, noSeasonFallbackHtml,
    searchBorisHtml, searchEmptyHtml,
  }));
} finally {
  global.Date = RealDate;
}
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_ny_game_and_supporters_filter_search():
    res = subprocess.run(["node", "-e", _NY_GAME_AND_SUPPORT_FILTER_HARNESS], capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["ranks"] == ["Новичок архива", "Хранитель фото", "Повелитель бэкапов", "Легенда облака"]
    assert "ny-game-canvas" in out["openedHtml"] or "nyg-canvas" in out["playHtml"]
    assert "ny-game-donate" in out["doneHtml"] and "ny-game-restart" in out["doneHtml"]
    assert "nyg-streak" in out["playHtml"] and "Лучшая серия" in out["doneHtml"]
    # Три фото по 10 очков, четвёртым золото уже с множителем ×2: 30 + 60
    assert out["rules"] == {
        "score": 90, "mult": 2, "bestStreak": 4, "maxMult": 5,
        "missed": 2, "missedLow": 0, "missedBad": 7,
        "hit": [75, 0, 1],
        "bonusKeepsScore": True,
        "clean": [50, 0, 0],
        "kinds": ["photo", "gold", "err503", "ice", "gift"],
        "finaleKinds": ["gold", "ice"],
    }
    assert "С комментариями" in out["mountedSupportHtml"]
    assert "С поздравлениями" not in out["mountedSupportHtml"]
    assert "Найти имя или комментарий" in out["mountedSupportHtml"]
    assert "новогодней игре" in out["msgAfterGame"]
    assert "новогодней игре" in out["wishCardHtml"]
    assert "ny-game-open" in out["gameCtaHtml"]
    assert out["seasonFilterVisibleWithItems"] is True
    # Фильтр «С комментариями» скрывает Бориса (message=null), оставляя Анну и Олега
    assert "Анна" in out["wishesHtml"] and "Олег" in out["wishesHtml"] and "Борис" not in out["wishesHtml"]
    # Фильтр «К Новому году» скрывает осеннего Олега
    assert "Анна" in out["seasonHtml"] and "Борис" in out["seasonHtml"] and "Олег" not in out["seasonHtml"]
    # Без сезонных записей фильтр «К Новому году» скрыт, а listFilter сброшен на 'all'
    assert out["seasonFilterHiddenNoSeasonItems"] is True
    assert "Олег" in out["noSeasonFallbackHtml"]
    # Поиск по имени
    assert "Борис" in out["searchBorisHtml"] and "Анна" not in out["searchBorisHtml"]
    assert "supporters-reset-filter" in out["searchEmptyHtml"]


_UI_UPDATE_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '?festive=1', hash: '#/home', pathname: '/' };
const nodes = {};
const mkEl = (id) => {
  const cls = new Set();
  const attrs = {};
  return {
    id: id || '', innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
    addEventListener() {}, removeEventListener() {},
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    querySelector: () => null,
    querySelectorAll: () => [],
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 960, height: 90 }),
    classList: {
      add(...xs) { xs.forEach((c) => cls.add(c)); },
      remove(...xs) { xs.forEach((c) => cls.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (cls.has(c)) cls.delete(c); else cls.add(c); } else if (f) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
  };
};
const rootEl = mkEl('html');
const snowCtx = {
  clearRect() {}, fillRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, arc() {},
  stroke() {}, fill() {}, save() {}, restore() {}, translate() {}, rotate() {}, drawImage() {},
  setTransform() {}, createRadialGradient: () => ({ addColorStop() {} }), getImageData: () => ({ data: [186, 230, 253, 255] }),
};
nodes['festive-canvas'] = Object.assign(mkEl('festive-canvas'), { width: 0, height: 0, getContext: () => snowCtx });
global.document = Object.assign(mkEl('doc'), {
  documentElement: rootEl, body: mkEl('body'),
  createElement: (tag) => Object.assign(mkEl(tag), { width: 0, height: 0, getContext: () => snowCtx }),
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl(id)),
});
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });

for (const f of ['core.js', 'shared.js', 'components.js', 'flag.js', 'festive_gl.js', 'festive.js', 'screens/home.js', 'screens/support.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
const RealDate = Date;
global.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : [2026, 11, 24, 12])); }
};
try {
  App.festive.paint();
  const garlandSvg = nodes['garland-svg'].innerHTML;
  const garlandViewBox = nodes['garland-svg'].getAttribute('viewBox');
  const sceneRunning = nodes['festive-scene'].getAttribute('data-running');
  App.festive.ringGarland(false);
  App.festiveGL.sync(true, true, false);
  const isGl = App.festiveGL.isWebGL();

  App.screens.home.mount(mkEl('screen-home'));
  App.screens.home.update({
    app_version: '3.5.1',
    rescue: {
      state: 'running', running: true, started_at: 100, last_activity_at: 100, now: 105,
      summary: { selected_files: 100, downloaded_files: 40, left_files: 60 },
      sources: { disk: { enabled: true, configured: true, state: 'downloading', files: { done: 40, selected: 100 } }, unlim: { enabled: false, configured: false } },
    },
    settings: { sources: ['disk'] },
  });
  const runningActions = nodes['home-actions'].innerHTML;

  App.screens.home.update({
    app_version: '3.5.1',
    rescue: {
      state: 'done', running: false, finished_at: 200,
      summary: { complete: true, selected_files: 100, downloaded_files: 100 },
      sources: { disk: { enabled: true, configured: true, state: 'done', files: { done: 100, selected: 100 } }, unlim: { enabled: false, configured: false } },
    },
    settings: { sources: ['disk'] },
  });
  const doneActions = nodes['home-actions'].innerHTML;

  App.screens.support.mount(mkEl('screen-support'));
  App.supporters = {
    updated: '2026-12-24', people: 1, top_min_rub: 500,
    season: { key: 'ny-2026', year: 2026, donations: 1, people: 1, wishes: 1, rub: 1000, goal_rub: 20000 },
    top: [], supporters: [{ name: 'Анна', amount: 1000, currency: 'RUB', date: '2026-12-24', message: 'Удачи!' }],
  };
  App.screens.support.update({ app_version: '3.5.1', donation_url: 'https://dalink.to/davronsvv', telegram_url: 'https://t.me/davronsv' });
  const supportArt = nodes['support-hero-art'].innerHTML;
  const supportDonate = nodes['support-donate'].innerHTML;

  process.stdout.write(JSON.stringify({
    garlandSvg, garlandViewBox, sceneRunning, isGl, runningActions, doneActions, supportArt, supportDonate,
  }));
} finally {
  global.Date = RealDate;
}
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_svg_garland_2d_snowfall_and_updated_hero_support_ui():
    res = subprocess.run(["node", "-e", _UI_UPDATE_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert 'class="garland-wire"' in out["garlandSvg"] and 'class="garland-glass"' in out["garlandSvg"]
    assert 'class="garland-hook"' in out["garlandSvg"] and out["garlandViewBox"] == "0 0 960 90"
    assert out["sceneRunning"] == "true" and out["isGl"] is False
    assert 'data-action="open-folder"' in out["runningActions"] and "Итоги 2026 года" in out["runningActions"]
    assert 'class="btn-festive-gold big"' in out["doneActions"] and "Итоги 2026 года" in out["doneActions"]
    assert "fx-mini-tree" in out["supportArt"]
    assert "Поддержать к Новому году" in out["supportDonate"]


_FESTIVE_POLISH_HARNESS = r"""
const path = require('path');
global.window = globalThis;
const winListeners = {};
const docListeners = {};
global.addEventListener = (t, fn) => { (winListeners[t] = winListeners[t] || []).push(fn); };
global.removeEventListener = () => {};
global.location = { search: '?festive=1', hash: '#/home', pathname: '/' };
const nodes = {};
let garlandRect = { left: 16, top: 100, bottom: 174, width: 734, height: 74 };
const mkEl = (id) => {
  const cls = new Set();
  const attrs = {};
  const listeners = {};
  return {
    id: id || '', innerHTML: '', textContent: '', value: '', disabled: false,
    className: '', dataset: {}, style: {},
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    removeEventListener() {},
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    querySelector: () => null,
    querySelectorAll: () => [],
    getBoundingClientRect: () => (id === 'garland' || id === 'garland-svg' ? garlandRect : { left: 0, top: 0, width: 560, height: 340 }),
    focus() {},
    classList: {
      add(...xs) { xs.forEach((c) => cls.add(c)); },
      remove(...xs) { xs.forEach((c) => cls.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (cls.has(c)) cls.delete(c); else cls.add(c); } else if (f) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
  };
};
let drawImageCalls = 0;
let crystalLineCalls = 0;
const snowCtx = {
  clearRect() {}, fillRect() {}, beginPath() {}, closePath() {},
  moveTo() {}, lineTo() { crystalLineCalls++; }, arc() {}, arcTo() {}, ellipse() {},
  stroke() {}, fill() {}, clip() {}, save() {}, restore() {},
  translate() {}, rotate() {}, roundRect() {}, fillText() {},
  measureText: () => ({ width: 20 }),
  drawImage() { drawImageCalls++; },
  setTransform() {},
  createLinearGradient: () => ({ addColorStop() {} }),
  createRadialGradient: () => ({ addColorStop() {} }),
  getImageData: () => ({ data: [186, 230, 253, 255] }),
};
const rootEl = mkEl('html');
nodes['festive-canvas'] = Object.assign(mkEl('festive-canvas'), { width: 0, height: 0, getContext: () => snowCtx });
nodes['snowball-canvas'] = Object.assign(mkEl('snowball-canvas'), { width: 0, height: 0, getContext: () => snowCtx });
global.document = Object.assign(mkEl('doc'), {
  hidden: false,
  documentElement: rootEl, body: mkEl('body'),
  createElement: (tag) => Object.assign(mkEl(tag), { width: 0, height: 0, getContext: () => snowCtx }),
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl(id)),
  addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
  removeEventListener: () => {},
});
const store = { 'yadisk-festive': 'plain' };
global.localStorage = { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
let nextRafId = 1;
const rafQueue = new Map();
global.requestAnimationFrame = (fn) => {
  const id = nextRafId++;
  rafQueue.set(id, fn);
  return id;
};
global.cancelAnimationFrame = (id) => { rafQueue.delete(id); };
global.innerWidth = 1920;
global.innerHeight = 1080;

for (const f of ['core.js', 'shared.js', 'components.js', 'flag.js', 'festive_gl.js', 'festive.js', 'ny_game.js', 'screens/home.js', 'screens/support.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
const RealDate = Date;
global.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : [2026, 11, 24, 12])); }
};
try {
  // 1. plain mode на Главной скрывает золотую звезду
  App.festive.paint();
  App.screens.home.mount(mkEl('screen-home'));
  App.screens.home.update({
    app_version: '3.5.1',
    rescue: {
      state: 'done', running: false, finished_at: 200,
      summary: { complete: true, selected_files: 10, downloaded_files: 10 },
      sources: { disk: { enabled: true, configured: true, state: 'done', files: { done: 10, selected: 10 } }, unlim: { enabled: false, configured: false } },
    },
    settings: { sources: ['disk'] },
  });
  const plainVisual = nodes['home-visual'].innerHTML;

  // Включаем полный праздничный режим
  store['yadisk-festive'] = 'on';
  App.festive.paint();

  // 2. Support wish-builder текст кнопки + обновление #support-game-cta после рекорда
  App.state.route = 'support';
  let renderCalls = 0;
  App.render = () => {
    renderCalls++;
    App.screens.support.update({ app_version: '3.5.1', donation_url: 'https://dalink.to/davronsvv' });
  };
  nodes['screen-support'] = mkEl('screen-support');
  App.screens.support.mount(nodes['screen-support']);
  App.supporters = {
    updated: '2026-12-24', people: 1, top_min_rub: 500,
    season: { key: 'ny-2026', year: 2026, donations: 1, people: 1, wishes: 1, rub: 1000, goal_rub: 20000 },
    top: [], supporters: [{ name: 'Анна', amount: 1000, currency: 'RUB', date: '2026-12-24', message: 'Удачи!' }],
  };
  App.screens.support.update({ app_version: '3.5.1', donation_url: 'https://dalink.to/davronsvv' });
  const wishPreviewHtml = nodes['support-wish-preview'].innerHTML;
  const gameCtaBefore = nodes['support-game-cta'].innerHTML;
  App.nyGame.open();
  App.nyGame.finishRound();
  App.screens.support.update({ app_version: '3.5.1', donation_url: 'https://dalink.to/davronsvv' });
  const gameCtaAfter = nodes['support-game-cta'].innerHTML;
  // Меняем рекорд в хранилище и проверяем, что обновление экрана перерисует CTA
  store['yadisk-ny-game-best'] = '1500';
  App.screens.support.update({ app_version: '3.5.1', donation_url: 'https://dalink.to/davronsvv' });
  const gameCtaAfterBest = nodes['support-game-cta'].innerHTML;

  // 3. Snowball resume после document.hidden = true -> false
  App.festive.throwSnowball(320, 240);
  const hasSbBeforeHide = [...rafQueue.values()].some((fn) => fn.name === 'sbFrame');
  document.hidden = true;
  App.festive.syncCanvas();
  const hasSbWhileHidden = [...rafQueue.values()].some((fn) => fn.name === 'sbFrame');
  document.hidden = false;
  App.festive.syncCanvas();
  const hasSbAfterShow = [...rafQueue.values()].some((fn) => fn.name === 'sbFrame');

  // 4. Garland hover на узком экране (vpW = 800, garland.top = 100, pointer at clientY = 128)
  global.innerWidth = 800;
  global.innerHeight = 900;
  for (const fn of (winListeners.resize || [])) fn();
  App.festive.syncCanvas();
  // Выполняем начальный кадр гирлянды, чтобы gRaf сбросился перед проверкой реакции на pointermove
  for (const [id, fn] of [...rafQueue.entries()]) {
    if (fn.name === 'garlandFrame') { rafQueue.delete(id); fn(16); }
  }
  rafQueue.clear();
  for (const fn of (winListeners.pointermove || [])) fn({ clientX: 300, clientY: 128 });
  for (const fn of (winListeners.pointermove || [])) fn({ clientX: 315, clientY: 128 });
  const hasGarlandAfterNarrowMove = [...rafQueue.values()].some((fn) => fn.name === 'garlandFrame');

  // 5. Snowfall 2D layer-2 сохраняется при уменьшении окна с 1920x1080 до 800x600
  global.innerWidth = 1920;
  global.innerHeight = 1080;
  App.festiveGL.resize();
  global.innerWidth = 800;
  global.innerHeight = 600;
  drawImageCalls = 0;
  crystalLineCalls = 0;
  App.festiveGL.sync(true, true, false);
  // Гасим таймеры перед завершением Node-скрипта
  document.hidden = true;
  App.festive.syncCanvas();

  process.stdout.write(JSON.stringify({
    plainHasStar: plainVisual.includes('festive-star'),
    wishHasNewYearLabel: wishPreviewHtml.includes('«Поддержать к Новому году»') && !wishPreviewHtml.includes('«Поддержать на DonationAlerts»'),
    gameCtaUpdated: gameCtaAfterBest.includes('1') && gameCtaAfterBest.includes('500') && gameCtaAfterBest !== gameCtaBefore,
    hasSbBeforeHide,
    hasSbWhileHidden,
    hasSbAfterShow,
    hasGarlandAfterNarrowMove,
    layer2DrawnAfterShrink: (drawImageCalls + crystalLineCalls) > 0,
    drawImageCalls,
    crystalLineCalls,
  }));
} finally {
  global.Date = RealDate;
}
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_festive_design_polish_regressions():
    res = subprocess.run(["node", "-e", _FESTIVE_POLISH_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["plainHasStar"] is False
    assert out["wishHasNewYearLabel"] is True
    assert out["gameCtaUpdated"] is True
    assert out["hasSbBeforeHide"] is True
    assert out["hasSbWhileHidden"] is False
    assert out["hasSbAfterShow"] is True
    assert out["hasGarlandAfterNarrowMove"] is True
    assert out["layer2DrawnAfterShrink"] is True and out["drawImageCalls"] > 0 and out["crystalLineCalls"] > 0


_SORT_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.location = { search: '', hash: '#/sort', pathname: '/' };
const nodes = {};
const mkEl = (id) => {
  const cls = new Set();
  const listeners = {};
  return {
    id: id || '', innerHTML: '', textContent: '', value: '', disabled: false,
    dataset: {}, style: {},
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    trigger(type, ev = {}) { for (const fn of listeners[type] || []) fn(Object.assign({ target: this }, ev)); },
    setAttribute() {}, removeAttribute() {},
    querySelector: () => null, querySelectorAll: () => [],
    classList: {
      add(...xs) { xs.forEach((c) => cls.add(c)); },
      remove(...xs) { xs.forEach((c) => cls.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (cls.has(c)) cls.delete(c); else cls.add(c); } else if (f) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
  };
};
global.document = Object.assign(mkEl('doc'), {
  documentElement: mkEl('html'), body: mkEl('body'), activeElement: null,
  createElement: (tag) => mkEl(tag), querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl(id)),
});
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
for (const f of ['core.js', 'shared.js', 'components.js', 'screens/sort.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;

// 1. Вкладка проснулась/перезагрузилась после долгого сканирования: отчёт в last_summary, log_tail пустой,
//    а папка отличалась от download_dir по умолчанию
App.screens.sort.mount(mkEl('screen-sort'));
const sumPayload = {
  action: 'report-only',
  root: 'E:\\Сборник фото',
  total: 500,
  total_bytes: 1048576,
  duplicates: 12,
  duplicates_bytes: 4096,
  shelves: { 'Фото': { count: 488, bytes: 1044480 } },
  folders: 5,
  examples: [],
};
App.screens.sort.update({
  config: { download_dir: 'D:\\Default' },
  pipeline: { running: false },
  tasks: {
    organize: {
      running: false,
      started_at: 1700000000,
      finished_at: 1700000600,
      was_stopped: false,
      log_tail: [],
      last_summary: '14:20:00  organize_summary | ' + JSON.stringify(sumPayload),
    },
  },
});
const restored = {
  path: nodes['sort-path'].value,
  applyDisabled: nodes['sort-apply-btn'].disabled,
  note: nodes['sort-note'].textContent,
  outTitle: nodes['sort-out-title'].textContent,
};

// 2. Разный регистр/слеш на Windows не должен отключать кнопку
nodes['sort-path'].value = 'e:/сборник фото/';
nodes['sort-path'].trigger('input');
const sameNorm = {
  applyDisabled: nodes['sort-apply-btn'].disabled,
  note: nodes['sort-note'].textContent,
};

// 3. Ввод другой папки сразу отключает кнопку и объясняет причину; возврат пути включает её обратно
nodes['sort-path'].value = 'E:\\Другая папка';
nodes['sort-path'].trigger('input');
const changed = {
  applyDisabled: nodes['sort-apply-btn'].disabled,
  note: nodes['sort-note'].textContent,
};
nodes['sort-path'].value = 'E:\\Сборник фото';
nodes['sort-path'].trigger('input');
const restoredAgain = {
  applyDisabled: nodes['sort-apply-btn'].disabled,
  note: nodes['sort-note'].textContent,
};

// 4. Завершённый move-запуск показывает «Готово» и держит «Разложить файлы» выключенной
App.screens.sort.mount(mkEl('screen-sort'));
App.screens.sort.update({
  config: { download_dir: 'D:\\Default' },
  pipeline: { running: false },
  tasks: {
    organize: {
      running: false,
      started_at: 1700001000,
      finished_at: 1700001100,
      was_stopped: false,
      log_tail: [
        'organize_summary | ' + JSON.stringify(Object.assign({}, sumPayload, { action: 'move' })),
        'organize_result | {"moved":488,"errors":0,"cleaned":5}',
      ],
      last_summary: '14:30:00  organize_summary | ' + JSON.stringify(Object.assign({}, sumPayload, { action: 'move' })),
    },
  },
});
const afterMove = {
  applyDisabled: nodes['sort-apply-btn'].disabled,
  outTitle: nodes['sort-out-title'].textContent,
  outHtml: nodes['sort-out'].innerHTML,
};

process.stdout.write(JSON.stringify({ restored, sameNorm, changed, restoredAgain, afterMove }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_sort_keeps_apply_enabled_after_reload_and_long_wait():
    res = subprocess.run(["node", "-e", _SORT_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["restored"]["path"] == "E:\\Сборник фото"
    assert out["restored"]["applyDisabled"] is False
    assert "Отчёт готов" in out["restored"]["note"] and "в любой момент" in out["restored"]["note"]
    assert out["restored"]["outTitle"] == "Что получится"
    assert out["sameNorm"]["applyDisabled"] is False
    assert out["changed"]["applyDisabled"] is True and "Папка изменилась" in out["changed"]["note"]
    assert out["restoredAgain"]["applyDisabled"] is False
    assert out["afterMove"]["applyDisabled"] is True and out["afterMove"]["outTitle"] == "Готово"
    assert "488" in out["afterMove"]["outHtml"]






_FESTIVE_MOTION_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.removeEventListener = () => {};
global.location = { search: '?festive=1', hash: '#/home', pathname: '/' };
const nodes = {};
const mkEl = (id) => {
  const cls = new Set();
  const attrs = {};
  return {
    id: id || '', innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
    addEventListener() {}, removeEventListener() {},
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    querySelector: () => null, querySelectorAll: () => [],
    getBoundingClientRect: () => ({ left: 0, top: 0, bottom: 90, width: 960, height: 90 }),
    classList: {
      add(...xs) { xs.forEach((c) => cls.add(c)); },
      remove(...xs) { xs.forEach((c) => cls.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (cls.has(c)) cls.delete(c); else cls.add(c); } else if (f) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
  };
};
const snowCtx = {
  clearRect() {}, fillRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, arc() {},
  stroke() {}, fill() {}, save() {}, restore() {}, translate() {}, rotate() {}, drawImage() {},
  setTransform() {}, createRadialGradient: () => ({ addColorStop() {} }),
};
nodes['festive-canvas'] = Object.assign(mkEl('festive-canvas'), { width: 0, height: 0, getContext: () => snowCtx });
global.document = Object.assign(mkEl('doc'), {
  hidden: false, documentElement: mkEl('html'), body: mkEl('body'),
  createElement: (tag) => Object.assign(mkEl(tag), { width: 0, height: 0, getContext: () => snowCtx }),
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl(id)),
});
global.localStorage = { getItem: () => null, setItem() {} };
// Система просит «меньше движения» — как Windows с выключенными эффектами анимации
global.matchMedia = () => ({ matches: true, addEventListener() {} });
const rafQueue = new Map();
let rafId = 1;
global.requestAnimationFrame = (fn) => { rafQueue.set(rafId, fn); return rafId++; };
global.cancelAnimationFrame = (id) => { rafQueue.delete(id); };
global.innerWidth = 1440;
global.innerHeight = 900;

for (const f of ['core.js', 'shared.js', 'components.js', 'flag.js', 'festive_gl.js', 'festive.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
const toasts = [];
App.toast = (msg) => { toasts.push(msg); };
App.festive.paint();
const queued = [...rafQueue.values()].map((fn) => fn.name);

// Цветомузыка: яркость в границах и каждый узор действительно меняет лампочки
const n = 18;
let lo = 1;
let hi = 0;
let flat = 0;
const total = App.festive._patterns * App.festive._beatSec;
for (let p = 0; p < App.festive._patterns / 8; p++) {
  let min = 1;
  let max = 0;
  for (let k = 0; k < 80; k++) {
    const t = (p * 8 + (k / 80) * 8) * App.festive._beatSec;
    for (let i = 0; i < n; i++) {
      const v = App.festive._showLevel(i, n, t);
      min = Math.min(min, v);
      max = Math.max(max, v);
    }
  }
  lo = Math.min(lo, min);
  hi = Math.max(hi, max);
  if (max - min < 0.3) flat++;
}
const tunes = App.festive._tunes.map((tune) => ({
  name: tune.name,
  sec: tune.notes.reduce((sum, nt) => sum + nt[1] * tune.beat, 0),
  ok: tune.notes.every((nt) => nt[0] >= 60 && nt[0] <= 96 && nt[1] > 0),
}));

App.festive.toggleTune();
const playing = App.festive.tunePlaying();
App.festive.toggleTune();
const stopped = !App.festive.tunePlaying();
const front = nodes['festive-front'].innerHTML;

document.hidden = true;
App.festive.syncCanvas();
process.stdout.write(JSON.stringify({
  mode: document.documentElement.getAttribute('data-festive'),
  queued, lo, hi, flat, total, beat: App.festive._beatSec, tunes, playing, stopped, toasts,
  frontFlakes: (front.match(/<i /g) || []).length, frontCrystals: front.includes('class="c"'),
  hasPulse: typeof App.festiveGL.pulse === 'function',
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_festive_moves_under_reduced_motion_and_plays_colour_music():
    """Украшения двигаются и при системном «меньше движения»: ими управляет только кнопка в программе."""
    res = subprocess.run(["node", "-e", _FESTIVE_MOTION_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["mode"] == "on"
    # Небо и гирлянда запустили свои кадры, хотя matchMedia отвечает «reduce»
    assert "garlandFrame" in out["queued"] and "frame" in out["queued"]
    assert 8 <= out["frontFlakes"] <= 26 and out["frontCrystals"] is True
    # Узоры: яркость 0…1, ни один не стоит на месте, шаг не чаще трёх раз в секунду (без резких вспышек)
    assert 0 <= out["lo"] < 0.2 and 0.95 <= out["hi"] <= 1 and out["flat"] == 0
    assert out["beat"] >= 0.34 and out["total"] > 30
    # Мелодии: ноты в верхнем регистре колокольчиков, длина 6–14 секунд
    assert len(out["tunes"]) == 3 and all(t["ok"] and 6 <= t["sec"] <= 14 for t in out["tunes"])
    # Без звука (в тестовой среде нет AudioContext) огни играют мелодию молча; второе нажатие останавливает
    assert out["playing"] is True and out["stopped"] is True
    assert len(out["toasts"]) == 1 and "Цветомузыка без звука" in out["toasts"][0]
    assert out["hasPulse"] is True
    js = (ASSETS / "static" / "js" / "festive.js").read_text(encoding="utf-8")
    assert "prefers-reduced-motion" not in js

    # Общее правило «меньше движения» гасит анимации через !important: праздничные должны его перебивать
    css = (ASSETS / "static" / "app.css").read_text(encoding="utf-8")
    block = css[css.index("Новогоднее оформление"):css.index("Донаты и «Поддержать» в сезон")]
    rules = re.sub(r"@keyframes[^{]+\{(?:[^{}]*\{[^{}]*\})*\s*\}", "", block)
    checked = 0
    for _sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", rules):
        for decl in body.split(";"):
            if decl.strip().startswith("animation"):
                checked += 1
                assert "!important" in decl, decl
    assert checked >= 20
    # Снег поверх страницы не ловит мышь и лежит ниже просмотра фото (z-index 1020 и выше)
    front = re.search(r"\.festive-front\{([^}]*)\}", block).group(1)
    assert "pointer-events:none" in front and int(re.search(r"z-index:(\d+)", front).group(1)) < 1000


_SETTINGS_NAV_HARNESS = r"""
const path = require('path');
global.window = globalThis;
const winListeners = {};
global.addEventListener = (t, fn) => { (winListeners[t] = winListeners[t] || []).push(fn); };
global.removeEventListener = (t, fn) => {
  if (!winListeners[t]) return;
  winListeners[t] = winListeners[t].filter((f) => f !== fn);
};
global.innerHeight = 900;
global.scrollY = 0;
const scrolledTo = [];
const scrolledIntoView = [];
global.scrollTo = (opts) => { scrolledTo.push(opts); };
global.location = { search: '', hash: '#/settings', pathname: '/' };

const nodes = {};
const navButtons = [];
const cards = {};
function mkEl(id, extra = {}) {
  const cls = new Set();
  const listeners = {};
  const attrs = {};
  const el = {
    id: id || '', innerHTML: '', textContent: '', value: '', disabled: false, checked: false,
    dataset: {}, style: {}, scrollHeight: 0,
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    removeEventListener() {},
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    querySelector(sel) {
      if (sel === '.card') return (cards[id] = cards[id] || mkEl(id + '-card'));
      return mkEl(id + ':' + sel);
    },
    querySelectorAll() { return []; },
    scrollIntoView(opts) { scrolledIntoView.push({ id, opts }); },
    classList: {
      add(...xs) { xs.forEach((c) => cls.add(c)); },
      remove(...xs) { xs.forEach((c) => cls.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (cls.has(c)) cls.delete(c); else cls.add(c); } else if (f) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
    ...extra,
  };
  if (id) nodes[id] = el;
  return el;
}

const rootDocEl = mkEl('html', { scrollHeight: 2000 });
global.document = Object.assign(mkEl('doc'), {
  documentElement: rootDocEl,
  body: mkEl('body'),
  activeElement: null,
  createElement: (tag) => mkEl(tag),
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl(id)),
  querySelector: () => null,
  querySelectorAll: (sel) => (sel === '#set-nav button' ? navButtons : []),
});
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });

let ioCb = null;
const observedIds = [];
global.IntersectionObserver = class {
  constructor(cb) { ioCb = cb; }
  observe(el) { if (el && el.id) observedIds.push(el.id); }
  disconnect() {}
};

for (const f of ['core.js', 'shared.js', 'components.js', 'screens/settings.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
const RealDate = Date;
let fakeNow = 1000000;
Date.now = () => fakeNow;

const tick = () => new Promise((r) => setTimeout(r, 15));

(async () => {
  try {
    App.state.route = 'settings';
    const screen = mkEl('screen-settings');
    App.screens.settings.mount(screen);
    for (const [id, active] of [['set-sec-access', true], ['set-sec-what', false], ['set-sec-extra', false], ['set-sec-danger', false]]) {
      const btn = mkEl('nav-' + id, { dataset: { target: id } });
      if (active) btn.classList.add('active');
      navButtons.push(btn);
      mkEl(id);
    }
    App.screens.settings.show();
    await tick();

    // 1. Вьюпорт на «Дополнительно»
    ioCb([{ target: nodes['set-sec-extra'], isIntersecting: true }]);
    const activeAfterExtra = navButtons.find((b) => b.classList.contains('active')).dataset.target;

    // 2. Нажатие на «Если что-то не так» (последний короткий раздел)
    const dangerBtn = navButtons.find((b) => b.dataset.target === 'set-sec-danger');
    App.actions['settings-jump'](dangerBtn);
    const activeAfterJump = navButtons.filter((b) => b.classList.contains('active')).map((b) => b.dataset.target);
    const dangerHiOnJump = cards['set-sec-danger'].classList.contains('jump-hi');

    // 3. Во время блокировки (через 200 мс) IntersectionObserver от соседа не сбрасывает выбор
    fakeNow += 200;
    ioCb([{ target: nodes['set-sec-extra'], isIntersecting: true }]);
    const activeDuringLock = navButtons.filter((b) => b.classList.contains('active')).map((b) => b.dataset.target);

    // 4. После снятия блокировки прокрутка до низа держит активным последний раздел,
    //    а прокрутка вверх возвращает «Дополнительно» из visibleSections
    fakeNow += 800;
    global.scrollY = 1100;
    for (const fn of (winListeners.scroll || [])) fn();
    const activeAtBottom = navButtons.filter((b) => b.classList.contains('active')).map((b) => b.dataset.target);

    global.scrollY = 600;
    for (const fn of (winListeners.scroll || [])) fn();
    const activeAfterScrollUp = navButtons.filter((b) => b.classList.contains('active')).map((b) => b.dataset.target);

    // 5. hide() снимает слушатель scroll и гасит подсветку карточки
    App.screens.settings.hide();
    const scrollListenersLeft = (winListeners.scroll || []).length;
    const dangerHiAfterHide = cards['set-sec-danger'].classList.contains('jump-hi');

    process.stdout.write(JSON.stringify({
      observedIds,
      activeAfterExtra,
      scrolledTo,
      scrolledIntoView,
      activeAfterJump,
      dangerHiOnJump,
      activeDuringLock,
      activeAtBottom,
      activeAfterScrollUp,
      scrollListenersLeft,
      dangerHiAfterHide,
    }));
  } finally {
    Date.now = RealDate.now;
  }
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_settings_nav_jump_and_bottom_section_activation():
    res = subprocess.run(["node", "-e", _SETTINGS_NAV_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["observedIds"] == ["set-sec-access", "set-sec-what", "set-sec-extra", "set-sec-danger"]
    assert out["activeAfterExtra"] == "set-sec-extra"
    assert out["activeAfterJump"] == ["set-sec-danger"]
    assert out["dangerHiOnJump"] is True
    assert out["scrolledTo"] == [{"top": 1100, "behavior": "smooth"}]
    assert out["scrolledIntoView"] == []
    assert out["activeDuringLock"] == ["set-sec-danger"]
    assert out["activeAtBottom"] == ["set-sec-danger"]
    assert out["activeAfterScrollUp"] == ["set-sec-extra"]
    assert out["scrollListenersLeft"] == 0
    assert out["dangerHiAfterHide"] is False

_FESTIVE_WIDE_HARNESS = r"""
const path = require('path');
global.window = globalThis;
const winListeners = {};
const docListeners = {};
global.addEventListener = (t, fn) => { (winListeners[t] = winListeners[t] || []).push(fn); };
global.removeEventListener = () => {};
global.location = { search: '?festive=1', hash: '#/home', pathname: '/' };
const nodes = {};
// Монитор 2560 px: меню 272 px, полоса гирлянды 2288 px, колонка с содержимым 1180 px посередине
let hostRect = { left: 272, top: 0, bottom: 90, width: 2288, height: 90 };
let mainRect = { left: 826, top: 0, width: 1180, height: 2000 };
const mkEl = (id) => {
  const cls = new Set();
  const attrs = {};
  return {
    id: id || '', innerHTML: '', textContent: '', className: '', dataset: {}, style: {},
    addEventListener() {}, removeEventListener() {},
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    querySelector: () => null, querySelectorAll: () => [],
    getBoundingClientRect: () => {
      if (id === 'garland' || id === 'garland-svg') return hostRect;
      if (id === 'festive-scene') return { left: hostRect.left, top: 1800, width: hostRect.width, height: 206 };
      return { left: 0, top: 0, width: 560, height: 340 };
    },
    classList: {
      add(...xs) { xs.forEach((c) => cls.add(c)); },
      remove(...xs) { xs.forEach((c) => cls.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (cls.has(c)) cls.delete(c); else cls.add(c); } else if (f) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
  };
};
const snowCtx = {
  clearRect() {}, fillRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, arc() {},
  stroke() {}, fill() {}, save() {}, restore() {}, translate() {}, rotate() {}, drawImage() {},
  setTransform() {}, createRadialGradient: () => ({ addColorStop() {} }),
};
nodes['festive-canvas'] = Object.assign(mkEl('festive-canvas'), { width: 0, height: 0, getContext: () => snowCtx });
// Шары на нитях: скрипту нужны их элементы, чтобы качать
const ornEls = Array.from({ length: 12 }, (_, i) => mkEl('orn' + i));
nodes['garland-drops'] = Object.assign(mkEl('garland-drops'), { querySelectorAll: () => ornEls });
const mainEl = Object.assign(mkEl('main'), { getBoundingClientRect: () => mainRect });
global.document = Object.assign(mkEl('doc'), {
  hidden: false, documentElement: mkEl('html'), body: mkEl('body'),
  createElement: (tag) => Object.assign(mkEl(tag), { width: 0, height: 0, getContext: () => snowCtx }),
  querySelectorAll: () => [], querySelector: (sel) => (sel === '.main' ? mainEl : null),
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl(id)),
  addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
  removeEventListener: () => {},
});
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
const rafQueue = new Map();
let rafId = 1;
global.requestAnimationFrame = (fn) => { rafQueue.set(rafId, fn); return rafId++; };
global.cancelAnimationFrame = (id) => { rafQueue.delete(id); };
global.innerWidth = 2560;
global.innerHeight = 1300;

for (const f of ['core.js', 'shared.js', 'components.js', 'flag.js', 'festive_gl.js', 'festive.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
App.toast = () => {};
const queuedNames = () => [...rafQueue.values()].map((fn) => fn.name);
const snapshot = () => {
  const svg = nodes['garland-svg'].innerHTML;
  const decor = nodes['garland-drops'].innerHTML;
  const items = [...decor.matchAll(/class="(gd|go)"[^>]*?style="left:([\d.]+)px/g)].map((m) => ({ kind: m[1], x: Number(m[2]) }));
  const scene = nodes['festive-scene'].innerHTML;
  return {
    viewBox: nodes['garland-svg'].getAttribute('viewBox'),
    bulbs: (svg.match(/class="garland-glass"/g) || []).length,
    hooks: (svg.match(/class="garland-hook"/g) || []).length,
    drops: items.filter((d) => d.kind === 'gd').length,
    orns: items.filter((d) => d.kind === 'go').length,
    xs: items.map((d) => d.x),
    sceneViewBox: (scene.match(/viewBox="([^"]+)"/) || [])[1],
    sceneLights: (scene.match(/class="fx-l /g) || []).length,
  };
};

App.festive.paint();
const wide = snapshot();
const before = queuedNames();

// Окно потеряло фокус (щелчок по другому окну или второму монитору): снег и гирлянда идут дальше
for (const fn of (winListeners.blur || [])) fn();
App.festive.syncCanvas();
const afterBlur = queuedNames();

// Щелчок по шару в боковом поле: шар качается
for (const fn of (docListeners.click || [])) {
  fn({ clientX: 300, clientY: 200, target: { closest: (sel) => (sel === '[data-g-orn]' ? { getAttribute: () => '0' } : null) } });
}
let ts = 1000;
for (let k = 0; k < 6; k++) {
  ts += 33;
  for (const [id, fn] of [...rafQueue.entries()]) {
    if (fn.name === 'garlandFrame') { rafQueue.delete(id); fn(ts); }
  }
}
const ornTurn = ornEls[0].style.transform || '';

// Обычный экран 1440 px: колонка занимает всю полосу — боковых украшений нет
hostRect = { left: 272, top: 0, bottom: 90, width: 1168, height: 90 };
mainRect = { left: 272, top: 0, width: 1168, height: 2000 };
global.innerWidth = 1440;
global.innerHeight = 900;
App.festive.syncCanvas();
const narrow = snapshot();
const geom = App.festive._garlandGeometry(960, 90);

document.hidden = true;
App.festive.syncCanvas();
process.stdout.write(JSON.stringify({
  wide, narrow, before, afterBlur, ornTurn,
  lastBulb: Math.max(...geom.bulbs.map((b) => b.x)), plainDrops: geom.drops.length + geom.orns.length,
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_festive_spans_wide_screens_and_keeps_moving_without_focus():
    """2K-монитор: гирлянда и опушка на всю ширину правее меню, украшения в боковых полях, снег без паузы."""
    res = subprocess.run(["node", "-e", _FESTIVE_WIDE_HARNESS], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    wide, narrow = out["wide"], out["narrow"]
    # Гирлянда во всю полосу 2288 px: лампочек вдвое больше, чем над колонкой, крючки через каждые ~290 px
    assert wide["viewBox"] == "0 0 2288 90" and wide["bulbs"] >= 36 and wide["hooks"] == 9
    # В каждом поле по 554 px висят нити с огоньками и шары, и ни одно украшение не заходит на колонку
    assert wide["drops"] >= 8 and wide["orns"] >= 4
    assert all(x < 554 - 30 or x > 2288 - 554 + 30 for x in wide["xs"]), wide["xs"]
    assert any(x < 554 for x in wide["xs"]) and any(x > 1734 for x in wide["xs"])
    # Справа в углу кнопка звука: под ней ничего не висит
    assert max(wide["xs"]) < 2288 - 44
    # Опушка построена под ту же ширину: ельник повторяется, по краям две большие ели с огоньками
    assert wide["sceneViewBox"] == "0 0 2288 150" and wide["sceneLights"] >= 40
    # Потеря фокуса не останавливает ни небо, ни гирлянду (раньше снег замирал)
    assert "garlandFrame" in out["before"] and "frame" in out["before"]
    assert "garlandFrame" in out["afterBlur"] and "frame" in out["afterBlur"]
    assert re.match(r"rotate\(-?\d+\.\d+deg\)", out["ornTurn"]) and out["ornTurn"] != "rotate(0.00deg)"
    # На обычном экране полей нет: только гирлянда
    assert narrow["viewBox"] == "0 0 1168 90" and narrow["drops"] == 0 and narrow["orns"] == 0
    assert narrow["sceneViewBox"] == "0 0 1168 150"
    assert out["plainDrops"] == 0 and out["lastBulb"] <= 960 - 60

    js = (ASSETS / "static" / "js" / "festive.js").read_text(encoding="utf-8")
    assert "gBlurred" not in js
    html = (ASSETS / "app.html").read_text(encoding="utf-8")
    # Полоса гирлянды — отдельный блок перед колонкой: её ширина не зависит от ширины содержимого
    assert html.index('class="garland-band"') < html.index('id="garland"') < html.index('<main class="main">')
    assert 'id="garland-drops"' in html and html.index('id="garland-sound"') < html.index('<main class="main">')
    css = (ASSETS / "static" / "app.css").read_text(encoding="utf-8")
    block = css[css.index("Новогоднее оформление"):]
    band = re.search(r'data-festive="on"\] \.garland-band\{([^}]*)\}', block).group(1)
    assert "grid-column:2" in band and "grid-row:1" in band
    # Фон под колонкой приглушён отдельным слоем под содержимым, а не затемнением всего неба
    scrim = re.search(r'data-festive="on"\] \.main::before\{([^}]*)\}', block).group(1)
    assert "var(--fx-scrim)" in scrim and "z-index:-1" in scrim and "pointer-events:none" in scrim
    assert block.count("--fx-scrim:") == 2
    # Широкие слои не дают горизонтальной прокрутки
    assert re.search(r'data-festive="on"\] \.app,[^{]*\{overflow-x:clip\}', block)
    scene = re.search(r'\.festive-scene\{\s*margin-top:auto;([^}]*)\}', block).group(1)
    assert "100vw" in scene


_ROUTE_TRANSITIONS_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.removeEventListener = () => {};
global.scrollTo = () => {};
global.location = { search: '', hash: '#/home', pathname: '/' };

const nodes = {};
const tabLinks = [];
const screenEls = [];
let prependedPill = null;

function mkEl(id, extra = {}) {
  const cls = new Set();
  const attrs = {};
  const el = {
    id: id || '', innerHTML: '', textContent: '', value: '', disabled: false,
    className: '', dataset: {}, style: {}, offsetHeight: 0, offsetTop: 0,
    addEventListener() {}, removeEventListener() {},
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    querySelector(sel) {
      if (id === 'tabs' && sel === '.nav-pill') return prependedPill;
      return null;
    },
    querySelectorAll() { return []; },
    prepend(child) { prependedPill = child; },
    classList: {
      add(...xs) { xs.forEach((c) => cls.add(c)); },
      remove(...xs) { xs.forEach((c) => cls.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (cls.has(c)) cls.delete(c); else cls.add(c); } else if (f) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
    ...extra,
  };
  if (id) nodes[id] = el;
  return el;
}

const tabsNav = mkEl('tabs');
const routes = ['home', 'upload', 'people', 'settings', 'links', 'sort', 'help', 'support'];
routes.forEach((r, idx) => {
  const a = mkEl('tab-' + r, { dataset: { route: r }, offsetHeight: 36, offsetTop: idx * 38 });
  tabLinks.push(a);
});
for (const r of [...routes, 'details', 'setup']) {
  const s = mkEl('screen-' + r);
  screenEls.push(s);
}
for (let i = 1; i <= 4; i++) {
  mkEl('ppl-panel-' + i);
  mkEl('ppl-tab-' + i);
}

let rafCbs = [];
global.requestAnimationFrame = (fn) => { rafCbs.push(fn); return rafCbs.length; };
global.cancelAnimationFrame = () => {};

global.document = Object.assign(mkEl('doc'), {
  documentElement: mkEl('html'),
  body: mkEl('body'),
  createElement: (tag) => mkEl('dyn-' + tag),
  getElementById: (id) => nodes[id] || null,
  querySelector: (sel) => (sel === '#tabs a.active' ? tabLinks.find((a) => a.classList.contains('active')) || null : null),
  querySelectorAll: (sel) => {
    if (sel === '#tabs a') return tabLinks;
    if (sel === '.screen') return screenEls;
    return [];
  },
});
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });

for (const f of ['core.js', 'screens/people/state.js']) {
  require(path.join(process.env.JS_DIR, f));
}
const App = window.App;
for (const r of [...routes, 'details', 'setup']) {
  App.screens[r] = { mount() {}, show() {}, hide() {}, update() {} };
}

(async () => {
  // 1. Первичная отрисовка: без анимации экрана, но pill создан и поставлен на home
  App.route();
  const firstHomeEnter = nodes['screen-home'].classList.contains('screen-enter');
  const navHasPill = tabsNav.classList.contains('has-pill');
  const pillCreated = !!prependedPill;
  const pillInitTransform = prependedPill.style.transform;
  const pillInitHeight = prependedPill.style.height;
  const pillNoAnimInit = prependedPill.classList.contains('no-anim');
  while (rafCbs.length) rafCbs.shift()();
  const pillNoAnimAfterRaf = prependedPill.classList.contains('no-anim');

  // 2. Переход вниз (#/home -> #/settings)
  location.hash = '#/settings';
  App.route();
  const settingsEnter = nodes['screen-settings'].classList.contains('screen-enter');
  const settingsDir = nodes['screen-settings'].dataset.enter;
  const pillSettingsTransform = prependedPill.style.transform;
  const pillHasNoAnimOnMove = prependedPill.classList.contains('no-anim');

  // 3. Переход вверх (#/settings -> #/upload)
  location.hash = '#/upload';
  App.route();
  const uploadDir = nodes['screen-upload'].dataset.enter;

  // 4. Вглубь в детали (#/upload -> #/details/disk) и возврат (#/details/disk -> #/home)
  location.hash = '#/details/disk';
  App.route();
  const detailsDir = nodes['screen-details'].dataset.enter;
  location.hash = '#/home';
  App.route();
  const backHomeDir = nodes['screen-home'].dataset.enter;

  // 5. После окончания анимации (380 мс) screen-enter снимается, чтобы не оставлять transform
  await new Promise((r) => setTimeout(r, 390));
  const homeEnterCleared = !nodes['screen-home'].classList.contains('screen-enter') && !nodes['screen-home'].dataset.enter;

  // 6. Переключение шагов в «По людям»: вперёд и назад + автоснятие через 340 мс
  App.People.setActiveStep(2);
  const step2Enter = nodes['ppl-panel-2'].classList.contains('pane-enter');
  const step2Dir = nodes['ppl-panel-2'].dataset.enter;
  App.People.setActiveStep(1);
  const step1Enter = nodes['ppl-panel-1'].classList.contains('pane-enter');
  const step1Dir = nodes['ppl-panel-1'].dataset.enter;
  await new Promise((r) => setTimeout(r, 350));
  const step1Cleared = !nodes['ppl-panel-1'].classList.contains('pane-enter') && !nodes['ppl-panel-1'].dataset.enter;

  process.stdout.write(JSON.stringify({
    firstHomeEnter, navHasPill, pillCreated, pillInitTransform, pillInitHeight,
    pillNoAnimInit, pillNoAnimAfterRaf,
    settingsEnter, settingsDir, pillSettingsTransform, pillHasNoAnimOnMove,
    uploadDir, detailsDir, backHomeDir, homeEnterCleared,
    step2Enter, step2Dir, step1Enter, step1Dir, step1Cleared,
  }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_route_transitions_and_nav_pill():
    res = subprocess.run(["node", "-e", _ROUTE_TRANSITIONS_HARNESS], capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["firstHomeEnter"] is False
    assert out["navHasPill"] is True and out["pillCreated"] is True
    assert out["pillInitTransform"] == "translate3d(0,0px,0)" and out["pillInitHeight"] == "36px"
    assert out["pillNoAnimInit"] is True and out["pillNoAnimAfterRaf"] is False
    assert out["settingsEnter"] is True and out["settingsDir"] == "down"
    assert out["pillSettingsTransform"] == "translate3d(0,114px,0)" and out["pillHasNoAnimOnMove"] is False
    assert out["uploadDir"] == "up"
    assert out["detailsDir"] == "in"
    assert out["backHomeDir"] == "back"
    assert out["homeEnterCleared"] is True
    assert out["step2Enter"] is True and out["step2Dir"] == "in"
    assert out["step1Enter"] is True and out["step1Dir"] == "back"
    assert out["step1Cleared"] is True


def test_screen_switch_fades_under_reduced_motion():
    """При системном «меньше движения» смена экрана не пропадает: экран проявляется, но не сдвигается."""
    css = (ASSETS / "static" / "app.css").read_text(encoding="utf-8")
    block = re.search(r"@media \(prefers-reduced-motion:reduce\)\{(.*?)\n\}", css, re.S).group(1)
    # Общее правило на месте: всё остальное по-прежнему стоит
    assert "*,*::before,*::after{animation:none !important;transition:none !important}" in block
    screen = re.search(r"\.screen\.screen-enter,\.pane-enter\{([^}]*)\}", block).group(1)
    blocks = re.search(r"\.screen\.screen-enter>\*\{([^}]*)\}", block).group(1)
    for rule in (screen, blocks):
        # !important перебивает общее правило, а кадры fade меняют только прозрачность
        assert rule.startswith("animation:fade ") and rule.endswith("!important")
    assert re.search(r"@keyframes fade\{from\{opacity:0\}\}", css)
    assert "transform" not in block
    # Каскад блоков заканчивается раньше, чем core.js снимает класс screen-enter: иначе блок мигнул бы
    length = float(re.search(r"animation:fade (\.\d+)s", blocks).group(1))
    delays = [float(d) for d in re.findall(r"animation-delay:(\.\d+)s !important", block)]
    core = (ASSETS / "static" / "js" / "core.js").read_text(encoding="utf-8")
    hold = int(re.search(r"delete el\.dataset\.enter;\s*\}, (\d+)\);", core).group(1))
    assert len(delays) == 3 and (max(delays) + length) * 1000 < hold


_REGRESSIONS_360_HARNESS = r"""
const path = require('path');
const fs = require('fs');
const vm = require('vm');
global.window = globalThis;
global.location = { hash: '#/links', search: '' };
global.sessionStorage = { getItem: () => '', setItem() {} };
global.localStorage = { getItem: () => null, setItem() {} };

const nodes = {};
function mkEl(id, extra = {}) {
  const cls = new Set();
  const children = [];
  const el = {
    id, value: '', disabled: false, innerHTML: '', textContent: '', href: '',
    dataset: {}, style: { setProperty() {}, removeProperty() {} },
    children,
    setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
    addEventListener() {}, removeEventListener() {},
    focus() {}, scrollIntoView() {},
    prepend() {}, appendChild(c) { children.push(c); return c; },
    insertBefore(c, ref) { if (!children.includes(c)) children.push(c); return c; },
    remove() {},
    querySelector(sel) { return null; },
    querySelectorAll(sel) {
      if (id === 'links-list' || id === 'links-actions' || id === 'links-problem' || id === 'links-where') {
        if (sel === 'button') return extra._buttons || [];
      }
      return [];
    },
    classList: {
      add(...xs) { xs.forEach((c) => cls.add(c)); },
      remove(...xs) { xs.forEach((c) => cls.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (cls.has(c)) cls.delete(c); else cls.add(c); } else if (f) cls.add(c); else cls.delete(c); },
      contains(c) { return cls.has(c); },
    },
    ...extra,
  };
  if (id) nodes[id] = el;
  return el;
}

const linksCopyBtn = mkEl('links-copy', { dataset: { action: 'copy-path' } });
const linksOpenBtn = mkEl('links-where-open', { dataset: { action: 'links-open' } });
mkEl('links-where', { _buttons: [linksOpenBtn, linksCopyBtn] });
mkEl('links-actions', { _buttons: [] });
mkEl('links-list', { _buttons: [] });
mkEl('links-problem', { _buttons: [] });
mkEl('links-form');
mkEl('links-url');
mkEl('links-add-btn');
mkEl('links-empty');
mkEl('links-beat');
mkEl('links-whisper');
mkEl('links-folder');
mkEl('links-files-q');
mkEl('links-files-card');
mkEl('setup-stepper');
mkEl('setup-step');
mkEl('sort-path');
mkEl('sort-report-btn');
mkEl('sort-apply-btn');
mkEl('sort-stop-btn');
mkEl('sort-note');
mkEl('sort-out-card');
mkEl('sort-out-title');
mkEl('sort-out');

global.document = Object.assign(mkEl('doc'), {
  documentElement: mkEl('html'),
  body: mkEl('body'),
  createElement: (tag) => mkEl('dyn-' + tag),
  getElementById: (id) => nodes[id] || null,
  querySelector: () => null,
  querySelectorAll: () => [],
});
global.window.addEventListener = () => {};
global.window.removeEventListener = () => {};
global.matchMedia = () => ({ matches: false, addEventListener() {} });

window.App = {
  state: { route: 'links', params: {}, status: null, offline: false },
  screens: {},
  actions: {},
  icon: (n) => `<i-${n}/>`,
  esc: (s) => String(s == null ? '' : s),
  byId: (id) => nodes[id] || null,
  text: (el, t) => { if (el) el.textContent = String(t == null ? '' : t); },
  html: (el, h) => { if (el) el.innerHTML = String(h == null ? '' : h); },
  heartbeatHtml: () => '',
  quietWhisper: () => '',
  toast() {},
  confirm: async () => true,
  run: async (btn, fn) => await fn(),
  api: { get: async () => ({ ok: true, data: {} }), post: async () => ({ ok: true, data: {} }) },
  action(name, fn) { this.actions[name] = fn; },
  fmt: { num: (n) => String(n), bytes: (n) => String(n), files: (n) => String(n), filesOf: (n) => String(n), plural: (n, a) => a, hhmm: () => '12:00' },
  FileTable: { bindSearch: () => ({ cancel: () => {} }), syncExports() {} },
  Access: { mount() {}, update() {} },
};

require(path.join(process.env.JS_DIR, 'screens/links.js'));
require(path.join(process.env.JS_DIR, 'screens/setup.js'));
require(path.join(process.env.JS_DIR, 'screens/sort.js'));

// 1. links.js offline disable/restore + copy-path kept enabled
App.screens.links.mount(mkEl('screen-links'));
App.state.offline = true;
App.screens.links.update({ links: { items: [], state: 'idle', folder: 'D:\\dl' }, rescue: {} });
const addDisOffline = nodes['links-add-btn'].disabled;
const openDisOffline = linksOpenBtn.disabled;
const copyDisOffline = linksCopyBtn.disabled;
App.state.offline = false;
App.screens.links.update({ links: { items: [], state: 'idle', folder: 'D:\\dl' }, rescue: {} });
const addDisRestored = nodes['links-add-btn'].disabled;
const openDisRestored = linksOpenBtn.disabled;

// 2. setup.js step 3 omits skip when token missing
App.state.route = 'setup';
App.state.status = { token: { ok: false }, config: { download_dir_set: true }, cookies: { ok: false } };
App.screens.setup.mount(mkEl('screen-setup'));
App.screens.setup.show();
const setupStep = nodes['setup-step'];
const setupHasSkipWithoutToken = setupStep.innerHTML.includes('Пропустить — качать только Диск');
App.state.status = { token: { ok: true }, config: { download_dir_set: true }, cookies: { ok: false } };
App.screens.setup.show();
const setupHasSkipWithToken = setupStep.innerHTML.includes('Пропустить — качать только Диск');

// 3. sort.js clears stale lastSummary if move run stopped without organize_result
App.state.route = 'sort';
App.screens.sort.mount(mkEl('screen-sort'));
nodes['sort-path'].value = 'D:\\Archive';
App.screens.sort.update({
  config: { download_dir: 'D:\\Archive' },
  pipeline: { running: false },
  tasks: {
    organize: {
      running: false,
      started_at: 100,
      last_summary: 'organize_summary | ' + JSON.stringify({ root: 'D:\\Archive', total: 5, duplicates: 0, folders: 1, shelves: {} }),
      log_tail: [],
    },
  },
});
const canApplyBeforeStop = !nodes['sort-apply-btn'].disabled;
App.screens.sort.update({
  config: { download_dir: 'D:\\Archive' },
  pipeline: { running: false },
  tasks: {
    organize: {
      running: false,
      was_stopped: true,
      started_at: 200,
      last_summary: 'organize_summary | ' + JSON.stringify({ action: 'move', root: 'D:\\Archive', total: 5, duplicates: 0, folders: 1, shelves: {} }),
      log_tail: [],
    },
  },
});
const canApplyAfterStoppedMove = !nodes['sort-apply-btn'].disabled;
const sortNoteAfterStoppedMove = nodes['sort-note'].textContent;

// 4. year_summary.js wrapText fills line 2 before truncating with …
const ysSrc = fs.readFileSync(path.join(process.env.JS_DIR, 'year_summary.js'), 'utf8');
const mWrap = ysSrc.match(/function wrapText\([\s\S]*?\n  \}/);
const wrapCtx = {};
vm.runInNewContext(mWrap[0] + '\nthis.wrapText = wrapText;', wrapCtx);
const drawnLines = [];
const fakeCanvasCtx = {
  measureText: (s) => ({ width: s.length * 10 }),
  fillText: (line) => drawnLines.push(line),
};
wrapCtx.wrapText(fakeCanvasCtx, 'alpha beta gamma delta epsilon zeta', 0, 0, 120, 20, 2);

process.stdout.write(JSON.stringify({
  addDisOffline, openDisOffline, copyDisOffline, addDisRestored, openDisRestored,
  setupHasSkipWithoutToken, setupHasSkipWithToken,
  canApplyBeforeStop, canApplyAfterStoppedMove, sortNoteAfterStoppedMove,
  drawnLines,
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_regressions_360_links_setup_sort_and_wrap_text():
    res = subprocess.run(["node", "-e", _REGRESSIONS_360_HARNESS], capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["addDisOffline"] is True and out["openDisOffline"] is True and out["copyDisOffline"] is False
    assert out["addDisRestored"] is False and out["openDisRestored"] is False
    assert out["setupHasSkipWithoutToken"] is False and out["setupHasSkipWithToken"] is True
    assert out["canApplyBeforeStop"] is True
    assert out["canApplyAfterStoppedMove"] is False
    assert "Посмотреть, что получится" in out["sortNoteAfterStoppedMove"]
    assert len(out["drawnLines"]) == 2
    assert out["drawnLines"][0] == "alpha beta"
    assert out["drawnLines"][1].startswith("gamma delta") and out["drawnLines"][1].endswith("…")


_IGNORE_AND_SHORTCUT_HARNESS = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.removeEventListener = () => {};
global.location = { search: '', hash: '#/details/disk', pathname: '/' };
const nodes = {};
const mkEl = (id) => {
  const e = {
    id: id || '', innerHTML: '', textContent: '', value: '', className: '', disabled: false,
    dataset: {}, style: {},
    addEventListener() {}, setAttribute() {}, removeAttribute() {}, focus() {},
    querySelector: () => null, querySelectorAll: () => [],
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  };
  if (id) nodes[id] = e;
  return e;
};
global.document = Object.assign(mkEl('doc'), {
  documentElement: mkEl('html'), body: mkEl('body'), createElement: () => mkEl(''),
  querySelectorAll: () => [], querySelector: () => null,
  getElementById: (id) => (nodes[id] = nodes[id] || mkEl(id)),
});
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });

for (const f of ['core.js', 'shared.js', 'components.js', 'screens/details.js', 'screens/settings.js', 'screens/setup.js']) {
  require(path.join(process.env.JS_DIR, f));
}

const App = window.App;
const posts = [];
App.confirm = async () => true;
App.refresh = () => {};
App.api.post = async (url, body) => {
  posts.push({ url, body });
  return { ok: true, data: { ok: true, count: 1, msg: 'ok' } };
};

let fileListStatus = 'failed';
App.api.get = async (url) => {
  if (url.startsWith('/api/disk/failed')) {
    return {
      ok: true,
      data: {
        total: 1, failed: 1, gone: 1,
        reasons: { 'Файла больше нет на Диске': 1 },
        items: [{
          path: 'disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe',
          name: 'YandexDisk30Setup.exe',
          size: 1800000, state: 'failed', reason: 'Файла больше нет на Диске', preview: false, gone: true,
        }],
      },
    };
  }
  if (url.startsWith('/api/disk/files')) {
    const items = fileListStatus === 'excluded'
      ? [{
        path: 'disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe',
        name: 'YandexDisk30Setup.exe', dir: '/tools/DrWeb_04_024',
        size: 1800000, state: 'excluded', state_label: 'Забыт',
        reason: 'Забыт вами — программа его не качает', ignored: true, gone: false, preview: false, trashed: false,
      }]
      : [{
        path: 'disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe',
        name: 'YandexDisk30Setup.exe', dir: '/tools/DrWeb_04_024',
        size: 1800000, state: 'failed', state_label: 'Не скачался',
        reason: 'Файла больше нет на Диске', ignored: false, gone: true, preview: false, trashed: false,
      }];
    return {
      ok: true,
      data: {
        ok: true, source: 'disk', status: fileListStatus, total: 1, page: 1, pages: 1, limit: 100,
        counts: { all: 2, downloaded: 1, not_downloaded: 1, queued: 0, deferred: 0, failed: 1, excluded: 1, limited: 0 },
        items,
      },
    };
  }
  if (url.startsWith('/api/disk/folder_progress')) {
    return { ok: true, data: { ok: true, path: 'disk:/', folders: [], total: 0, complete: 0, empty: true } };
  }
  return { ok: true, data: {} };
};

const tick = () => new Promise((r) => setTimeout(r, 20));
(async () => {
  App.state.route = 'details';
  App.screens.details.mount(mkEl('screen-details'));
  App.screens.details.show({ source: 'disk' });
  await tick();
  const problemsHtml = nodes['det-problems'].innerHTML;
  const failedTableHtml = nodes['det-files-body'].innerHTML;

  await App.actions['ignore-file']({
    disabled: false,
    dataset: { source: 'disk', path: 'disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe', name: 'YandexDisk30Setup.exe', state: 'failed' },
  });
  await App.actions['ignore-bulk']({
    disabled: false,
    dataset: { source: 'disk', mode: 'gone', count: '1' },
  });

  fileListStatus = 'excluded';
  App.actions['files-filter']({ dataset: { status: 'excluded' } });
  await tick();
  const excludedTableHtml = nodes['det-files-body'].innerHTML;

  await App.actions['unignore-file']({
    disabled: false,
    dataset: { source: 'disk', path: 'disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe', name: 'YandexDisk30Setup.exe' },
  });

  const setRoot = mkEl('screen-settings');
  App.screens.settings.mount(setRoot);
  const settingsHtml = setRoot.innerHTML;

  App.state.status = { token: { ok: true }, config: { download_dir_set: true }, cookies: { ok: true } };
  App.screens.setup.mount(mkEl('screen-setup'));
  App.screens.setup.show();
  const setupDoneHtml = nodes['setup-step'].innerHTML;

  await App.actions['create-shortcut']({ disabled: false, dataset: {} });

  process.stdout.write(JSON.stringify({
    problemsHtml, failedTableHtml, excludedTableHtml, settingsHtml, setupDoneHtml, posts,
  }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_details_ignore_unignore_and_desktop_shortcut_ui():
    res = subprocess.run(["node", "-e", _IGNORE_AND_SHORTCUT_HARNESS], capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert 'data-action="ignore-file"' in out["problemsHtml"]
    assert "Забыть удалённый с Диска" in out["problemsHtml"]
    assert 'data-action="ignore-file"' in out["failedTableHtml"]
    assert ">забыт<" in out["excludedTableHtml"]
    assert 'data-action="unignore-file"' in out["excludedTableHtml"] and "Вернуть" in out["excludedTableHtml"]
    assert 'data-action="create-shortcut"' in out["settingsHtml"] and "Ярлык на рабочем столе" in out["settingsHtml"]
    assert 'data-action="update-check"' in out["settingsHtml"] and 'data-option="auto_update"' in out["settingsHtml"]
    assert 'data-action="create-shortcut"' in out["setupDoneHtml"]
    assert out["posts"] == [
        {"url": "/api/disk/ignore", "body": {"mode": "paths", "paths": ["disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe"]}},
        {"url": "/api/disk/ignore", "body": {"mode": "gone"}},
        {"url": "/api/disk/unignore", "body": {"paths": ["disk:/tools/DrWeb_04_024/YandexDisk30Setup.exe"]}},
        {"url": "/api/shortcut/desktop"},
    ]


def test_release_workflow_yaml_parses_and_checks_version():
    wf = (Path(webapp.paths.PROJECT) / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "APP_VERSION" in wf and "pyproject.toml" in wf and "gh release create" in wf
    assert "contents: write" in wf and "workflow_dispatch" in wf
