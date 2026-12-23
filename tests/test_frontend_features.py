"""Поведение интерфейса: меню на телефоне, общий прогресс, автоматическая проверка, выбор папки.

Скрипты выполняются в node с подменённой страницей: без браузера и без сети.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "webui_assets" / "static" / "js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")

# Страница-заглушка: элементы заводятся по id при первом обращении, запросы отвечают из ANSWERS
_PAGE = r"""
const path = require('path');
global.window = globalThis;
global.addEventListener = () => {};
global.scrollTo = () => {};
global.location = { search: '', hash: '', pathname: '/' };
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const listeners = {};
const el = (id = '') => {
  const classes = new Set();
  const node = { id, innerHTML: '', textContent: '', className: '', value: '', dataset: {}, style: {}, attrs: {},
    disabled: false, focused: 0,
    classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c),
      toggle: (c, on) => (on === undefined ? !classes.has(c) : on) ? (classes.add(c), true) : (classes.delete(c), false) },
    setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k]; }, removeAttribute(k) { delete this.attrs[k]; },
    addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, focus() { this.focused += 1; },
    querySelector: () => null, querySelectorAll: () => [], closest: () => null, scrollIntoView() {} };
  return node;
};
const nodes = {};
const byId = (id) => (nodes[id] = nodes[id] || el(id));
global.document = Object.assign(el(), { documentElement: el(), body: el(), createElement: () => el(),
  getElementById: byId, visibilityState: 'visible', activeElement: null, title: '',
  addEventListener: (t, fn) => { (listeners[t] = listeners[t] || new Set()).add(fn); },
  removeEventListener: (t, fn) => { (listeners[t] || new Set()).delete(fn); } });
const fire = (t, ev) => { for (const fn of [...(listeners[t] || [])]) fn(ev); };
global.localStorage = { getItem: () => null, setItem() {} };
global.matchMedia = () => ({ matches: false, addEventListener() {} });
global.CustomEvent = class { constructor(type, init) { this.type = type; Object.assign(this, init); } };
const asked = [];
global.fetch = async (url, opt = {}) => {
  asked.push([opt.method || 'GET', url, opt.body ? JSON.parse(opt.body) : null]);
  const a = (input.answers || {})[url] || { status: 200, data: {} };
  return { ok: a.status < 400, status: a.status, json: async () => a.data };
};
const load = (...names) => names.forEach((n) => require(path.join(process.env.JS_DIR, n)));
const done = (out) => { process.stdout.write(JSON.stringify(out)); process.exit(0); };
"""


def _js(body: str, **data) -> dict:
    res = subprocess.run(["node", "-e", _PAGE + body], input=json.dumps(data), capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "JS_DIR": str(JS)})
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_time_texts():
    out = _js(r"""
load('core.js', 'components.js');
const { fmt } = window.App;
const at = (days, h) => { const d = new Date(); d.setDate(d.getDate() + days); d.setHours(h, 5, 0, 0); return d.getTime() / 1000; };
const far = new Date(2026, 11, 3, 9, 0).getTime() / 1000;
done({
  day: [fmt.day(at(-1, 23)), fmt.day(at(0, 0)), fmt.day(at(0, 23)), fmt.day(at(1, 0)), fmt.day(0)],
  far: /^\d\d\.\d\d$/.test(fmt.day(at(5, 12))),
  duration: [30, 60, 3600, 5400, 86400, 90000, null].map(fmt.duration),
  nb: fmt.nb('Осталось 13 600 файлов, 15 мин. Файлы — в папке D:\\Мои 5 файлов'),
});
""")
    assert out["day"] == ["вчера", "сегодня", "сегодня", "завтра", ""] and out["far"]
    assert out["duration"] == ["меньше минуты", "1 мин", "1 ч", "1 ч 30 мин", "1 день", "1 день 1 ч", ""]
    # Путь в конце фразы не трогаем: его копируют
    assert out["nb"] == "Осталось 13\u00a0600\u00a0файлов, 15\u00a0мин. Файлы — в папке D:\\Мои 5 файлов"


def test_automatic_check_does_not_bother_people_for_nothing():
    """Проверка идёт несколько раз в день: уведомление — только о новых файлах и о нужном действии."""
    out = _js(r"""
load('core.js', 'components.js');
const run = (state, extra) => ({ state, started_at: 5, subline: 'строка', summary: { complete: true }, sources: {}, ...extra });
const moment = (cur) => { const m = window.App.notifyMoment(run('running', {}), cur, []); return m && [m.kind, m.title, m.sticky]; };
done({
  by_hand: moment(run('done', {})),
  nothing: moment(run('done', { auto: true, auto_new: 0 })),
  found: moment(run('done', { auto: true, auto_new: 1234 })),
  waiting: moment(run('waiting', { auto: true, auto_new: 3 })),
  action: moment(run('needs_action', { auto: true, action: { id: 'token', title: 'Нужен новый ключ', text: '' } })),
});
""")
    assert out["by_hand"] == ["done", "Готово: все файлы сохранены", True]
    assert out["nothing"] is None and out["waiting"] is None
    assert out["found"] == ["done", "Новые файлы сохранены: 1\u00a0234", False]
    assert out["action"] == ["action", "Нужен новый ключ", True]


def test_home_shows_how_fresh_the_copy_is():
    """Всё скачано: вместо пустых «Ждут Яндекса 0» и «В очереди 0» — когда проверяли и когда проверит снова."""
    out = _js(r"""
load('core.js', 'components.js', 'flag.js', 'screens/home.js');
const App = window.App;
const noon = (days) => { const d = new Date(); d.setDate(d.getDate() + days); d.setHours(12, 0, 0, 0); return d.getTime() / 1000; };
const src = { enabled: true, configured: true, state: 'done', files: { total: 5, selected: 5, done: 5 }, bytes: {}, folder: {}, listed_at: noon(0) };
const show = (r, autocheck) => {
  App.html(byId('home-stats'), '');
  App.screens.home.update({ rescue: { state: 'done', headline: 'x', subline: 'y', finished_at: 1, sources: { disk: src },
    summary: { complete: true, selected_files: 5, downloaded_files: 5 }, ...r }, autocheck, settings: {}, config: {} });
  return byId('home-stats').innerHTML.replace(/<[^>]+>/g, '|').replace(/[|\s]+/g, ' ').trim();
};
App.screens.home.mount(byId('screen-home'));
done({
  off: show({}, { hours: 0, next_at: null, note: '' }),
  link: /data-action="go-setting" data-target="set-autocheck"/.test(byId('home-stats').innerHTML),
  on: show({ auto: true, auto_new: 0 }, { hours: 12, next_at: noon(1), note: '' }),
  found: show({ auto: true, auto_new: 7 }, { hours: 12, next_at: noon(1), note: '' }),
  partial: show({ summary: { selected_files: 5, downloaded_files: 3, deferred_files: 2 } }, { hours: 0 }),
});
""")
    assert "Список проверен 12:00 сегодня Следующая проверка — включить автоматическую" in out["off"] and out["link"]
    assert "12:00 сегодня · новых нет Следующая проверка 12:00 завтра, автоматически" in out["on"]
    assert "сегодня · новых: 7" in out["found"]
    assert "Ждут Яндекса 2" in out["partial"] and "Следующая проверка" not in out["partial"]


_PICK = r"""
load('core.js', 'components.js');
const App = window.App;
const parts = { 'folder-input': el(), 'folder-result': el() };
const root = Object.assign(el(), { querySelector: (sel) => parts[/data-field="([^"]+)"/.exec(sel)[1]] });
const btn = Object.assign(el(), { closest: () => root });
const toasts = [];
App.toast = (text, kind) => toasts.push([kind, text]);
App.refresh = () => {};
App.actions['folder-pick'](btn);
setTimeout(() => done({ asked, toasts, value: parts['folder-input'].value, note: parts['folder-result'].textContent }), 60);
"""


@pytest.mark.parametrize(("answers", "expect"), [
    # Папку выбрали — она сразу проверена и сохранена
    ({"/api/config/pick_dir": {"status": 200, "data": {"ok": True, "picked": True, "path": "E:\\Яндекс Диск"}},
      "/api/config/download_dir": {"status": 200, "data": {"ok": True, "free_space": {}}}},
     {"asked": ["/api/config/pick_dir", "/api/config/download_dir"], "value": "E:\\Яндекс Диск",
      "toasts": [["ok", "Папка сохранена."]], "note": "Сохранено."}),
    # Окно закрыли без выбора — ничего не изменилось
    ({"/api/config/pick_dir": {"status": 200, "data": {"ok": True, "picked": False}}},
     {"asked": ["/api/config/pick_dir"], "value": "", "toasts": [], "note": ""}),
    # Окно не открылось — остаётся поле, куда путь вписывают руками
    ({"/api/config/pick_dir": {"status": 503, "data": {"detail": "впишите путь в поле вручную"}}},
     {"asked": ["/api/config/pick_dir"], "value": "", "toasts": [["err", "впишите путь в поле вручную"]], "note": ""}),
    # Папка не подошла — причина видна, а путь остался в поле: его можно поправить
    ({"/api/config/pick_dir": {"status": 200, "data": {"ok": True, "picked": True, "path": "C:\\Windows"}},
      "/api/config/download_dir": {"status": 400, "data": {"detail": "Системная папка запрещена"}}},
     {"asked": ["/api/config/pick_dir", "/api/config/download_dir"], "value": "C:\\Windows",
      "toasts": [["err", "Системная папка запрещена"]], "note": ""}),
])
def test_folder_picker_saves_the_chosen_folder(answers, expect):
    out = _js(_PICK, answers=answers)
    assert [url for _method, url, _body in out["asked"]] == expect["asked"]
    assert {k: out[k] for k in ("value", "toasts", "note")} == {k: expect[k] for k in ("value", "toasts", "note")}


def test_folder_form_never_disappears_in_the_setup_wizard():
    """Идёт скачивание по ссылке: в «Настройках» форму папки прячем, а в мастере она осталась бы спрятанной навсегда."""
    out = _js(r"""
load('core.js', 'components.js');
const App = window.App;
const s = { rescue: {}, pipeline: { running: false }, links: { running: true }, config: { download_dir: 'D:\\Бэкап', download_dir_set: false },
  free_space: {}, token: {}, cookies: {} };
const panel = (buttons) => {
  const parts = {};
  const root = Object.assign(el(), { querySelector: (sel) => (/data-row="(token|cookies)"/.test(sel) ? null : (parts[sel] = parts[sel] || el())) });
  root.dataset.buttons = buttons;
  App.Access.update(root, s);
  return { hidden: parts['[data-wrap="folder"]'].classList.contains('hidden'), locked: parts['[data-action="folder-pick"]'].disabled,
    note: parts['[data-field="folder-buttons"]'].innerHTML.replace(/<[^>]+>/g, '') };
};
done({ settings: panel('1'), setup: panel('0') });
""")
    note = "Сменить папку можно после остановки скачивания по ссылкам"
    assert out == {"settings": {"hidden": True, "locked": True, "note": note},
                   "setup": {"hidden": False, "locked": True, "note": note}}


_PHONE = r"""
load('core.js', 'components.js', 'screens/settings.js');
const App = window.App;
const toasts = [];
App.toast = (text, kind) => toasts.push([kind, text]);
App.refresh = () => {};
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { userAgent: input.agent, clipboard: { writeText: async (t) => { copied = t; } } } });
let copied = '';
const box = byId('set-phone');
const text = () => box.innerHTML.replace(/<svg[\s\S]*?<\/svg>/, '[код]').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
const flag = Object.assign(el(), { checked: true });
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
(async () => {
  await App.actions['phone-toggle'](flag);
  const first = { text: text(), hidden: box.classList.contains('hidden'), checked: flag.checked, path: /<path fill="#000" d="M4 4h7v1h-7z"/.test(box.innerHTML) };
  await App.actions['phone-copy']();
  const copy1 = copied;
  App.actions['phone-host'](Object.assign(el(), { dataset: { host: '10.8.0.2' } }));
  await App.actions['phone-copy']();
  done({ first, copy1, copy2: copied, toasts, asked, second: text() });
})();
"""
_LINKS = [{"host": h, "url": f"http://{h}:8021/p/k", "size": 41, "path": "M4 4h7v1h-7z"} for h in ("192.168.1.5", "10.8.0.2")]


def _phone(agent="Mozilla/5.0 (Windows NT 10.0)", **data):
    answer = {"on": True, "seen_at": None, "error": "", "links": _LINKS, **data}
    return _js(_PHONE, agent=agent, answers={"/api/phone": {"status": 200, "data": answer}})


def test_phone_page_shows_the_code_and_other_addresses():
    out = _phone()
    assert out["asked"][0] == ["POST", "/api/phone", {"enabled": True}]
    assert out["first"]["checked"] and not out["first"]["hidden"] and out["first"]["path"]
    assert out["first"]["text"].startswith("[код] Наведите камеру телефона на код")
    assert "Windows может спросить" in out["first"]["text"] and "С телефона страницу ещё не открывали" in out["first"]["text"]
    assert "другим адресом компьютера: 10.8.0.2" in out["first"]["text"]
    # Другой адрес: меняются и код, и ссылка в буфере, а прежний остаётся на выбор
    assert (out["copy1"], out["copy2"]) == ("http://192.168.1.5:8021/p/k", "http://10.8.0.2:8021/p/k")
    assert "другим адресом компьютера: 192.168.1.5" in out["second"]
    assert "Windows" not in _phone(agent="Mozilla/5.0 (X11; Linux x86_64)")["first"]["text"]


def test_phone_page_explains_problems():
    assert "не подключён к домашней сети" in _phone(links=[])["first"]["text"]
    out = _phone(on=False, links=[], error="Не нашлось свободного порта")["first"]
    assert out["text"] == "Не нашлось свободного порта" and not out["hidden"]
    out = _js(_PHONE, agent="", answers={"/api/phone": {"status": 500, "data": {"detail": "не сохранилось"}}})
    assert out["first"]["checked"] is False and out["toasts"][0] == ["err", "не сохранилось"]
