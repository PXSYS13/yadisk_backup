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
@pytest.mark.parametrize("path", JS_FILES, ids=lambda p: p.name)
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
for (const f of ['core.js', 'components.js', 'flag.js', 'screens/home.js']) require(path.join(process.env.JS_DIR, f));
window.App.screens.home.update(JSON.parse(require('fs').readFileSync(0, 'utf8')));
process.stdout.write(JSON.stringify({ stats: nodes['home-stats'].innerHTML, where: nodes['home-where'].innerHTML,
  space: nodes['home-space'].innerHTML, sources: nodes['home-sources'].innerHTML, actions: nodes['home-actions'].innerHTML }));
"""


def _render_home(status: dict) -> dict:
    res = subprocess.run(["node", "-e", _HOME_HARNESS], input=json.dumps(status), capture_output=True,
                         text=True, encoding="utf-8", env={**os.environ, "JS_DIR": str(ASSETS / "static" / "js")})
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")
def test_folder_size_says_more_when_not_fully_counted(monkeypatch):
    # Большую папку программа не успевает посчитать — «больше X», а не заниженная цифра без пометки
    monkeypatch.setenv("YADISK_DEMO", "1")
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    client = TestClient(webui.app, headers={"Host": "localhost:8000"})
    paused = client.get("/api/status?demo=stopped").json()
    assert paused["rescue"]["sources"]["disk"]["folder"]["size_partial"] is True
    html = _render_home(paused)
    assert "<small>больше</small> 31,0&nbsp;ГБ" in html["stats"]  # плитка «В папке»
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
for (const f of ['core.js', 'components.js']) require(path.join(process.env.JS_DIR, f));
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
for (const f of ['core.js', 'components.js', 'flag.js', 'screens/home.js', 'screens/support.js']) {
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
for (const f of ['core.js', 'components.js']) require(path.join(process.env.JS_DIR, f));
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
for (const f of ['core.js', 'components.js', 'screens/details.js']) require(path.join(process.env.JS_DIR, f));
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
for (const f of ['core.js', 'components.js', 'flag.js', 'screens/home.js', 'screens/help.js']) require(path.join(process.env.JS_DIR, f));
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
    assert 'href="https://github.com/PXSYS13/yadisk_backup/archive/refs/heads/main.zip"' in git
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
for (const f of ['core.js', 'components.js', 'screens/details.js']) require(path.join(process.env.JS_DIR, f));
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
    ui = "\n".join(p.read_text(encoding="utf-8") for p in JS_FILES if p.name != "help.js")
    reasons = (Path(webapp.paths.PROJECT) / "webapp" / "queue_db.py").read_text(encoding="utf-8")
    help_js = (ASSETS / "static" / "js" / "screens" / "help.js").read_text(encoding="utf-8")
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
for (const f of ['core.js', 'components.js', 'screens/details.js']) require(path.join(process.env.JS_DIR, f));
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
    assert out["wishesCount"] == 6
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
for (const f of ['core.js', 'components.js']) require(path.join(process.env.JS_DIR, f));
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
for (const f of ['core.js', 'components.js', 'flag.js', 'screens/home.js']) require(path.join(process.env.JS_DIR, f));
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
for (const f of ['core.js', 'components.js', 'flag.js', 'screens/support.js']) {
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
for (const f of ['core.js', 'festive.js', 'components.js']) require(path.join(process.env.JS_DIR, f));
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
    # Опушка — украшение: скрыта от экранных дикторов, со снеговиком и огоньками
    assert 'aria-hidden="true"' in out["scene"] and "fx-sm-wave" in out["scene"] and "fx-l " in out["scene"]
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
    assert "transition:all" not in block
