/* Ядро интерфейса 2.0: состояние, запросы, маршруты, опрос статуса, действия.
   Обычный скрипт без сборки: всё живёт в пространстве имён window.App. */
(function () {
  'use strict';

  const App = {
    state: { status: null, route: 'home', params: {}, offline: false },
    screens: {},
    actions: {},
    demo: new URLSearchParams(location.search).get('demo'),
    // Версия, с которой загружена страница: сервер назовёт другую — значит, программу обновили
    version: ((typeof document.querySelector === 'function' && document.querySelector('meta[name="app-version"]')) || {}).content || '',
  };
  window.App = App;

  // ── DOM и экранирование ──
  App.byId = (id) => document.getElementById(id);
  App.esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  // Разметку сравниваем с прошлой записанной, а не с innerHTML: браузер пишет её по-своему
  // (<path/> → <path></path>, checked → checked=""), и блоки с иконками пересоздавались на каждом
  // опросе — терялся фокус, а клик, пришедшийся на перерисовку, пропадал
  // Правит блок на месте: узлы остаются теми же, поэтому при смене цифры на опросе не слетают
  // фокус и наведение, ширина полос меняется плавно, а их анимация не начинается заново.
  // false — у блока другое строение, его записывают целиком
  function morph(from, to) {
    const a = from.childNodes;
    const b = to.childNodes;
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) {
      if (a[i].nodeType !== b[i].nodeType || a[i].nodeName !== b[i].nodeName) return false;
    }
    for (let i = 0; i < a.length; i++) {
      const x = a[i];
      const y = b[i];
      if (x.nodeType !== 1) {
        if (x.nodeValue !== y.nodeValue) x.nodeValue = y.nodeValue;
        continue;
      }
      for (const at of Array.from(x.attributes)) if (!y.hasAttribute(at.name)) x.removeAttribute(at.name);
      for (const at of Array.from(y.attributes)) if (x.getAttribute(at.name) !== at.value) x.setAttribute(at.name, at.value);
      if (x._markup != null) x._markup = null;  // вложенный блок со своим App.html запишет себя заново
      if (!morph(x, y)) x.replaceChildren(...Array.from(y.childNodes));
    }
    return true;
  }
  App.html = (el, markup) => {
    if (!el || el._markup === markup) return;
    // Первая запись и запись после forgetHtml идут целиком; блоки с полями ввода тоже:
    // правка на месте оставила бы в них то, что человек набрал и не сохранил
    const tpl = el._markup != null && el.firstChild && typeof document.createElement === 'function'
      ? document.createElement('template') : null;
    el._markup = markup;
    if (tpl) tpl.innerHTML = markup;
    if (!tpl || !tpl.content || tpl.content.querySelector('input,select,textarea') || !morph(el, tpl.content)) {
      el.innerHTML = markup;
    }
  };
  // Следующий App.html перерисует блок, даже если разметка та же: так на экран возвращается
  // сохранённое вместо галочек, которые человек поменял и не сохранил
  App.forgetHtml = (el) => { if (el) el._markup = null; };
  App.text = (el, value) => { if (el && el.textContent !== String(value)) el.textContent = String(value); };

  // ── Форматирование по-русски ──
  const plural = (n, one, few, many) => {
    n = Math.abs(Math.trunc(n));
    if (n % 10 === 1 && n % 100 !== 11) return one;
    if (n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 12 || n % 100 > 14)) return few;
    return many;
  };
  App.fmt = {
    plural,
    num: (n) => Math.trunc(n || 0).toLocaleString('ru-RU'),
    files: (n) => `${App.fmt.num(n)} ${plural(n || 0, 'файл', 'файла', 'файлов')}`,
    // После «из» и «для»: «из 21 файла», «для 5 файлов»
    filesOf: (n) => `${App.fmt.num(n)} ${plural(n || 0, 'файла', 'файлов', 'файлов')}`,
    bytes(n) {
      n = Number(n) || 0;
      const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
      let i = 0;
      while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
      const digits = i >= 2 ? 1 : 0;
      return `${n.toFixed(digits).replace('.', ',')}\u00a0${units[i]}`;
    },
    // Число не отрывается от следующего слова при переносе строки: «13 600 файлов», «15 мин».
    // Путь к папке в конце фразы не трогаем: его копируют
    nb(text) {
      const s = String(text == null ? '' : text);
      const cut = s.search(/ папк[уе] /);
      const head = cut < 0 ? s : s.slice(0, cut);
      return head
        .replace(/(\d) (?=\d{3}(?!\d))/g, '$1\u00a0')
        .replace(/(\d) (?=(?:[КМГТ]?Б|₽|ч|мин|сек|файл(?:а|ов)?)(?![а-яё]))/gi, '$1\u00a0') + s.slice(head.length);
    },
    hhmm(ts) {
      if (!ts) return '';
      return new Date(ts * 1000).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' });
    },
    // «сегодня», «завтра», «вчера», иначе «25.12» — для времени рядом
    day(ts) {
      if (!ts) return '';
      const d = new Date(ts * 1000);
      const now = new Date();
      const days = Math.round((new Date(d.getFullYear(), d.getMonth(), d.getDate())
        - new Date(now.getFullYear(), now.getMonth(), now.getDate())) / 864e5);
      const names = { '-1': 'вчера', 0: 'сегодня', 1: 'завтра' };
      return names[days] || `${String(d.getDate()).padStart(2, '0')}.${String(d.getMonth() + 1).padStart(2, '0')}`;
    },
    duration(sec) {
      if (sec == null || !isFinite(sec)) return '';
      sec = Math.max(0, Math.round(sec));
      const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
      // Нулевую часть не пишем: «1 день», а не «1 день 0 ч»
      if (d) return `${d} ${plural(d, 'день', 'дня', 'дней')}${h ? ` ${h} ч` : ''}`;
      if (h) return `${h} ч${m ? ` ${m} мин` : ''}`;
      if (m) return `${m} мин`;
      return 'меньше минуты';
    },
    // «8,5 МБ/с (71 Мбит/с)»: провайдер и Speedtest пишут скорость в мегабитах, и без
    // перевода люди сравнивают МБ/с с тарифом и думают, что программа качает в 8 раз медленнее
    speed(bps) {
      if (!bps) return '';
      const mbit = (bps * 8) / 1e6;
      const m = mbit >= 10 ? String(Math.round(mbit)) : mbit.toFixed(1).replace('.', ',');
      return `${App.fmt.bytes(bps)}/с (${m} Мбит/с)`;
    },
    // Сколько уже в папке (rescue.sources.*.folder): «больше 31,0 ГБ», если папка
    // большая и программа не успела посчитать все файлы
    folderSize: (folder) => `${(folder || {}).size_partial ? 'больше ' : ''}${App.fmt.bytes((folder || {}).size_bytes || 0)}`,
    pct: (part, total) => (total > 0 ? Math.max(0, Math.min(100, (part / total) * 100)) : 0),
    // «0,4%», «42%», «100%» — доли процента видны, чтобы начало не выглядело как ноль
    pctText(part, total) {
      if (!(total > 0)) return '—';
      if (part >= total) return '100%';
      const p = (part / total) * 100;
      if (p > 0 && p < 1) return `${p.toFixed(1).replace('.', ',')}%`;
      return `${Math.min(99, Math.floor(p))}%`;
    },
    hhmmss(ts) {
      if (!ts) return '';
      return new Date(ts * 1000).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    },
    // Сколько прошло: «только что», «12 сек назад», «3 мин назад», иначе время
    ago(sec, ts) {
      if (sec == null || !isFinite(sec)) return '';
      sec = Math.max(0, Math.round(sec));
      if (sec < 5) return 'только что';
      if (sec < 60) return `${sec} сек назад`;
      if (sec < 3600) return `${Math.floor(sec / 60)} мин назад`;
      return ts ? `в ${App.fmt.hhmm(ts)}` : `${Math.floor(sec / 3600)} ч назад`;
    },
    // Длинный путь сокращается посередине: диск и последние папки видны — C:\…\Фото\2024
    shortPath(path, max = 32) {
      path = String(path || '');
      if (path.length <= max) return path;
      const sep = path.includes('\\') ? '\\' : '/';
      const parts = path.split(sep);
      if (parts.length > 2) {
        const head = parts[0] || sep;
        let tail = parts[parts.length - 1];
        for (let i = parts.length - 2; i > 0; i--) {
          const next = `${parts[i]}${sep}${tail}`;
          if (head.length + next.length + 3 > max) break;
          tail = next;
        }
        const out = `${head}${head.endsWith(sep) ? '' : sep}…${sep}${tail}`;
        if (out.length <= max + 2) return out;
      }
      const keep = max - 1;
      return `${path.slice(0, Math.ceil(keep / 2))}…${path.slice(path.length - Math.floor(keep / 2))}`;
    },
    // «за последнюю минуту», «за последние 5 минут»
    lastMinutes(sec) {
      const m = Math.max(1, Math.round((sec || 0) / 60));
      return m === 1 ? 'за последнюю минуту' : `за последние ${m} ${plural(m, 'минуту', 'минуты', 'минут')}`;
    },
  };

  // ── Иконки: контурные, 24×24, цвет берут у текста ──
  const ICONS = {
    home: '<path d="m3 10 9-7 9 7v10a2 2 0 0 1-2 2h-4v-7H9v7H5a2 2 0 0 1-2-2z"/>',
    sliders: '<path d="M4 21v-7"/><path d="M4 10V3"/><path d="M12 21v-9"/><path d="M12 8V3"/><path d="M20 21v-5"/><path d="M20 12V3"/><path d="M2 14h4"/><path d="M10 8h4"/><path d="M18 16h4"/>',
    grid: '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/>',
    help: '<circle cx="12" cy="12" r="10"/><path d="M9.1 9a3 3 0 0 1 5.8 1c0 2-3 3-3 3"/><path d="M12 17h.01"/>',
    heart: '<path d="M19 14c1.5-1.5 3-3.2 3-5.5A5.5 5.5 0 0 0 16.5 3c-1.8 0-3 .5-4.5 2-1.5-1.5-2.7-2-4.5-2A5.5 5.5 0 0 0 2 8.5c0 2.3 1.5 4 3 5.5l7 7z"/>',
    flag: '<path d="M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z"/><path d="M4 22v-7"/>',
    award: '<circle cx="12" cy="8" r="6"/><path d="m15.5 12.9 1.5 8.5a.5.5 0 0 1-.8.5l-3.6-2.7a1 1 0 0 0-1.2 0l-3.6 2.7a.5.5 0 0 1-.8-.5l1.5-8.5"/>',
    download: '<path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M5 21h14"/>',
    check: '<path d="M20 6 9 17l-5-5"/>',
    x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
    alert: '<path d="m21.7 18-8-14a2 2 0 0 0-3.5 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.7-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
    info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
    clock: '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>',
    folder: '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.7-.9l-.8-1.2A2 2 0 0 0 7.9 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2z"/>',
    cloud: '<path d="M17.5 19H9a7 7 0 1 1 6.7-9h1.8a4.5 4.5 0 1 1 0 9z"/>',
    phone: '<rect x="5" y="2" width="14" height="20" rx="2.5"/><path d="M12 18h.01"/>',
    image: '<rect x="3" y="3" width="18" height="18" rx="2.5"/><circle cx="9" cy="9" r="2"/><path d="m21 15-3.1-3.1a2 2 0 0 0-2.8 0L6 21"/>',
    video: '<path d="m16 13 5.2 3.1a.5.5 0 0 0 .8-.4V8.3a.5.5 0 0 0-.8-.4L16 11"/><rect x="2" y="6" width="14" height="12" rx="2"/>',
    file: '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/>',
    key: '<circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6"/><path d="m15.5 7.5 3 3L22 7l-3-3"/>',
    drive: '<path d="M22 12H2"/><path d="M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.9A2 2 0 0 0 16.8 4H7.2a2 2 0 0 0-1.7 1.1z"/><path d="M6 16h.01"/><path d="M10 16h.01"/>',
    refresh: '<path d="M3 12a9 9 0 0 1 9-9 9.8 9.8 0 0 1 6.7 2.7L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.8 9.8 0 0 1-6.7-2.7L3 16"/><path d="M8 16H3v5"/>',
    stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
    play: '<path d="M7 4.5v15a1 1 0 0 0 1.5.9l12-7.5a1 1 0 0 0 0-1.8l-12-7.5A1 1 0 0 0 7 4.5z"/>',
    copy: '<rect x="8" y="8" width="14" height="14" rx="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>',
    external: '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
    shield: '<path d="M20 13c0 5-3.5 7.5-7.7 9a1 1 0 0 1-.6 0C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.2-2.7a1.2 1.2 0 0 1 1.6 0C14.5 3.8 17 5 19 5a1 1 0 0 1 1 1z"/><path d="m9 12 2 2 4-4"/>',
    activity: '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
    list: '<path d="M8 6h13"/><path d="M8 12h13"/><path d="M8 18h13"/><path d="M3 6h.01"/><path d="M3 12h.01"/><path d="M3 18h.01"/>',
    server: '<rect x="2" y="3" width="20" height="8" rx="2"/><rect x="2" y="13" width="20" height="8" rx="2"/><path d="M6 7h.01"/><path d="M6 17h.01"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.9 4.9 1.4 1.4"/><path d="m17.7 17.7 1.4 1.4"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.3 17.7-1.4 1.4"/><path d="m19.1 4.9-1.4 1.4"/>',
    moon: '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9z"/>',
    arrow: '<path d="M5 12h14"/><path d="m12 5 7 7-7 7"/>',
    back: '<path d="M19 12H5"/><path d="m12 19-7-7 7-7"/>',
    send: '<path d="m22 2-7 20-4-9-9-4z"/><path d="M22 2 11 13"/>',
    book: '<path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"/><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"/>',
    lifebuoy: '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="4"/><path d="m4.9 4.9 4.3 4.3"/><path d="m14.8 9.2 4.3-4.3"/><path d="m14.8 14.8 4.3 4.3"/><path d="m9.2 14.8-4.3 4.3"/>',
    sparkles: '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/><path d="M19 17v4"/><path d="M17 19h4"/>',
    trash: '<path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>',
    hourglass: '<path d="M5 22h14"/><path d="M5 2h14"/><path d="M17 22v-4.2a2 2 0 0 0-.6-1.4L12 12l-4.4 4.4a2 2 0 0 0-.6 1.4V22"/><path d="M7 2v4.2a2 2 0 0 0 .6 1.4L12 12l4.4-4.4a2 2 0 0 0 .6-1.4V2"/>',
    power: '<path d="M12 2v10"/><path d="M18.4 6.6a9 9 0 1 1-12.8 0"/>',
    chevron: '<path d="m9 18 6-6-6-6"/>',
    users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.9"/><path d="M16 3.1a4 4 0 0 1 0 7.8"/>',
    link: '<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7.1-7.1l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7.1 7.1l1.7-1.7"/>',
    'cloud-down': '<path d="M7 18a4.5 4.5 0 0 1-.6-8.96A6 6 0 0 1 18 8.5a4 4 0 0 1-.5 9.5"/><path d="M12 11v8"/><path d="m9 16 3 3 3-3"/>',
    hdd: '<path d="M22 12H2"/><path d="M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.9A2 2 0 0 0 16.8 4H7.2a2 2 0 0 0-1.7 1.1z"/><path d="M6 16h.01"/><path d="M10 16h.01"/>',
    code: '<path d="m16 18 6-6-6-6"/><path d="m8 6-6 6 6 6"/>',
    'shield-check': '<path d="M20 13c0 5-3.5 7.5-7.7 9a1 1 0 0 1-.6 0C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.2-2.7a1.2 1.2 0 0 1 1.6 0C14.5 3.8 17 5 19 5a1 1 0 0 1 1 1z"/><path d="m9 12 2 2 4-4"/>',
    search: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
    upload: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m17 8-5-5-5 5"/><path d="M12 3v12"/>',
    tree: '<path d="m17 14 3 3.3a1 1 0 0 1-.7 1.7H4.7a1 1 0 0 1-.7-1.7L7 14h-.3a1 1 0 0 1-.7-1.7L9 9h-.2A1 1 0 0 1 8 7.3L12 3l4 4.3a1 1 0 0 1-.8 1.7H15l3 3.3a1 1 0 0 1-.7 1.7z"/><path d="M12 22v-3"/>',
    snowflake: '<path d="M2 12h20"/><path d="M12 2v20"/><path d="m4.9 4.9 14.2 14.2"/><path d="m19.1 4.9-14.2 14.2"/><path d="m9 4 3 3 3-3"/><path d="m9 20 3-3 3 3"/><path d="m4 9 3 3-3 3"/><path d="m20 9-3 3 3 3"/>',
    gift: '<rect x="3" y="8" width="18" height="4" rx="1"/><path d="M12 8v13"/><path d="M19 12v7a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2v-7"/><path d="M7.5 8a2.5 2.5 0 0 1 0-5A4.8 8 0 0 1 12 8a4.8 8 0 0 1 4.5-5 2.5 2.5 0 0 1 0 5"/>',
    star: '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>',
    volume: '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.5 8.5a5 5 0 0 1 0 7"/><path d="M19 5a9.5 9.5 0 0 1 0 14"/>',
    'volume-off': '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="22" y1="9" x2="16" y2="15"/><line x1="16" y1="9" x2="22" y2="15"/>',
    gamepad: '<line x1="6" x2="10" y1="12" y2="12"/><line x1="8" x2="8" y1="10" y2="14"/><line x1="15" x2="15.01" y1="13" y2="13"/><line x1="18" x2="18.01" y1="11" y2="11"/><rect width="20" height="12" x="2" y="6" rx="4"/>',
  };
  App.icon = (name, cls = '') =>
    `<svg class="i${cls ? ` ${cls}` : ''}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ` +
    `stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ICONS.info}</svg>`;
  // <span data-icon="home"></span> в разметке → иконка
  App.hydrateIcons = (root = document) => {
    for (const el of root.querySelectorAll('[data-icon]')) {
      if (!el.firstElementChild) el.innerHTML = App.icon(el.dataset.icon);
    }
  };

  // ── Тема: светлая или тёмная; выбор помнит браузер ──
  App.theme = {
    get: () => document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light',
    set(theme) {
      document.documentElement.setAttribute('data-theme', theme);
      try { localStorage.setItem('yadisk-theme', theme); } catch (e) { /* приватный режим — тема до перезагрузки */ }
      App.theme.paint();
      // Стоящий снег («меньше движения») нарисован один раз — перекрасить под новую тему
      if (App.festive && App.festive.syncCanvas) App.festive.syncCanvas();
    },
    paint() {
      const btn = App.byId('theme-toggle');
      if (!btn) return;
      const dark = App.theme.get() === 'dark';
      const label = dark ? 'Светлая тема' : 'Тёмная тема';
      App.html(btn, `${App.icon(dark ? 'sun' : 'moon')}<span>${label}</span>`);
      btn.setAttribute('aria-label', label);
      btn.title = label;
    },
  };

  // ── Новогоднее оформление: с 1 декабря по 14 января (до Старого Нового года) ──
  // Три честных режима: on (снег + гирлянда + стиль), calm (без снега, гирлянды и движения,
  // только уютная зимняя палитра и кнопки), plain (обычный вид, кнопка возврата остаётся).
  // Параметр ?festive=1|calm|plain|0 позволяет посмотреть оформление в любой день года.
  let festiveWishIdx = 0;
  let festivePulseTimer = null;
  let festiveMem = null;
  function festiveUrlParam() {
    try {
      const v = new URLSearchParams(location.search).get('festive');
      return v == null ? null : String(v).trim().toLowerCase();
    } catch (e) {
      return null;
    }
  }
  App.festive = {
    WISHES: [
      'Пусть все семейные фотографии и памятные видео всегда будут под рукой и в целости.',
      'Уютной зимы, тёплого дома и побольше поводов пересматривать любимые снимки.',
      'Пусть в новом году ни один важный файл не потеряется, а на диске всегда хватает места.',
      'Спокойных праздников и ровной работы: пусть архив собирается тихо и без единой заботы.',
      'Пусть новый год принесёт только добрые кадры, светлые встречи и тёплые воспоминания.',
      'С праздником! Пусть всё дорогое сердцу хранится надёжно — и в памяти, и на компьютере.',
      'Пусть январские вечера пройдут с горячим чаем, старыми альбомами и тёплыми историями.',
      'Пусть внешний диск служит годами, а резервная копия всегда радует зелёной галочкой «Готово».',
      'С наступающим! Хороший архив — лучший подарок самому себе через десять лет.',
      'Пусть в новом году памяти хватает на всё: и в сердце, и на компьютере.',
    ],
    season(d = new Date()) {
      const p = festiveUrlParam();
      if (p === '0' || p === 'false') return false;
      if (p === '1' || p === 'true' || p === 'on' || p === 'calm' || p === 'plain') return true;
      return d.getMonth() === 11 || (d.getMonth() === 0 && d.getDate() <= 14);
    },
    seasonKey(d = new Date()) {
      return App.festive.season(d) ? 'ny-' + (d.getMonth() === 11 ? d.getFullYear() : d.getFullYear() - 1) : null;
    },
    isSeasonDate(iso, d = new Date()) {
      if (!iso || typeof iso !== 'string') return false;
      const k = App.festive.seasonKey(d);
      if (!k) return false;
      const y = Number(k.slice(3));
      return iso >= `${y}-12-01` && iso <= `${y + 1}-01-14`;
    },
    greeting(d = new Date()) {
      if (d.getMonth() === 0) return { title: `С Новым ${d.getFullYear()} годом!`, sub: 'Пусть все фото и файлы будут целы' };
      const days = d.getMonth() === 11 ? Math.max(1, 32 - d.getDate()) : 1;
      const nextY = d.getMonth() === 0 ? d.getFullYear() : d.getFullYear() + 1;
      return {
        title: `С наступающим ${nextY}!`,
        sub: d.getMonth() !== 11 ? 'Праздничный режим включён'
          : days === 1 ? 'Новый год — уже этой ночью' : `До Нового года ${days} ${plural(days, 'день', 'дня', 'дней')}`,
      };
    },
    summaryYear(d = new Date()) {
      return d.getMonth() === 0 ? d.getFullYear() - 1 : d.getFullYear();
    },
    wish() {
      const list = App.festive.WISHES;
      const msg = list[festiveWishIdx % list.length];
      festiveWishIdx += 1;
      App.toast(msg, 'ok', 4200);
      if (App.festive.burst) App.festive.burst();
      if (App.festive.ringGarland) App.festive.ringGarland(false);
      const els = ['side-festive', 'home-festive-bar', 'garland']
        .map((id) => App.byId(id))
        .filter((el) => el && el.classList);
      for (const el of els) el.classList.add('festive-pulse');
      clearTimeout(festivePulseTimer);
      festivePulseTimer = setTimeout(() => {
        for (const el of els) el.classList.remove('festive-pulse');
      }, 1500);
    },
    mode() {
      const p = festiveUrlParam();
      if (p === 'calm' || p === 'plain') {
        let saved = null;
        try { saved = localStorage.getItem('yadisk-festive'); } catch (e) { saved = festiveMem; }
        if (!saved) return p;
      }
      let raw = null;
      try { raw = localStorage.getItem('yadisk-festive'); } catch (e) { raw = festiveMem; }
      if (raw === 'off' || raw === 'calm') return 'calm';
      if (raw === 'plain') return 'plain';
      return 'on';
    },
    calm() {
      return App.festive.mode() !== 'on';
    },
    toggle() {
      const cur = App.festive.mode();
      const next = cur === 'on' ? 'off' : cur === 'calm' ? 'plain' : 'on';
      festiveMem = next;
      try { localStorage.setItem('yadisk-festive', next); } catch (e) { /* приватный режим */ }
      App.festive.paint();
      if (App.render) App.render();
    },
    paint() {
      const root = document.documentElement;
      const bar = App.byId('home-festive-bar');
      // Графика и снег — в festive.js; без него остаются приветствие и обычные иконки
      const art = App.festive.art;
      const syncSnow = App.festive.syncCanvas || (() => {});
      if (!App.festive.season()) {
        root.removeAttribute('data-festive');
        if (bar) App.html(bar, '');
        syncSnow();
        return;
      }
      const mode = App.festive.mode();
      root.setAttribute('data-festive', mode);
      const scene = App.byId('festive-scene');
      if (scene && art) App.html(scene, mode === 'plain' ? '' : art.sceneSvg());
      const tree = art ? art.miniTreeSvg() : App.icon('tree');
      const g = App.festive.greeting();
      const sYear = App.festive.summaryYear();
      const sumBtn = App.byId('side-summary');
      if (sumBtn) {
        App.html(sumBtn, `<span class="ico">${App.icon('award')}</span><span class="fx-text"><b>Итоги ${sYear} года</b><span>Открытка вашего архива</span></span>`);
        sumBtn.title = 'Открыть новогодние итоги года и скачать PNG-открытку';
      }
      const gameBtn = App.byId('side-game');
      if (gameBtn) {
        const best = App.nyGame && typeof App.nyGame.bestScore === 'function' ? App.nyGame.bestScore() : 0;
        const gameSub = best > 0 ? `Рекорд: ${App.fmt.num(best)}` : 'Аркада 25 с';
        App.html(gameBtn, `<span class="ico">${App.icon('gamepad')}</span><span class="fx-text"><b>Мини-игра</b><span>${App.esc(gameSub)}</span></span>`);
        gameBtn.title = 'Сыграть в новогоднюю мини-игру «Спаси архив в метель»';
      }
      const box = App.byId('side-festive');
      if (box) {
        App.html(box, `<span class="ico">${tree}</span><span class="fx-text"><b>${App.esc(g.title)}</b><span>${App.esc(g.sub)}</span></span>`);
        box.title = 'Нажмите для новогоднего пожелания';
      }
      const snowBtn = App.byId('side-snowball');
      if (snowBtn) {
        const cnt = typeof App.festive.snowballCount === 'function' ? App.festive.snowballCount() : 0;
        const snowSub = cnt > 0 ? `Брошено: ${cnt}` : 'По экрану';
        App.html(snowBtn, `<span class="ico">${App.icon('snowflake')}</span><span class="fx-text"><b>Кинуть снежок</b><span>${App.esc(snowSub)}</span></span>`);
        snowBtn.title = 'Кинуть снежок (или Shift+клик / двойной клик по фону)';
      }
      if (bar) {
        App.html(bar, mode === 'plain' ? ''
          : `<button type="button" class="festive-wish-btn" data-action="festive-wish"><span class="ico">${tree}</span><span class="fx-text"><b>${App.esc(g.title)}</b><span>${App.esc(g.sub)}</span></span></button>` +
            `<span class="festive-bar-actions"><button type="button" class="small btn-festive-gold" data-action="year-summary-open">${App.icon('award')}Итоги ${sYear}</button>` +
            `<button type="button" class="small festive-game-btn" data-action="ny-game-open" title="Новогодняя мини-игра">${App.icon('gamepad')}<span>Игра</span></button>` +
            (mode === 'on' ? `<button type="button" class="small festive-snow-btn" data-action="festive-snowball" title="Кинуть снежок">${App.icon('snowflake')}<span>Снежок</span></button>` : '') +
            `<a class="festive-support-link" href="#/support">${App.icon('gift')}<span>Поддержать</span></a></span>`);
      }
      syncSnow();
      if (typeof App.festive.syncGarlandSoundBtn === 'function') App.festive.syncGarlandSoundBtn();
      const btn = App.byId('festive-toggle');
      if (btn) {
        const meta = mode === 'on'
          ? ['snowflake', 'Убрать снег и гирлянду']
          : mode === 'calm'
            ? ['sparkles', 'Обычный вид']
            : ['tree', 'Включить Новый год'];
        App.html(btn, `${App.icon(meta[0])}<span>${meta[1]}</span>`);
        btn.setAttribute('aria-label', meta[1]);
        btn.title = meta[1];
      }
    },
  };

  // ── Запросы к программе ──
  async function request(method, url, body, timeoutMs = 0) {
    // Демо показывает придуманные данные, а кнопки поменяли бы настоящие настройки и списки файлов
    if (method !== 'GET' && App.state.status && App.state.status.demo) {
      return { ok: false, error: 'Это демо: кнопки здесь ничего не меняют' };
    }
    let resp;
    const ctl = timeoutMs && typeof AbortController === 'function' ? new AbortController() : null;
    const timer = ctl ? setTimeout(() => ctl.abort(), timeoutMs) : null;
    try {
      const headers = { 'X-Yadisk-UI': '1' };
      if (body !== undefined) headers['Content-Type'] = 'application/json';
      resp = await fetch(url, {
        method,
        headers,
        body: body !== undefined ? JSON.stringify(body) : undefined,
        ...(ctl ? { signal: ctl.signal } : {}),
      });
    } catch (e) {
      clearTimeout(timer);
      return { ok: false, error: 'Программа не отвечает. Чёрное окно программы закрыто? Запустите её снова.' };
    }
    let data = null;
    try { data = await resp.json(); } catch (e) { /* не JSON */ } finally { clearTimeout(timer); }
    if (!resp.ok) {
      const detail = data && (data.detail || data.msg);
      return { ok: false, data, error: typeof detail === 'string' ? detail : `Ошибка ${resp.status}` };
    }
    if (data && data.ok === false) return { ok: false, data, error: data.msg || data.error || 'Не получилось' };
    return { ok: true, data };
  }
  App.api = {
    get: (url, timeoutMs) => request('GET', url, undefined, timeoutMs),
    post: (url, body = {}) => request('POST', url, body),
    patch: (url, body = {}) => request('PATCH', url, body),
    del: (url) => request('DELETE', url),
  };

  // Кнопка «занята», пока идёт запрос; сообщение — уведомлением
  App.run = async (btn, fn, { okToast = true } = {}) => {
    if (btn) btn.disabled = true;
    try {
      const res = await fn();
      if (res && res.ok === false) App.toast(res.error || 'Не получилось', 'err');
      else if (res && okToast && res.data && res.data.msg) App.toast(res.data.msg, 'ok');
      App.refresh();
      return res;
    } finally {
      if (btn) btn.disabled = false;
    }
  };

  // ── Уведомления и диалог ──
  let toastTimer = null;
  App.toast = (msg, kind = 'info', ms = 4500) => {
    const el = App.byId('toast');
    if (!el) return;
    el.textContent = msg;
    el.className = kind === 'info' ? '' : kind;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add('hidden'), ms);
  };

  let activeConfirmClose = null;
  App.confirm = ({ title, text, ok = 'Да', cancel = 'Отмена', danger = false }) => new Promise((resolve) => {
    if (activeConfirmClose) activeConfirmClose(false);
    const prevFocus = document.activeElement;
    const root = App.byId('dialog-root');
    root.innerHTML = `<div class="dialog-backdrop" data-dialog-close="1">
      <div class="dialog" role="dialog" aria-modal="true" aria-labelledby="dialog-title">
        <h3 id="dialog-title">${App.esc(title)}</h3>
        <p>${App.esc(text)}</p>
        <div class="row actions">
          <button type="button" data-dialog-answer="0">${App.esc(cancel)}</button>
          <button type="button" class="${danger ? 'danger' : 'primary'}" data-dialog-answer="1">${App.esc(ok)}</button>
        </div>
      </div></div>`;
    let closed = false;
    const close = (answer) => {
      if (closed) return;
      closed = true;
      if (activeConfirmClose === close) activeConfirmClose = null;
      document.removeEventListener('keydown', onKey);
      root.innerHTML = '';
      if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus();
      resolve(answer);
    };
    activeConfirmClose = close;
    const onKey = (e) => {
      if (e.key === 'Escape') { close(false); return; }
      if (e.key === 'Tab') {
        const focusables = [...root.querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')]
          .filter((el) => !el.disabled);
        if (!focusables.length) { e.preventDefault(); return; }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const dialog = typeof root.querySelector === 'function' ? root.querySelector('.dialog') : null;
        const cur = document.activeElement;
        const inside = dialog && typeof dialog.contains === 'function' ? dialog.contains(cur) : focusables.includes(cur);
        if (e.shiftKey) {
          if (!inside || cur === first) { e.preventDefault(); last.focus(); }
        } else if (!inside || cur === last) { e.preventDefault(); first.focus(); }
      }
    };
    document.addEventListener('keydown', onKey);
    root.querySelector('.dialog-backdrop').addEventListener('click', (e) => {
      const btn = e.target.closest('[data-dialog-answer]');
      if (btn) close(btn.dataset.dialogAnswer === '1');
      else if (e.target.dataset.dialogClose) close(false);
    });
    const focusBtn = root.querySelector(danger ? '[data-dialog-answer="0"]' : '[data-dialog-answer="1"]');
    if (focusBtn) focusBtn.focus();
  });

  // ── Действия: <button data-action="имя"> → App.actions.имя(кнопка, событие) ──
  App.action = (name, fn) => { App.actions[name] = fn; };
  App.action('theme-toggle', () => App.theme.set(App.theme.get() === 'dark' ? 'light' : 'dark'));
  App.action('festive-toggle', () => App.festive.toggle());
  App.action('festive-wish', () => App.festive.wish());
  App.action('festive-snowball', () => {
    if (App.festive && typeof App.festive.snowballSalvo === 'function') App.festive.snowballSalvo();
  });
  App.action('garland-sound', () => {
    if (App.festive && typeof App.festive.toggleGarlandSound === 'function') App.festive.toggleGarlandSound();
  });
  document.addEventListener('click', (ev) => {
    const el = ev.target.closest('[data-action]');
    if (!el || el.disabled) return;
    if (el.tagName === 'A' && ev && (ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.button === 1)) return;
    const fn = App.actions[el.dataset.action];
    if (!fn) { console.warn('нет действия', el.dataset.action); return; }
    // Флажок должен переключиться сам — его не трогаем
    const toggle = el.tagName === 'INPUT' && (el.type === 'checkbox' || el.type === 'radio');
    if (!toggle) ev.preventDefault();
    fn(el, ev);
  });

  // ── Композитный 3D-наклон фойл-открытки без чтения геометрии на каждом кадре ──
  if (typeof document.addEventListener === 'function') {
    const TILT_SEL = '.ys-preview-frame';
    const motionQuery = typeof window.matchMedia === 'function' ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
    let tiltRaf = 0;
    let activeTilt = null;
    let cachedRect = null;
    let lastPtr = null;

    const resetTilt = (el) => {
      if (!el || !el.style || typeof el.style.removeProperty !== 'function') return;
      el.style.removeProperty('--tilt-x');
      el.style.removeProperty('--tilt-y');
      el.style.removeProperty('--glare-x');
      el.style.removeProperty('--glare-y');
    };

    const flushPointer = () => {
      tiltRaf = 0;
      if (activeTilt && activeTilt.isConnected === false) {
        resetTilt(activeTilt);
        activeTilt = null;
        cachedRect = null;
      }
      const ev = lastPtr;
      if (!ev || !ev.target || typeof ev.target.closest !== 'function') return;
      const tiltEl = ev.target.closest(TILT_SEL);
      if (activeTilt !== tiltEl) {
        if (activeTilt) resetTilt(activeTilt);
        activeTilt = tiltEl || null;
        cachedRect = (tiltEl && typeof tiltEl.getBoundingClientRect === 'function') ? tiltEl.getBoundingClientRect() : null;
      } else if (tiltEl && !cachedRect && typeof tiltEl.getBoundingClientRect === 'function') {
        cachedRect = tiltEl.getBoundingClientRect();
      }
      if (!tiltEl || !tiltEl.style || (motionQuery && motionQuery.matches) || document.documentElement.getAttribute('data-festive') === 'calm') return;
      const rect = cachedRect;
      if (rect && rect.width > 0 && rect.height > 0) {
        const nx = Math.max(-0.5, Math.min(0.5, (ev.clientX - rect.left) / rect.width - 0.5));
        const ny = Math.max(-0.5, Math.min(0.5, (ev.clientY - rect.top) / rect.height - 0.5));
        tiltEl.style.setProperty('--tilt-x', `${(-ny * 7).toFixed(2)}deg`);
        tiltEl.style.setProperty('--tilt-y', `${(nx * 7).toFixed(2)}deg`);
        tiltEl.style.setProperty('--glare-x', `${((nx + 0.5) * 100).toFixed(1)}%`);
        tiltEl.style.setProperty('--glare-y', `${((ny + 0.5) * 100).toFixed(1)}%`);
      }
    };

    const invalidateTiltRect = () => {
      cachedRect = null;
      if (activeTilt && activeTilt.isConnected === false) {
        resetTilt(activeTilt);
        activeTilt = null;
      }
    };

    document.addEventListener('pointermove', (ev) => {
      if (ev.pointerType && ev.pointerType !== 'mouse' && ev.pointerType !== 'pen') return;
      const ysRoot = App.byId('year-summary-root');
      if (!activeTilt && (!ysRoot || !ysRoot.classList || ysRoot.classList.contains('hidden'))) return;
      lastPtr = ev;
      if (!tiltRaf && typeof requestAnimationFrame === 'function') {
        tiltRaf = requestAnimationFrame(flushPointer);
      }
    }, { passive: true });

    document.addEventListener('pointerout', (ev) => {
      if (ev.relatedTarget) return;
      if (tiltRaf && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(tiltRaf);
        tiltRaf = 0;
      }
      if (activeTilt) resetTilt(activeTilt);
      activeTilt = null;
      cachedRect = null;
    });

    if (typeof window.addEventListener === 'function') {
      window.addEventListener('resize', invalidateTiltRect, { passive: true });
    }
    document.addEventListener('scroll', invalidateTiltRect, { passive: true, capture: true });
  }

  // ── Маршруты: #/home, #/settings, #/details/disk … ──
  const ROUTE_ORDER = ['home', 'upload', 'people', 'settings', 'links', 'sort', 'help', 'support'];
  let screenEnterTimer = null;
  let navPillReady = false;
  let navResizeTimer = null;

  function routeEnterDir(prev, next) {
    if ((next === 'details' || next === 'setup') && prev !== 'details' && prev !== 'setup') return 'in';
    if ((prev === 'details' || prev === 'setup') && next === 'home') return 'back';
    const pi = ROUTE_ORDER.indexOf(prev);
    const ni = ROUTE_ORDER.indexOf(next);
    if (pi >= 0 && ni >= 0 && ni < pi) return 'up';
    return 'down';
  }

  function triggerScreenEnter(el, dir) {
    clearTimeout(screenEnterTimer);
    screenEnterTimer = null;
    if (typeof document.querySelectorAll === 'function') {
      for (const s of document.querySelectorAll('.screen')) {
        if (s && s.classList) s.classList.remove('screen-enter');
        if (s && s.dataset) delete s.dataset.enter;
      }
    }
    if (!el || !el.classList) return;
    if (el.dataset) el.dataset.enter = dir;
    el.classList.add('screen-enter');
    screenEnterTimer = setTimeout(() => {
      screenEnterTimer = null;
      if (el.classList) el.classList.remove('screen-enter');
      if (el.dataset) delete el.dataset.enter;
    }, 360);
  }

  function syncNavPill(activeLink, animate) {
    const nav = App.byId('tabs');
    if (!nav || !activeLink || !nav.classList) return;
    const h = activeLink.offsetHeight || 0;
    const y = activeLink.offsetTop || 0;
    if (!h) return;
    let pill = typeof nav.querySelector === 'function' ? nav.querySelector('.nav-pill') : null;
    if (!pill && typeof document.createElement === 'function' && typeof nav.prepend === 'function') {
      pill = document.createElement('span');
      pill.className = 'nav-pill';
      pill.setAttribute('aria-hidden', 'true');
      nav.prepend(pill);
    }
    if (!pill || !pill.style) return;
    nav.classList.add('has-pill');
    if (!animate || !navPillReady) {
      if (pill.classList) pill.classList.add('no-anim');
      pill.style.height = `${h}px`;
      pill.style.transform = `translate3d(0,${y}px,0)`;
      navPillReady = true;
      const clearNoAnim = () => {
        if (pill.classList) pill.classList.remove('no-anim');
      };
      if (typeof requestAnimationFrame === 'function') requestAnimationFrame(clearNoAnim);
      else setTimeout(clearNoAnim, 0);
    } else {
      if (pill.classList) pill.classList.remove('no-anim');
      pill.style.height = `${h}px`;
      pill.style.transform = `translate3d(0,${y}px,0)`;
    }
  }

  if (typeof window.addEventListener === 'function') {
    window.addEventListener('resize', () => {
      clearTimeout(navResizeTimer);
      navResizeTimer = setTimeout(() => {
        navResizeTimer = null;
        const active = typeof document.querySelector === 'function' ? document.querySelector('#tabs a.active') : null;
        if (active) syncNavPill(active, false);
      }, 100);
    });
  }

  App.go = (hash) => { if (location.hash !== hash) location.hash = hash; else App.route(); };
  App.route = () => {
    const prevRoute = App.state.route;
    const parts = (location.hash || '#/home').replace(/^#\/?/, '').split('/');
    const route = Object.prototype.hasOwnProperty.call(App.screens, parts[0]) ? parts[0] : 'home';
    const params = { source: parts[1] || '' };
    App.state.route = route;
    App.state.params = params;
    if (prevRoute && prevRoute !== route) {
      const prevScreen = App.screens[prevRoute];
      if (prevScreen && prevScreen._mounted && prevScreen.hide) prevScreen.hide();
    }
    let activeEl = null;
    for (const [name, screen] of Object.entries(App.screens)) {
      const el = App.byId(`screen-${name}`);
      if (!el) continue;
      const active = name === route;
      el.classList.toggle('hidden', !active);
      if (active) {
        activeEl = el;
        if (!screen._mounted) { screen.mount(el); screen._mounted = true; }
        if (screen.show) screen.show(params);
        if (App.state.status) screen.update(App.state.status, params);
      }
    }
    if (prevRoute && prevRoute !== route && activeEl) {
      triggerScreenEnter(activeEl, routeEnterDir(prevRoute, route));
    }
    let activeTab = null;
    for (const a of document.querySelectorAll('#tabs a')) {
      const tabRoute = a.dataset.route;
      const owner = route === 'details' || route === 'setup' ? 'home' : route;
      const on = tabRoute === owner;
      if (on) activeTab = a;
      a.classList.toggle('active', on);
      if (on) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    }
    syncNavPill(activeTab, !!(prevRoute && prevRoute !== route));
    if (activeTab && typeof window.innerWidth === 'number' && window.innerWidth <= 1023
        && typeof activeTab.scrollIntoView === 'function') {
      activeTab.scrollIntoView({ inline: 'nearest', block: 'nearest' });
    }
    window.scrollTo({ top: 0 });
  };
  window.addEventListener('hashchange', App.route);

  // ── Опрос статуса ──
  let pollTimer = null;
  let pollWaitMs = 0;
  let pollReschedule = null;
  let inFlight = false;
  let again = false;
  App.refresh = async () => {
    // Просьба обновить во время запроса (кнопка только что что-то поменяла) не теряется:
    // ответ, который уже в пути, мог устареть — вместо него сразу спрашиваем снова
    if (inFlight) { again = true; return; }
    inFlight = true;
    try {
      const url = '/api/status' + (App.demo ? `?demo=${encodeURIComponent(App.demo)}` : '');
      const prev = App.state.status;
      let res;
      do {
        again = false;
        // Первая проверка ключа у Яндекса держит ответ до 35 секунд; дольше — программа зависла
        res = await App.api.get(url, 45000);
        if (again) continue;
        App.state.offline = !res.ok;
        if (res.ok) {
          App.state.status = res.data;
          if (App.reloadIfUpdated(res.data)) return;
        }
        App.watchRestart(res.ok ? res.data : null);
        App.render();
      } while (again);
      if (pollReschedule) {
        const want = pollDelayMs();
        if (want < pollWaitMs) pollReschedule(want);
      }
      // Метка в названии вкладки и уведомление о смене состояния (components.js);
      // сбой здесь не должен остановить опрос
      try {
        if (App.watchStatus) App.watchStatus(res.ok ? prev : null, res.ok ? res.data : null, App.state.offline);
      } catch (e) {
        console.warn('уведомления', e);
      }
    } finally {
      inFlight = false;
    }
  };
  // ── Программу обновили: страница перезагружается за новой версией. Пока сервер
  //    перезапускается — понятный экран вместо «Программа не отвечает» ──
  const restart = { since: 0, job: null };
  App.reloadIfUpdated = (s) => {
    const v = s && s.app_version;
    if (!v || !App.version || v === App.version || App.demo) return false;
    let tried = '';
    try { tried = sessionStorage.getItem('yadisk-reloaded-for') || ''; } catch (e) { /* без хранилища */ }
    if (tried === v) return false;  // уже перезагружались ради этой версии — по кругу не ходим
    try { sessionStorage.setItem('yadisk-reloaded-for', v); } catch (e) { /* то же */ }
    location.reload();
    return true;
  };
  App.watchRestart = (s) => {
    if (s) {
      const job = s.update_job;
      if (job && job.state === 'restarting') {
        restart.job = job;
        if (!restart.since) restart.since = Date.now();
      } else {
        restart.since = 0;
      }
    }
    const el = App.byId('update-overlay');
    if (!el) return;
    const show = !s && restart.since > 0;
    el.classList.toggle('hidden', !show);
    if (!show) return;
    // Полторы минуты без ответа — новая версия сама не поднялась
    const late = Date.now() - restart.since > 90 * 1000;
    const job = restart.job || {};
    el.classList.toggle('late', late);
    App.text(App.byId('update-overlay-title'), late ? 'Программа не запустилась сама' : 'Перезапускаю программу');
    App.text(App.byId('update-overlay-text'), late
      ? 'Если программа открылась в новой вкладке браузера, работайте в ней. Если нет — посмотрите в чёрное окно ' +
        `программы, а если оно закрылось, запустите ${job.launcher || 'webui.bat'} снова: всё скачанное, ключ и ` +
        'настройки на месте.'
      : `Новая версия${job.to ? ` ${job.to}` : ''} установлена. Страница обновится сама через несколько секунд.`);
  };
  App.render = () => {
    const s = App.state.status;
    if (App.renderHeader) App.renderHeader(s, App.state.offline);
    const screen = App.screens[App.state.route];
    if (screen && screen._mounted) {
      if (s) screen.update(s, App.state.params);
      else if (App.state.offline && App.state.route === 'home') screen.update({}, App.state.params);
    }
  };
  // ── «Нас поддерживают»: список ведёт автор на GitHub, программа держит его час ──
  App.supporters = null;
  App.supportersError = null;
  App.loadSupporters = async (force = false) => {
    App.supportersError = null;
    const qs = [];
    if (App.demo) qs.push('demo=1');
    else if (force) qs.push('refresh=1');
    const url = '/api/supporters' + (qs.length ? `?${qs.join('&')}` : '');
    const res = await App.api.get(url);
    if (res.ok) {
      App.supporters = res.data;
    } else {
      App.supportersError = res.error || 'Не получилось загрузить список';
    }
    App.render();
    return !!res.ok;
  };

  function pollDelayMs() {
    if (document.hidden) return 20000;
    const s = App.state.status;
    if (!s) return 1500;
    const r = s.rescue || {};
    const srcActive = Object.values(r.sources || {}).some(
      (x) => x && (x.state === 'checking' || x.state === 'listing' || x.state === 'downloading')
    );
    const taskActive = Object.values(s.tasks || {}).some((t) => t && t.running);
    const job = s.update_job;
    const jobActive = !!(job && (job.state === 'running' || job.state === 'restarting'));
    const pplActive = !!(App.state.route === 'people' && App.People && App.People.s && App.People.s.statusData && App.People.s.statusData.running);
    const uploadActive = !!(typeof App.uploadRunning === 'function' && App.uploadRunning());
    const active = !!(
      r.running ||
      r.state === 'running' ||
      r.state === 'listing' ||
      r.state === 'checking' ||
      srcActive ||
      taskActive ||
      (s.links && s.links.running) ||
      jobActive ||
      pplActive ||
      uploadActive
    );
    return active ? 1500 : 6000;
  }

  App.startPolling = () => {
    const schedule = (delayMs) => {
      clearTimeout(pollTimer);
      pollWaitMs = typeof delayMs === 'number' ? delayMs : pollDelayMs();
      pollTimer = setTimeout(tick, pollWaitMs);
    };
    const tick = async () => {
      // Ошибка в отрисовке одного экрана не должна останавливать опрос — иначе всё замирает до перезагрузки
      try { await App.refresh(); } catch (e) { console.error(e); }
      schedule();
    };
    pollReschedule = schedule;
    if (!App._pollVisBound && typeof document.addEventListener === 'function') {
      App._pollVisBound = true;
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden && pollTimer) schedule();
      });
    }
    clearTimeout(pollTimer);
    tick();
  };
})();
