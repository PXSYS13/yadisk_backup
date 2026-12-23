/* Страница программы без браузера: разбирает настоящий app.html, запускает все его скрипты и даёт
   проверкам нажимать кнопки, печатать и переводить часы. Умеет ровно то, чем пользуются скрипты
   интерфейса: разметку, простые селекторы, события, фокус, таймеры и ответы программы (fetch).
   Размеров и внешнего вида здесь нет — их смотрят в браузере. */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ASSETS = path.join(__dirname, '..', 'webui_assets');
const VOID = new Set('area base br col embed hr img input link meta source track wbr'.split(' '));
const RAW = new Set(['script', 'style', 'title', 'textarea']);
const ENTITIES = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0' };
const TAG = /<([a-z][^\s/>]*)((?:\s+[^\s=/>]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'>]+))?)*)\s*(\/?)>/iy;
const ATTR = /([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g;
const decode = (s) => s.replace(/&(#x[\da-f]+|#\d+|\w+);/gi, (all, e) => {
  if (e[0] === '#') return String.fromCodePoint(/x/i.test(e[1]) ? parseInt(e.slice(2), 16) : Number(e.slice(1)));
  return e in ENTITIES ? ENTITIES[e] : all;
});
const kebab = (key) => `data-${key.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}`;

// ── Селекторы: тег, #id, .класс, [атрибут], [атрибут="…"], :not(…), :disabled, :checked, вложенность ──
const PART = /([#.]?)([\w-]+|\*)|\[([\w-]+)(?:([*^$]?)=["']?([^"'\]]*)["']?)?\]|:not\((.+?\]?)\)|:([\w-]+)/y;
function matchesOne(el, sel) {
  PART.lastIndex = 0;
  while (PART.lastIndex < sel.length) {
    const at = PART.lastIndex;
    const m = PART.exec(sel);
    if (!m) throw new Error(`minidom не понимает селектор ${sel} (с места ${at})`);
    const next = PART.lastIndex;
    let ok;
    if (m[2]) ok = m[1] === '#' ? el.id === m[2] : m[1] === '.' ? el.classList.contains(m[2]) : m[2] === '*' || el.tagName === m[2].toUpperCase();
    else if (m[3]) {
      const v = el.getAttribute(m[3]);
      ok = v != null && (m[5] === undefined || (m[4] === '*' ? v.includes(m[5]) : m[4] === '^' ? v.startsWith(m[5]) : m[4] === '$' ? v.endsWith(m[5]) : v === m[5]));
    } else if (m[6]) ok = !matches(el, m[6]);
    else ok = m[7] === 'disabled' ? !!el.disabled : m[7] === 'checked' ? !!el.checked : m[7] === 'focus' && el.ownerDocument.activeElement === el;
    if (!ok) return false;
    PART.lastIndex = next;
  }
  return true;
}
function matchesChain(el, parts) {
  if (!matchesOne(el, parts[parts.length - 1])) return false;
  const rest = parts.slice(0, -1);
  if (!rest.length) return true;
  const direct = rest[rest.length - 1] === '>';
  if (direct) rest.pop();
  for (let p = el.parentElement; p; p = direct ? null : p.parentElement) if (matchesChain(p, rest)) return true;
  return false;
}
const matches = (el, sel) => sel.split(/,(?![^[(]*[\])])/).some((s) => matchesChain(el, s.trim().split(/\s+(?![^[]*\])/)));

class Node {
  constructor(doc, type, name, value = null) {
    Object.assign(this, { ownerDocument: doc, nodeType: type, nodeName: name, nodeValue: value, parentNode: null, childNodes: [] });
    Object.defineProperty(this, 'handlers', { value: [] });
  }
  get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
  get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
  get firstChild() { return this.childNodes[0] || null; }
  get firstElementChild() { return this.children[0] || null; }
  get nextElementSibling() {
    const all = this.parentNode ? this.parentNode.children : [];
    return all[all.indexOf(this) + 1] || null;
  }
  get isConnected() { return this.ownerDocument.contains(this); }
  contains(n) { for (; n; n = n.parentNode) if (n === this) return true; return false; }
  insert(at, nodes) {
    for (const x of nodes) {
      const list = typeof x !== 'object' ? [new Node(this.ownerDocument, 3, '#text', String(x))] : x.nodeType === 11 ? [...x.childNodes] : [x];
      for (const n of list) { n.remove(); n.parentNode = this; this.childNodes.splice(at, 0, n); at += 1; }
    }
  }
  append(...nodes) { this.insert(this.childNodes.length, nodes); }
  prepend(...nodes) { this.insert(0, nodes); }
  appendChild(n) { this.append(n); return n; }
  insertBefore(n, ref) {
    n.remove();
    this.insert(ref ? this.childNodes.indexOf(ref) : this.childNodes.length, [n]);
    return n;
  }
  replaceChildren(...nodes) { for (const n of [...this.childNodes]) n.remove(); this.append(...nodes); }
  replaceWith(...nodes) {
    const p = this.parentNode;
    const at = p.childNodes.indexOf(this);
    this.remove();
    p.insert(at, nodes);
  }
  remove() {
    if (this.parentNode) this.parentNode.childNodes.splice(this.parentNode.childNodes.indexOf(this), 1);
    this.parentNode = null;
  }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map((n) => n.textContent).join(''); }
  set textContent(v) { if (this.nodeType === 3) this.nodeValue = v; else this.replaceChildren(...(v === '' || v == null ? [] : [String(v)])); }
  querySelectorAll(sel) {
    const out = [];
    const walk = (n) => { for (const c of n.children) { if (matches(c, sel)) out.push(c); walk(c); } };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  addEventListener(type, fn, opt) { this.handlers.push({ type, fn, capture: opt === true || !!(opt && opt.capture) }); }
  removeEventListener(type, fn) {
    const i = this.handlers.findIndex((h) => h.type === type && h.fn === fn);
    if (i >= 0) this.handlers.splice(i, 1);
  }
  dispatchEvent(ev) {
    const up = [];
    for (let n = this; n; n = n.parentNode) up.push(n);
    if (up[up.length - 1] === this.ownerDocument && this.ownerDocument.defaultView) up.push(this.ownerDocument.defaultView);
    let stopped = false;
    Object.assign(ev, { target: this, preventDefault() { ev.defaultPrevented = true; }, stopPropagation() { stopped = true; } });
    const call = (n, capture) => {
      ev.currentTarget = n;
      for (const h of [...n.handlers]) if (h.type === ev.type && h.capture === capture) h.fn.call(n, ev);
    };
    for (const n of [...up].reverse()) if (!stopped) call(n, true);
    for (const n of ev.bubbles ? up : [this]) if (!stopped) call(n, false);
    return !ev.defaultPrevented;
  }
}

class Element extends Node {
  constructor(doc, tag) {
    super(doc, 1, tag.toUpperCase());
    this.tagName = this.nodeName;
    this.attrs = new Map();
    this.scrollTop = 0;
    this.style = { setProperty(k, v) { this[k] = v; }, removeProperty(k) { delete this[k]; }, getPropertyValue(k) { return this[k] || ''; } };
    if (tag === 'template') this.content = new Node(doc, 11, '#document-fragment');
    const el = this;
    this.dataset = new Proxy({}, {
      get: (_, k) => (typeof k === 'string' && el.hasAttribute(kebab(k)) ? el.getAttribute(kebab(k)) : undefined),
      set: (_, k, v) => { el.setAttribute(kebab(k), v); return true; },
      deleteProperty: (_, k) => { el.removeAttribute(kebab(k)); return true; },
    });
    const names = () => el.className.split(/\s+/).filter(Boolean);
    const write = (list) => { el.className = [...new Set(list)].join(' '); };
    this.classList = {
      get 0() { return names()[0]; },
      contains: (c) => names().includes(c),
      add: (...c) => write([...names(), ...c]),
      remove: (...c) => write(names().filter((x) => !c.includes(x))),
      toggle: (c, on = !names().includes(c)) => { write(on ? [...names(), c] : names().filter((x) => x !== c)); return on; },
    };
  }
  get attributes() { return [...this.attrs].map(([name, value]) => ({ name, value })); }
  getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
  setAttribute(k, v) { this.attrs.set(k, String(v)); }
  hasAttribute(k) { return this.attrs.has(k); }
  removeAttribute(k) { this.attrs.delete(k); }
  set innerHTML(html) { const box = this.content || this; box.replaceChildren(); parse(this.ownerDocument, String(html), box); }
  matches(sel) { return matches(this, sel); }
  closest(sel) { for (let n = this; n; n = n.parentElement) if (matches(n, sel)) return n; return null; }
  get options() { return this.querySelectorAll('option'); }
  get value() {
    if (this.tagName === 'SELECT') {
      const all = this.options;
      const on = all.find((o) => o.value === this.typed) || all.find((o) => o.hasAttribute('selected')) || all[0];
      return on ? on.value : '';
    }
    if (this.typed !== undefined) return this.typed;
    if (this.tagName === 'TEXTAREA') return this.textContent;
    const v = this.getAttribute('value');
    return v != null ? v : this.tagName === 'OPTION' ? this.textContent : '';
  }
  set value(v) { this.typed = v == null ? '' : String(v); }
  get checked() { return this.ticked !== undefined ? this.ticked : this.hasAttribute('checked'); }
  set checked(v) { this.ticked = !!v; }
  focus() { if (!this.disabled && this.isConnected) this.ownerDocument.focused = this; }
  blur() { if (this.ownerDocument.focused === this) this.ownerDocument.focused = null; }
  getContext() { return null; }
  getBoundingClientRect() { return { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }; }
  scrollIntoView() {}
  select() {}
}
for (const k of ['id', 'title', 'href', 'src', 'alt', 'type', 'name', 'placeholder', 'min', 'max', 'role', 'lang', 'loading']) {
  Object.defineProperty(Element.prototype, k, { get() { return this.getAttribute(k) || ''; }, set(v) { this.setAttribute(k, v); } });
}
Object.defineProperty(Element.prototype, 'className', { get() { return this.getAttribute('class') || ''; }, set(v) { this.setAttribute('class', v); } });
for (const k of ['disabled', 'hidden']) {
  Object.defineProperty(Element.prototype, k, { get() { return this.hasAttribute(k); }, set(v) { if (v) this.setAttribute(k, ''); else this.removeAttribute(k); } });
}

// Самый частый поиск: без разбора селектора, иначе страница с сотнями карточек открывается секунды
function byId(node, id) {
  for (const n of node.childNodes) {
    if (n.nodeType !== 1) continue;
    const hit = n.attrs.get('id') === id ? n : byId(n, id);
    if (hit) return hit;
  }
  return null;
}

function parse(doc, html, into) {
  let cur = into;
  let at = 0;
  const text = (s) => { if (s) cur.append(decode(s)); };
  while (at < html.length) {
    let lt = html.indexOf('<', at);
    if (lt < 0) lt = html.length;
    text(html.slice(at, lt));
    at = lt;
    if (at >= html.length) break;
    if (html.startsWith('<!--', at)) {
      at = html.indexOf('-->', at) + 3;
    } else if (html[at + 1] === '!') {
      at = html.indexOf('>', at) + 1;
    } else if (html[at + 1] === '/') {
      const end = html.indexOf('>', at);
      const name = html.slice(at + 2, end).trim().toUpperCase();
      let n = cur;
      while (n !== into && n.nodeName !== name) n = n.parentNode;
      if (n !== into) cur = n.parentNode;
      at = end + 1;
    } else {
      TAG.lastIndex = at;
      const m = TAG.exec(html);
      if (!m) { text('<'); at += 1; continue; }
      at = TAG.lastIndex;
      const tag = m[1].toLowerCase();
      const el = new Element(doc, tag);
      for (const a of m[2].matchAll(ATTR)) el.setAttribute(a[1], decode(a[2] ?? a[3] ?? a[4] ?? ''));
      cur.append(el);
      if (RAW.has(tag)) {
        const end = html.indexOf(`</${m[1]}`, at);
        el.append(tag === 'script' || tag === 'style' ? html.slice(at, end) : decode(html.slice(at, end)));
        at = html.indexOf('>', end) + 1;
      } else if (!VOID.has(tag) && !m[3]) {
        cur = el.content || el;
      }
    }
  }
}

/* open({ hash, now, status, routes }) — открыть программу.
   routes: { 'GET /api/files': (query, body) => ответ }. Ответ — данные, fail(код) или обещание.
   status — ответ /api/status; меняется на ходу через page.status. */
class Failure { constructor(status, detail) { Object.assign(this, { status, detail }); } }
const fail = (status, detail) => new Failure(status, detail);
async function open({ hash = '#/home', now = '2026-03-10T12:00:00', status = {}, routes = {}, storage = {} } = {}) {
  const doc = new Node(null, 9, '#document');
  doc.ownerDocument = doc;
  const page = { doc, status, routes, calls: [], errors: [], reloads: 0 };
  parse(doc, fs.readFileSync(path.join(ASSETS, 'app.html'), 'utf8'), doc);
  const found = (tag) => doc.querySelector(tag);
  Object.defineProperties(doc, {
    documentElement: { get: () => found('html') }, body: { get: () => found('body') }, head: { get: () => found('head') },
    activeElement: { get: () => (doc.focused && doc.focused.isConnected ? doc.focused : found('body')) },
  });
  Object.assign(doc, {
    hidden: false, visibilityState: 'visible', title: found('title').textContent, hasFocus: () => true,
    getElementById: (id) => byId(doc, id),
    createElement: (tag) => new Element(doc, tag),
    createDocumentFragment: () => new Node(doc, 11, '#document-fragment'),
  });

  // Часы стоят, пока проверка сама их не переведёт: tick(5000) — прошло пять секунд
  let clock = new Date(now).getTime();
  let ids = 0;
  const timers = new Map();
  const timer = (every) => (fn, ms = 0) => { ids += 1; timers.set(ids, { fn, at: clock + (ms || 0), every: every ? Math.max(1, ms) : 0 }); return ids; };
  const settle = () => new Promise((r) => { setImmediate(r); });
  page.tick = async (ms = 0) => {
    const end = clock + ms;
    await settle();
    for (;;) {
      const [id, t] = [...timers].filter(([, x]) => x.at <= end).sort((a, b) => a[1].at - b[1].at || a[0] - b[0])[0] || [];
      if (!t) break;
      clock = Math.max(clock, t.at);
      if (t.every) t.at += t.every; else timers.delete(id);
      t.fn();
      await settle();
    }
    clock = end;
    await settle();
  };

  const win = new Node(doc, 0, 'window');
  doc.defaultView = win;
  const store = () => {
    const map = new Map(Object.entries(storage));
    return { getItem: (k) => (map.has(k) ? map.get(k) : null), setItem: (k, v) => map.set(k, String(v)), removeItem: (k) => map.delete(k) };
  };
  let where = hash;
  const clear = (id) => timers.delete(id);
  Object.assign(win, {
    window: win, document: doc, AbortController, URLSearchParams, URL,
    console: { log() {}, warn: (...a) => page.errors.push(a.join(' ')), error: (...a) => page.errors.push(String((a[0] && a[0].stack) || a.join(' '))) },
    localStorage: store(), sessionStorage: store(),
    setTimeout: timer(false), setInterval: timer(true), clearTimeout: clear, clearInterval: clear,
    requestAnimationFrame: (fn) => win.setTimeout(() => fn(clock), 16), cancelAnimationFrame: clear,
    performance: { now: () => clock }, navigator: { clipboard: { writeText: async (s) => { page.copied = s; } } },
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    getSelection: () => page.selection || { isCollapsed: true, rangeCount: 0, toString: () => '' },
    scrollTo() {}, innerWidth: 1280, innerHeight: 800, isSecureContext: true, open: (url) => { page.opened = url; },
    Event: class { constructor(type, init) { Object.assign(this, { bubbles: false }, init, { type }); } },
    CustomEvent: class { constructor(type, init) { Object.assign(this, { bubbles: false, detail: null }, init, { type }); } },
    location: {
      search: '', pathname: '/', origin: 'http://localhost:8000', reload() { page.reloads += 1; },
      get hash() { return where; },
      set hash(v) { where = v; win.setTimeout(() => win.dispatchEvent({ type: 'hashchange' }), 0); },
    },
    fetch: async (url, { method = 'GET', body, signal } = {}) => {
      const [name, query = ''] = String(url).split('?');
      const key = `${method} ${name}`;
      page.calls.push(key);
      const make = page.routes[key] || { 'GET /api/status': () => page.status, 'GET /api/supporters': () => ({ ok: true, supporters: [], top: [], people: 0 }) }[key];
      const answer = make ? make(new URLSearchParams(query), body && JSON.parse(body), url) : fail(404, `нет такого адреса: ${key}`);
      const stop = new Promise((_, no) => { if (signal) signal.addEventListener('abort', () => no(new Error('прервано'))); });
      const data = await Promise.race([answer, stop]);
      const bad = data instanceof Failure;
      return {
        ok: !bad, status: bad ? data.status : 200,
        json: async () => { if (bad && !data.detail) throw new Error('не JSON'); return JSON.parse(JSON.stringify(bad ? { detail: data.detail } : data)); },
      };
    },
  });
  vm.createContext(win);
  vm.runInContext('(tell) => { const Real = Date; Date = class extends Real { constructor(...a) { if (a.length) super(...a); else super(tell()); } static now() { return tell(); } }; }', win)(() => clock);
  for (const s of doc.querySelectorAll('script')) {
    const src = s.src.split('?')[0];
    vm.runInContext(fs.readFileSync(path.join(ASSETS, src.replace(/^\//, '')), 'utf8'), win, { filename: src });
  }
  await page.tick();

  // ── Что делает человек ──
  Object.assign(page, {
    App: win.App, win,
    $: (sel) => (typeof sel === 'string' ? doc.querySelector(sel) : sel),
    $$: (sel) => doc.querySelectorAll(sel),
    // Видимый текст одной строкой; того, что спрятано классом hidden, человек не видит
    text(sel) {
      const read = (n) => (n.nodeType === 3 ? n.nodeValue : n.nodeType === 1 && n.classList.contains('hidden') ? '' : n.childNodes.map(read).join(' '));
      const el = page.$(sel);
      return el && !el.closest('.hidden') ? read(el).replace(/\s+/g, ' ').trim() : '';
    },
    async click(sel) {
      const el = page.$(sel);
      if (!el || el.closest('.hidden')) throw new Error(`нечего нажимать: ${sel}`);
      if (el.disabled) return;
      if (matches(el, 'button, a[href], input, select, textarea')) el.focus();
      const box = el.type === 'checkbox' || el.type === 'radio';
      if (box) el.checked = el.type === 'radio' || !el.checked;
      const go = el.dispatchEvent({ type: 'click', bubbles: true, button: 0 });
      if (box) el.dispatchEvent({ type: 'change', bubbles: true });
      const link = el.closest('a[href]');
      if (go && link && link.href.startsWith('#')) win.location.hash = link.href;
      await page.tick();
    },
    async type(sel, value) {
      const el = page.$(sel);
      el.focus();
      el.value = value;
      el.dispatchEvent({ type: 'input', bubbles: true });
      await page.tick();
    },
    async key(key, more = {}) {
      doc.activeElement.dispatchEvent({ type: 'keydown', bubbles: true, key, code: key, ...more });
      await page.tick();
    },
    async go(to) { win.location.hash = to; await page.tick(); },
    count: (key) => page.calls.filter((c) => c === key).length,
    toast: () => page.text('#toast'),
  });
  return page;
}

module.exports = { open, fail };
