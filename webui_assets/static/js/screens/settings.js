/* Настройки: доступ, что скачивать (источники, типы, папки Диска), дополнительно, опасная зона. */
(function () {
  'use strict';
  const App = window.App;
  const { esc, fmt, byId } = App;

  let counts = { disk: null, unlim: null };
  let formDirty = false;

  // Выбор папок Диска. Живёт отдельно от paintWhat: дерево меняется только по действиям
  // человека, опрос статуса его не перерисовывает
  const ROOT = 'disk:/';
  const picker = {
    mode: 'all',            // all — весь Диск, some — только выбранные папки
    selected: new Set(),    // явно отмеченные папки 'disk:/…'
    loaded: new Map(),      // папка → { folders, truncated }
    loading: new Set(),
    errors: new Map(),      // папка → { msg, action }
    expanded: new Set(),
    dirty: false,
    synced: false,
    max: 50,
  };
  const folderLabel = (path) => path.replace(/^disk:\/*/, '') || 'Диск';
  const inside = (path, folder) => path === folder || path.startsWith(`${folder}/`);

  async function loadCounts() {
    const [d, u] = await Promise.all([App.api.get('/api/disk/preview'), App.api.get('/api/unlim/preview')]);
    counts = { disk: d.ok ? d.data : null, unlim: u.ok ? u.data : null };
    // Человек мог уже начать отмечать — его выбор не затираем, числа появятся после сохранения
    if (App.state.status) paintWhat(App.state.status);
  }

  function countFor(cat) {
    let n = 0, b = 0;
    for (const src of ['disk', 'unlim']) {
      const c = counts[src] && counts[src].categories && counts[src].categories[cat];
      if (c) { n += c.count || 0; b += c.bytes || 0; }
    }
    return n ? `${fmt.files(n)} · ${fmt.bytes(b)}` : '';
  }

  // «6 015 файлов · 23,4 ГБ» под названием источника
  function sourceSummary(src) {
    const c = counts[src];
    if (!c || !c.total) return src === 'disk' ? 'ваши папки и файлы' : 'фото и видео, загруженные с телефона';
    const bytes = Object.values(c.categories || {}).reduce((sum, x) => sum + (x.bytes || 0), 0);
    return `${fmt.files(c.total)} · ${fmt.bytes(bytes)}`;
  }

  function paintWhat(s) {
    const st = s.settings || {};
    const labels = st.category_labels || {};
    const locked = !!(s.pipeline && s.pipeline.running) || !!App.state.offline;
    if (formDirty) {
      for (const boxId of ['set-sources', 'set-types']) {
        const boxEl = byId(boxId);
        if (boxEl && typeof boxEl.querySelectorAll === 'function') {
          for (const inp of boxEl.querySelectorAll('input[type=checkbox]')) inp.disabled = locked;
        }
      }
      return;
    }
    const sources = st.sources || ['disk', 'unlim'];
    const cats = st.categories;  // null — всё
    const allChecked = !cats;
    const srcBox = (k, ic, title) => `<label class="check src"><input type="checkbox" data-field="src-${k}" ${
      sources.includes(k) ? 'checked' : ''} ${locked ? 'disabled' : ''}><span class="icon-box">${App.icon(ic)}</span>
      <span><b>${title}</b><span class="tiny">${esc(sourceSummary(k))}</span></span></label>`;
    const catBox = (k) => `<label class="check"><input type="checkbox" data-field="cat" value="${esc(k)}" ${
      allChecked || cats.includes(k) ? 'checked' : ''} ${locked ? 'disabled' : ''}><span><b>${esc(labels[k] || k)}</b>
      <span class="tiny">${esc(countFor(k))}</span></span></label>`;
    App.html(byId('set-sources'), `<div class="checks two">${srcBox('disk', 'hdd', 'Обычный Диск')}${
      srcBox('unlim', 'phone', 'Безлимит (фото с телефона)')}</div>`);
    App.html(byId('set-types'), `<div class="checks types">${Object.keys(labels).map(catBox).join('')}</div>`);
  }

  // Забыть несохранённые галочки «Что скачивать»: следующая отрисовка покажет сохранённое
  function discardChecks() {
    formDirty = false;
    App.forgetHtml(byId('set-sources'));
    App.forgetHtml(byId('set-types'));
  }

  // Полоса «Есть несохранённые изменения» — только когда что-то поменяли
  function paintSavebar() {
    const bar = byId('set-savebar');
    if (bar) bar.classList.toggle('hidden', !(formDirty || picker.dirty));
  }

  // ── Папки Диска ──

  async function loadFolder(path) {
    if (picker.loaded.has(path) || picker.loading.has(path)) return;
    picker.loading.add(path);
    picker.errors.delete(path);
    const res = await App.api.get(`/api/disk/folders?path=${encodeURIComponent(path)}${App.demo ? '&demo=1' : ''}`);
    picker.loading.delete(path);
    if (res.ok) picker.loadedAt = Date.now();
    if (res.ok) picker.loaded.set(path, { folders: res.data.folders || [], truncated: !!res.data.truncated });
    else picker.errors.set(path, { msg: res.error, action: res.data && res.data.action });
    paintFolders();
  }

  function summaryHtml() {
    const sel = [...picker.selected].sort((a, b) => a.localeCompare(b, 'ru'));
    if (!sel.length) return '<span>Пока ничего не выбрано — отметьте папки ниже.</span>';
    return `<span>Выбрано: <b>${fmt.num(sel.length)}</b> ${fmt.plural(sel.length, 'папка', 'папки', 'папок')}</span>` +
      sel.map((p) => `<span class="folder-chip">${App.icon('folder')}<span class="name">${esc(folderLabel(p))}</span>` +
        `<button type="button" data-action="folder-unpick" data-path="${esc(p)}" title="Убрать из выбора" ` +
        `aria-label="Убрать «${esc(folderLabel(p))}» из выбора">${App.icon('x')}</button></span>`).join('');
  }

  function noteRow(depth, html, cls = '') {
    return `<div class="tree-note ${cls}" style="--depth:${depth}">${html}</div>`;
  }

  function treeHtml(path, depth) {
    const err = picker.errors.get(path);
    if (err) {
      const btn = err.action === 'token'
        ? `<button type="button" class="small" data-action="go-access" data-field="token">${App.icon('key')}Указать ключ доступа</button>`
        : `<button type="button" class="small" data-action="folders-reload" data-path="${esc(path)}">${App.icon('refresh')}Повторить</button>`;
      return noteRow(depth, `${App.icon('alert')}<span>${esc(err.msg || 'Не получилось')}</span>${btn}`, 'err');
    }
    const node = picker.loaded.get(path);
    if (!node) return noteRow(depth, `<span class="spin"></span><span>Загружаю папки…</span>`);
    if (!node.folders.length) {
      return noteRow(depth, depth ? 'Внутри нет папок' : 'На Диске нет папок — выберите «Весь Диск»');
    }
    let out = '';
    for (const f of node.folders) {
      const covered = [...picker.selected].some((p) => p !== f.path && inside(f.path, p));
      const checked = covered || picker.selected.has(f.path);
      const partial = !checked && [...picker.selected].some((p) => p.startsWith(`${f.path}/`));
      const open = picker.expanded.has(f.path);
      const badge = f.shared ? `<span class="badge violet" title="${f.owned
        ? 'Вы дали доступ к этой папке другим людям' : 'К этой папке вам дал доступ другой человек'}">общая</span>` : '';
      out += `<div class="tree-row" style="--depth:${depth}">
        <button type="button" class="twist" data-action="folder-expand" data-path="${esc(f.path)}" aria-expanded="${open}"
          aria-label="${open ? 'Свернуть' : 'Раскрыть'} «${esc(f.name)}»">${App.icon('chevron')}</button>
        <label><input type="checkbox" class="cbx" data-field="folder" value="${esc(f.path)}" ${checked ? 'checked' : ''}
          ${covered ? 'disabled' : ''} ${partial ? 'data-partial="1"' : ''}>${App.icon('folder', 'fold')}
          <span class="name">${esc(f.name)}</span>${badge}</label></div>`;
      if (open) out += treeHtml(f.path, depth + 1);
    }
    if (node.truncated) out += noteRow(depth, 'Показаны не все папки — в этой папке очень много файлов');
    return out;
  }

  function paintFolders() {
    const root = byId('set-folders');
    if (!root) return;
    for (const r of root.querySelectorAll('[data-field="folders-mode"]')) r.checked = r.value === picker.mode;
    root.querySelector('[data-field="folders-picker"]').classList.toggle('hidden', picker.mode !== 'some');
    if (picker.mode !== 'some') return;
    // Дерево перерисовывается целиком — возвращаем фокус туда, где он был
    const active = document.activeElement;
    const tree = root.querySelector('[data-field="folders-tree"]');
    const focus = active && tree.contains(active)
      ? { kind: active.dataset.action || active.dataset.field, path: active.dataset.path || active.value } : null;
    App.html(root.querySelector('[data-field="folders-summary"]'), summaryHtml());
    tree.innerHTML = treeHtml(ROOT, 0);
    for (const box of tree.querySelectorAll('[data-partial="1"]')) box.indeterminate = true;
    if (focus) {
      const el = [...tree.querySelectorAll('[data-path], [data-field="folder"]')].find((x) =>
        (x.dataset.action || x.dataset.field) === focus.kind && (x.dataset.path || x.value) === focus.path);
      if (el) el.focus();
    }
  }

  function syncFolders(st) {
    if (picker.synced || picker.dirty) return;
    picker.synced = true;
    const saved = st.disk_folders || [];
    picker.max = st.max_disk_folders || 50;
    picker.mode = saved.length ? 'some' : 'all';
    picker.selected = new Set(saved);
    // Раскрываем путь к немногим выбранным папкам, чтобы отметки было видно в дереве
    if (saved.length <= 5) {
      for (const p of saved) {
        const parts = folderLabel(p).split('/');
        for (let i = 1; i < parts.length; i++) picker.expanded.add(`disk:/${parts.slice(0, i).join('/')}`);
      }
    }
    if (picker.mode === 'some') {
      loadFolder(ROOT);
      for (const p of picker.expanded) loadFolder(p);
    }
    paintFolders();
  }

  function onFoldersChange(ev) {
    const input = ev.target;
    if (input.dataset.field === 'folders-mode') {
      picker.mode = input.value;
      picker.dirty = true;
      if (picker.mode === 'some') loadFolder(ROOT);
      paintFolders();
      paintSavebar();
      return;
    }
    if (input.dataset.field !== 'folder') return;
    const path = input.value;
    if (input.checked) {
      // Отмеченная папка скачается целиком: отмеченные внутри неё уже не нужны
      const rest = [...picker.selected].filter((p) => !inside(p, path));
      if (rest.length + 1 > picker.max) {
        input.checked = false;
        App.toast(`Можно выбрать не больше ${picker.max} папок — отметьте папки уровнем выше`, 'err');
        return;
      }
      picker.selected = new Set([...rest, path]);
    } else {
      picker.selected.delete(path);
    }
    picker.dirty = true;
    paintFolders();
    paintSavebar();
  }

  function formatUpdateMeta(s) {
    const cur = s.app_version || '';
    const u = s.update;
    const meta = s.update_meta || {};
    if (u && u.latest) return `Сейчас версия ${cur}. Вышла новая версия ${u.latest} — нажмите «Обновить программу» выше.`;
    if (meta.busy) return `Сейчас версия ${cur}. Проверяю обновления на GitHub…`;
    if (meta.checked_at) {
      const when = fmt.hhmm(meta.checked_at);
      if (meta.last_ok) return `Сейчас версия ${cur}. Проверено в ${when} — у вас последняя версия.`;
      return `Сейчас версия ${cur}. Последняя проверка в ${when}: GitHub не ответил.`;
    }
    return `Сейчас версия ${cur}. Программа сама проверяет новые версии на GitHub раз в 6 часов.`;
  }

  function paintExtra(s) {
    const st = s.settings || {};
    for (const [field, value] of [
      ['gentle', st.gentle], ['previews', st.previews], ['resume', st.resume], ['auto-update', st.auto_update],
      ['portable', st.portable],
    ]) {
      const input = byId('set-root').querySelector(`[data-field="opt-${field}"]`);
      if (input && !input.disabled && document.activeElement !== input) input.checked = !!value;
    }
    paintAutocheck(s);
    const running = !!(s.pipeline && s.pipeline.running);
    for (const btn of byId('set-root').querySelectorAll('[data-danger]')) btn.disabled = running;
    const scBtn = byId('set-shortcut-btn');
    if (scBtn) scBtn.disabled = !!App.state.offline;
    const updBtn = byId('set-update-check-btn');
    if (updBtn) updBtn.disabled = !!App.state.offline || !!(s.update_meta && s.update_meta.busy);
    App.text(byId('set-update-status'), formatUpdateMeta(s));
    App.text(byId('set-danger-note'), running ? 'Сначала остановите скачивание.' : '');
  }

  function paintAutocheck(s) {
    const hours = (s.settings || {}).autocheck_hours || 0;
    for (const btn of byId('set-root').querySelectorAll('[data-action="autocheck-set"]')) {
      const on = Number(btn.dataset.hours) === hours;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
    const a = s.autocheck || {};
    App.text(byId('set-autocheck-note'), !hours ? ''
      : a.note ? `${a.note}.`
        : a.next_at ? `Следующая проверка — ${fmt.day(a.next_at)} в ${fmt.hhmm(a.next_at)}.`
          : 'Сейчас идёт скачивание — список обновится сам.');
  }

  // «Следить с телефона»: ссылку и QR-код спрашиваем отдельно — в /api/status секретной ссылки нет
  let phone = null;
  let phoneHost = '';
  let phoneAsked = '';
  async function loadPhone() {
    const res = await App.api.get('/api/phone');
    if (!res.ok) return;
    phone = res.data;
    paintPhone();
  }

  function phoneLink() {
    const links = (phone && phone.links) || [];
    return links.find((x) => x.host === phoneHost) || links[0] || null;
  }

  function paintPhone() {
    const box = byId('set-phone');
    if (!box || !phone) return;
    const input = byId('set-root').querySelector('[data-field="opt-phone"]');
    if (input && !input.disabled) input.checked = !!phone.on;
    const link = phoneLink();
    const others = (phone.links || []).filter((x) => x !== link);
    box.classList.toggle('hidden', !phone.on && !phone.error);
    App.html(box, phone.error ? `<p class="small err-text">${esc(phone.error)}</p>`
      : !phone.on ? ''
        : !link ? '<p class="small">Компьютер сейчас не подключён к домашней сети. Подключите его к роутеру — здесь появится код.</p>'
          : `<div class="qr"><svg viewBox="0 0 ${link.size} ${link.size}" role="img" aria-label="QR-код со ссылкой на страницу" shape-rendering="crispEdges">
              <path fill="#fff" d="M0 0h${link.size}v${link.size}h-${link.size}z"/><path fill="#000" d="${esc(link.path)}"/></svg></div>
            <div class="phone-text"><p><b>Наведите камеру телефона на код</b> и откройте ссылку. Телефон и компьютер должны быть
                в одной домашней сети, не в гостевой.</p>
              <p class="small muted">${/Windows/.test(navigator.userAgent || '')
    ? 'Windows может спросить, разрешить ли Python доступ к сети, — нажмите «Разрешить». ' : ''
}Ссылка работает, пока программа открыта. Выключите переключатель — и она перестанет открываться навсегда.</p>
              <div class="row"><button type="button" class="small" data-action="phone-copy">${App.icon('link')}Скопировать ссылку</button>
                <span class="small muted">${phone.seen_at ? `Телефон открывал страницу ${fmt.day(phone.seen_at)} в ${fmt.hhmm(phone.seen_at)}`
    : 'С телефона страницу ещё не открывали'}</span></div>
              ${others.length ? `<p class="small muted">Не открывается? Попробуйте код с другим адресом компьютера: ${others.map((x) =>
    `<button type="button" class="link" data-action="phone-host" data-host="${esc(x.host)}">${esc(x.host)}</button>`).join(', ')}</p>` : ''}</div>`);
  }

  // «Запускать вместе с компьютером»: включено или нет, говорит сам ярлык в автозагрузке
  function paintAutostart(a) {
    byId('set-autostart').classList.toggle('hidden', !a.supported);
    const input = byId('set-root').querySelector('[data-field="opt-autostart"]');
    if (!input.disabled) input.checked = !!a.enabled;
    const hint = byId('set-autostart-hint');
    hint.classList.toggle('hidden', !a.blocked);
    App.html(hint, a.blocked ? `${App.icon('info')}<span>Windows сейчас не запускает программу: её автозагрузка выключена
      в Диспетчере задач. Откройте его, найдите раздел «Автозагрузка» и включите там «Бэкап Яндекс.Диска».</span>` : '');
  }
  async function loadAutostart() {
    const res = await App.api.get('/api/autostart');
    if (res.ok && res.data) paintAutostart(res.data);
  }

  // Страницу открыли с телефона или она включилась вместе с программой — перечитать подробности
  function syncPhone(s) {
    const mark = JSON.stringify(s.phone || {});
    if (mark === phoneAsked) return;
    phoneAsked = mark;
    loadPhone();
  }

  let revealAccessTimer = null;
  let revealFoldersTimer = null;
  let watchTimer = null;

  // Раскрыть строку «Доступа» или показать папки — куда позвала кнопка (go-access, go-folders)
  function reveal() {
    const focus = App.pendingAccessFocus;
    App.pendingAccessFocus = null;
    if (focus) {
      clearTimeout(revealAccessTimer);
      revealAccessTimer = setTimeout(() => {
        revealAccessTimer = null;
        if (App.state.route !== 'settings') return;
        const accessEl = byId('set-access');
        if (!accessEl) return;
        App.Access.open(accessEl, focus);
        const row = accessEl.querySelector(`[data-row="${focus}"]`);
        if (row) row.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }, 50);
    }
    if (App.pendingSetting) {
      const id = App.pendingSetting;
      App.pendingSetting = null;
      setTimeout(() => {
        const row = App.state.route === 'settings' && byId(id);
        if (!row) return;
        row.scrollIntoView({ behavior: 'smooth', block: 'center' });
        const control = row.querySelector('.active') || row.querySelector('button,input');
        if (control) control.focus({ preventScroll: true });
      }, 50);
    }
    if (App.pendingFoldersFocus) {
      App.pendingFoldersFocus = false;
      clearTimeout(revealFoldersTimer);
      revealFoldersTimer = setTimeout(() => {
        revealFoldersTimer = null;
        if (App.state.route !== 'settings') return;
        const foldersEl = byId('set-folders');
        if (foldersEl) foldersEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }, 50);
    }
  }

  // Уведомления: переключатель включён, только если и человек включил, и браузер разрешил
  const TAB_HINT = 'Без уведомлений подскажет название вкладки: «● Нужно действие» или «✓ Готово».';
  const NOTIFY_HINTS = {
    denied: 'Браузер запретил этой странице уведомления. Чтобы разрешить, нажмите на значок слева от адреса ' +
      `страницы, включите там «Уведомления» и нажмите на переключатель ещё раз. ${TAB_HINT}`,
    unsupported: `Этот браузер не показывает уведомления — подойдут Chrome, Edge, Яндекс Браузер или Firefox. ${TAB_HINT}`,
    insecure: 'Уведомления работают, когда программа открыта по адресу 127.0.0.1 или localhost.',
  };
  let notifyAsking = false;  // браузер показывает вопрос — флажок не трогаем
  function paintNotify() {
    const input = byId('set-root').querySelector('[data-field="opt-notify"]');
    const st = App.notify.status();
    if (!notifyAsking && document.activeElement !== input) input.checked = App.notify.enabled();
    input.disabled = st === 'unsupported' || st === 'insecure';
    // Перерисовываем, только когда ответ браузера сменился: опрос идёт каждые 1,5 с
    const hint = byId('set-notify-hint');
    if (hint.dataset.state === st) return;
    hint.dataset.state = st;
    const text = NOTIFY_HINTS[st];
    hint.innerHTML = text ? `${App.icon('info')}<span>${esc(text)}</span>` : '';
    hint.classList.toggle('hidden', !text);
  }

  const SECTIONS = [['set-sec-access', 'Доступ'], ['set-sec-what', 'Что скачивать'],
    ['set-sec-extra', 'Дополнительно'], ['set-sec-danger', 'Если что-то не так']];
  let observer = null;
  let visibleSections = new Set();
  let jumpLockUntil = 0;
  let jumpHiEl = null;
  let jumpHiTimer = null;
  let scrollWatching = false;
  let activeSectionId = '';

  function setActiveSection(id) {
    if (!id || activeSectionId === id) return;
    activeSectionId = id;
    for (const btn of document.querySelectorAll('#set-nav button')) {
      btn.classList.toggle('active', btn.dataset.target === id);
    }
  }

  function clearJumpHi() {
    clearTimeout(jumpHiTimer);
    jumpHiTimer = null;
    if (jumpHiEl && jumpHiEl.classList) jumpHiEl.classList.remove('jump-hi');
    jumpHiEl = null;
  }

  function syncActiveSection() {
    if (Date.now() < jumpLockUntil) return;
    const docEl = document.documentElement;
    const docH = (docEl && docEl.scrollHeight) || 0;
    const winH = window.innerHeight || 0;
    const scrollY = window.scrollY || 0;
    if (scrollY > 0 && docH > 0 && winH + scrollY >= docH - 8) {
      setActiveSection(SECTIONS[SECTIONS.length - 1][0]);
      return;
    }
    for (const [id] of SECTIONS) {
      if (visibleSections.has(id)) {
        setActiveSection(id);
        return;
      }
    }
  }

  function onScroll() {
    if (typeof window !== 'undefined' && window.innerWidth && window.innerWidth < 1280) return;
    syncActiveSection();
  }

  // Подсветка раздела в оглавлении слева — того, что сейчас на экране
  function watchSections() {
    if (observer || typeof IntersectionObserver === 'undefined' || App.state.route !== 'settings') return;
    visibleSections.clear();
    observer = new IntersectionObserver((entries) => {
      for (const e of entries) {
        if (e.isIntersecting) visibleSections.add(e.target.id);
        else visibleSections.delete(e.target.id);
      }
      syncActiveSection();
    }, { rootMargin: '-15% 0px -70% 0px' });
    for (const [id] of SECTIONS) {
      const sec = byId(id);
      if (sec) observer.observe(sec);
    }
    if (!scrollWatching && typeof window.addEventListener === 'function') {
      window.addEventListener('scroll', onScroll, { passive: true });
      scrollWatching = true;
    }
  }

  function stopWatchingSections() {
    clearTimeout(watchTimer);
    watchTimer = null;
    clearTimeout(revealAccessTimer);
    revealAccessTimer = null;
    clearTimeout(revealFoldersTimer);
    revealFoldersTimer = null;
    clearJumpHi();
    visibleSections.clear();
    jumpLockUntil = 0;
    activeSectionId = '';
    if (observer) {
      observer.disconnect();
      observer = null;
    }
    if (scrollWatching && typeof window.removeEventListener === 'function') {
      window.removeEventListener('scroll', onScroll);
      scrollWatching = false;
    }
  }

  App.screens.settings = {
    mount(el) {
      const head = (title, sub) => `<div class="sec-head"><h2>${title}</h2>${sub ? `<p>${sub}</p>` : ''}</div>`;
      el.innerHTML = `<div class="page-head"><h1>Настройки</h1>
          <p>Доступ к Диску, папка на компьютере и что именно скачивать. Менять можно в любой момент.</p></div>
        <div id="set-update"></div>
        <div class="settings-layout" id="set-root">
          <nav class="settings-nav" id="set-nav" aria-label="Разделы настроек">${SECTIONS.map(([id, label], i) =>
            `<button type="button" class="${i ? '' : 'active'}" data-action="settings-jump" data-target="${id}">${label}</button>`).join('')}</nav>
          <div class="settings-main">
            <section id="set-sec-access">${head('Доступ', 'Чем программа заходит на Диск и куда кладёт файлы. Всё хранится только на этом компьютере.')}
              <div class="card" id="set-access"></div></section>
            <section id="set-sec-what">${head('Что скачивать', 'Откуда и какие файлы сохранять. По умолчанию программа качает всё.')}
              <div class="card">
                <p class="tiny" id="set-what-note"></p>
                <div class="panel-sec" id="set-what"><div class="section-title">Источники</div><div id="set-sources"></div></div>
                <div class="panel-sec folders" id="set-folders">
                  <div class="section-title">Папки Диска</div>
                  <fieldset class="bare" data-field="folders-set">
                    <legend class="sr-only">Какие папки Диска скачивать</legend>
                    <div class="checks two">
                      <label class="check"><input type="radio" name="folders-mode" value="all" data-field="folders-mode">
                        <span><b>Весь Диск</b><span class="tiny">все папки и файлы, и общие тоже</span></span></label>
                      <label class="check"><input type="radio" name="folders-mode" value="some" data-field="folders-mode">
                        <span><b>Только выбранные папки</b><span class="tiny">отметьте нужные ниже</span></span></label>
                    </div>
                    <div class="hidden" data-field="folders-picker">
                      <div class="folder-box">
                        <div class="folders-summary" data-field="folders-summary"></div>
                        <div class="tree" data-field="folders-tree"></div>
                      </div>
                      <p class="tiny" style="margin-top:10px">Значок «общая» — папка из общего доступа. На компьютере папки
                        будут разложены так же, как на Диске.</p>
                    </div>
                  </fieldset>
                  <p class="tiny" data-field="folders-off"></p>
                </div>
                <div class="panel-sec" id="set-what-types">
                  <div class="row" style="justify-content:space-between;margin-bottom:12px">
                    <div class="section-title" style="margin:0">Типы файлов</div>
                    <button type="button" class="link" data-action="settings-all" id="set-all">Отметить всё</button></div>
                  <div id="set-types"></div>
                  <p class="tiny" style="margin-top:12px">Это только фильтр скачивания: файлы лягут в те же папки, что на Диске.
                    В общие папки «Фото», «Документы» и другие их собирает только «Сортировка» — если вы сами её запустите.</p>
                </div>
              </div>
              <div class="savebar hidden" id="set-savebar" role="region" aria-label="Несохранённые изменения" style="margin-top:16px">
                <p><span class="dot wait"></span>Есть несохранённые изменения</p>
                <div class="row"><button type="button" data-action="settings-reset">Отменить</button>
                  <button type="button" class="primary" data-action="settings-save-what" id="set-save">Сохранить</button></div>
              </div>
            </section>
            <section id="set-sec-extra">${head('Дополнительно', 'Обычно менять ничего не нужно. Переключатели сохраняются сразу.')}
              <div class="card">
                <div class="switch"><div><b>Сообщать, когда всё скачается или понадобится ваше действие</b>
                    <p>Браузер покажет уведомление, даже если вкладка свёрнута: что всё скачано или что программе
                    нужен новый ключ, доступ к Безлимиту или место на диске. Работает, пока вкладка с программой открыта.</p>
                    <p class="switch-hint hidden" id="set-notify-hint"></p></div>
                  <input type="checkbox" data-field="opt-notify" data-action="notify-toggle"
                    aria-label="Сообщать, когда всё скачается или понадобится ваше действие"></div>
                <div class="switch"><div><b>Следить с телефона</b>
                    <p>Страница для домашней сети: процент, сколько скачано и сколько осталось. Только посмотреть —
                    файлов, логина и кнопок на ней нет.</p></div>
                  <input type="checkbox" data-field="opt-phone" data-action="phone-toggle" aria-label="Следить с телефона" aria-controls="set-phone"></div>
                <div class="phone-box hidden" id="set-phone"></div>
                <div class="switch"><div><b>Бережный режим</b>
                    <p>Вдвое меньше одновременных скачиваний: остальным в доме достанется больше интернета, но
                    скачивание пойдёт дольше. Включите, если Яндекс часто отвечает «слишком много запросов» или из-за
                    скачивания тормозит интернет. Если скачивание уже идёт, режим заработает, когда вы нажмёте
                    на Главной «Остановить», а потом «Продолжить».</p></div>
                  <input type="checkbox" data-field="opt-gentle" data-action="settings-toggle" data-option="gentle" aria-label="Бережный режим"></div>
                <div class="switch"><div><b>Сохранять уменьшенные копии фото, пока оригинал недоступен</b>
                    <p>Копия до 1280 пикселей ляжет в папку «_превью». Оригинал докачается сам, когда Яндекс его отдаст, —
                    тогда копия удалится.</p></div>
                  <input type="checkbox" data-field="opt-previews" data-action="settings-toggle" data-option="previews" aria-label="Страховочные превью фото"></div>
                <div class="switch"><div><b>Продолжать скачивание после перезапуска</b>
                    <p>Если программу закрыли посреди скачивания или компьютер перезагрузился, при следующем запуске
                    она продолжит сама, без кнопки «Продолжить». После «Остановить» программа ждёт вашей команды.</p></div>
                  <input type="checkbox" data-field="opt-resume" data-action="settings-toggle" data-option="resume" aria-label="Продолжать скачивание после перезапуска"></div>
                <div class="switch hidden" id="set-autostart"><div><b>Запускать вместе с компьютером</b>
                    <p>Программа откроется сама, когда вы войдёте в систему, и продолжит скачивание, если оно не закончено.
                    Браузер она не откроет: чтобы увидеть страницу, запустите программу как обычно.</p>
                    <p class="switch-hint hidden" id="set-autostart-hint"></p></div>
                  <input type="checkbox" data-field="opt-autostart" data-action="autostart-toggle" aria-label="Запускать вместе с компьютером"></div>
                <div class="switch choice" id="set-autocheck"><div><b id="set-autocheck-title">Проверять новые файлы автоматически</b>
                    <p>Программа сама запросит у Яндекса свежий список и докачает то, чего ещё нет в папке.
                    Работает, пока программа открыта. <span id="set-autocheck-note"></span></p></div>
                  <div class="seg-tabs" role="group" aria-labelledby="set-autocheck-title">
                    ${[[0, 'Нет'], [6, '6 часов'], [12, '12 часов'], [24, 'Раз в день']].map(([h, label]) =>
    `<button type="button" class="seg-tab" data-action="autocheck-set" data-hours="${h}" aria-pressed="false">${label}</button>`).join('')}
                  </div></div>
                <div class="switch act"><div><b>Обновления программы</b>
                    <p id="set-update-status">Программа сама проверяет новые версии на GitHub раз в 6 часов и показывает плашку обновления.</p></div>
                  <button type="button" class="small" data-action="update-check" id="set-update-check-btn">${App.icon('refresh')}Проверить сейчас</button></div>
                <div class="switch"><div><b>Устанавливать обновления автоматически</b>
                    <p>Когда на GitHub выйдет новая версия и ничего не качается, программа сама скачает обновление,
                    сохранит копию прежней версии и перезапустится. Работает при запуске через ярлык или лаунчер.</p></div>
                  <input type="checkbox" data-field="opt-auto-update" data-action="settings-toggle" data-option="auto_update"
                    aria-label="Устанавливать обновления автоматически"></div>
                <div class="switch"><div><b>Портативный режим</b>
                    <p>Хранить настройки, скачанные файлы и всё необходимое внутри папки программы на этом накопителе.
                    На Windows (а также на дисках ext4/APFS) программа переносится полностью автономно.
                    На флешках exFAT под Linux/macOS системное окружение создаётся на хосте из-за ограничений файловой системы.
                    Действует после перезапуска программы.</p></div>
                  <input type="checkbox" data-field="opt-portable" data-action="portable-toggle"
                    aria-label="Портативный режим"></div>
                <div class="switch act"><div><b>Ярлык на рабочем столе</b>
                    <p>Создаст значок «Бэкап Яндекс.Диска» на рабочем столе — запускать программу можно одним кликом,
                    не открывая папку программы.</p></div>
                  <button type="button" class="small" data-action="create-shortcut" id="set-shortcut-btn">${App.icon('external')}Создать ярлык</button></div>
              </div></section>
            <section id="set-sec-danger">${head('Если что-то пошло не так', 'Нужно редко. Скачанные файлы в папке не удаляются.')}
              <div class="card"><details><summary>Забыть список файлов</summary><div class="body">
                <p class="small">Программа забудет список файлов и при следующем запуске соберёт его заново.
                Скачанные файлы в папке <b>не удаляются</b>, и то, что лежит в папке, второй раз качаться не будет.
                Но файлы, которые вы перенесли из папки в другое место (например, на внешний диск), программа
                скачает заново — она узнает скачанное только по папке.</p>
                <div class="row" style="margin-top:12px">
                  <button type="button" class="danger" data-danger="1" data-action="forget-list" data-source="disk">Забыть список файлов Диска</button>
                  <button type="button" class="danger" data-danger="1" data-action="forget-list" data-source="unlim">Забыть список файлов Безлимита</button>
                </div><p class="tiny" id="set-danger-note"></p></div></details></div></section>
          </div>
        </div>`;
      App.Access.mount(byId('set-access'));
      byId('set-what').addEventListener('change', () => { formDirty = true; paintSavebar(); });
      byId('set-what-types').addEventListener('change', () => { formDirty = true; paintSavebar(); });
      byId('set-folders').addEventListener('change', onFoldersChange);
    },
    show() {
      discardChecks();
      // Несохранённый выбор папок забываем, как и галочки типов; загруженное дерево оставляем
      picker.dirty = false;
      picker.synced = false;
      picker.errors.clear();
      if (Date.now() - (picker.loadedAt || 0) > 5 * 60 * 1000) picker.loaded.clear();  // на Диске могли появиться папки
      paintSavebar();
      paintNotify();
      loadPhone();
      loadAutostart();
      loadCounts();
      clearTimeout(watchTimer);
      watchTimer = setTimeout(() => { watchTimer = null; watchSections(); }, 0);
      reveal();
    },
    hide() {
      stopWatchingSections();
    },
    reveal,
    update(s) {
      App.html(byId('set-update'), App.state.offline ? '' : App.updateBlock(s));
      App.Access.update(byId('set-access'), s);
      paintWhat(s);
      paintExtra(s);
      paintNotify();
      syncPhone(s);
      const st = s.settings || {};
      // Ключ сменили на другой аккаунт — папки прежнего показывать нельзя
      const login = (s.token || {}).login || '';
      if (login && picker.login && picker.login !== login) {
        picker.loaded.clear();
        picker.expanded.clear();
        picker.synced = false;
      }
      if (login) picker.login = login;
      syncFolders(st);
      const running = !!(s.pipeline && s.pipeline.running);
      const locked = running || !!App.state.offline;
      const box = byId('set-folders');
      const fieldset = box.querySelector('[data-field="folders-set"]');
      if (fieldset.disabled !== locked) fieldset.disabled = locked;
      const diskOn = (st.sources || ['disk', 'unlim']).includes('disk');
      box.classList.toggle('off', !diskOn);
      App.text(box.querySelector('[data-field="folders-off"]'),
        diskOn ? '' : 'Обычный Диск выключен в «Источниках» — его папки сейчас не скачиваются.');
      byId('set-save').disabled = locked;
      byId('set-all').disabled = locked;
      App.text(byId('set-what-note'), running ? 'Изменить можно после остановки скачивания.' : '');
      byId('set-what-note').classList.toggle('hidden', !running);
    },
  };

  App.action('settings-jump', (btn) => {
    const id = btn && btn.dataset ? btn.dataset.target : '';
    const target = id ? byId(id) : null;
    if (!target) return;
    setActiveSection(id);
    jumpLockUntil = Date.now() + 700;
    const isLast = id === SECTIONS[SECTIONS.length - 1][0];
    if (isLast && typeof window.scrollTo === 'function' && document.documentElement) {
      const maxTop = Math.max(0, (document.documentElement.scrollHeight || 0) - (window.innerHeight || 0));
      window.scrollTo({ top: maxTop, behavior: 'smooth' });
    } else if (typeof target.scrollIntoView === 'function') {
      target.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
    clearJumpHi();
    const card = typeof target.querySelector === 'function' ? target.querySelector('.card') : null;
    if (card && card.classList) {
      card.classList.add('jump-hi');
      jumpHiEl = card;
      jumpHiTimer = setTimeout(clearJumpHi, 900);
    }
  });

  App.action('settings-reset', () => {
    discardChecks();
    picker.dirty = false;
    picker.synced = false;
    paintSavebar();
    if (App.state.status) App.screens.settings.update(App.state.status);
  });

  App.action('settings-all', () => {
    for (const box of byId('set-types').querySelectorAll('input[type=checkbox]')) box.checked = true;
    formDirty = true;
    paintSavebar();
  });

  App.action('settings-save-what', (btn) => App.run(btn, async () => {
    const root = byId('set-root');
    const sources = ['disk', 'unlim'].filter((k) => root.querySelector(`[data-field="src-${k}"]`).checked);
    const all = [...root.querySelectorAll('[data-field="cat"]')];
    const cats = all.filter((b) => b.checked).map((b) => b.value);
    if (!sources.length) return { ok: false, error: 'Выберите хотя бы одно: Диск или Безлимит' };
    if (!cats.length) return { ok: false, error: 'Выберите хотя бы один тип файлов' };
    const body = cats.length === all.length ? { sources, all_categories: true } : { sources, categories: cats };
    // Дерево ещё не узнало сохранённый выбор — папки не трогаем, чтобы не затереть его
    if (picker.synced && picker.mode === 'some') {
      if (!picker.selected.size) return { ok: false, error: 'Отметьте хотя бы одну папку или выберите «Весь Диск»' };
      body.disk_folders = [...picker.selected];
    } else if (picker.synced) {
      body.all_folders = true;
    }
    const res = await App.api.post('/api/settings', body);
    if (res.ok) {
      discardChecks();
      picker.dirty = false;
      picker.synced = false;  // сервер мог сжать выбор — перечитаем его
      if (res.data && res.data.settings && App.state.status) {
        App.state.status.settings = res.data.settings;
        paintWhat(App.state.status);
        syncFolders(res.data.settings);
      }
      paintSavebar();
      return { ok: true, data: { msg: 'Сохранено' } };
    }
    return res;
  }));

  App.action('folder-expand', (btn) => {
    const path = btn.dataset.path;
    if (picker.expanded.has(path)) picker.expanded.delete(path);
    else {
      picker.expanded.add(path);
      loadFolder(path);
    }
    paintFolders();
  });

  App.action('folders-reload', (btn) => {
    const path = btn.dataset.path || ROOT;
    picker.errors.delete(path);
    picker.loaded.delete(path);
    loadFolder(path);
    paintFolders();
  });

  App.action('folder-unpick', (btn) => {
    picker.selected.delete(btn.dataset.path);
    picker.dirty = true;
    paintFolders();
    paintSavebar();
  });

  App.action('settings-toggle', async (input) => {
    const want = input.checked;
    const res = await App.run(input, () => App.api.post('/api/settings', { [input.dataset.option]: want }));
    if (!res || res.ok === false) input.checked = !want;
  });

  App.action('autocheck-set', (btn) => App.run(btn, () =>
    App.api.post('/api/settings', { autocheck_hours: Number(btn.dataset.hours) })));

  App.action('autostart-toggle', async (input) => {
    const want = input.checked;
    const res = await App.run(input, () => App.api.post('/api/autostart', { enabled: want }));
    if (!res || res.ok === false) { input.checked = !want; return; }
    paintAutostart(res.data);
  });

  App.action('phone-toggle', async (input) => {
    const want = input.checked;
    const res = await App.run(input, () => App.api.post('/api/phone', { enabled: want }));
    if (!res || res.ok === false) { input.checked = !want; return; }
    phone = res.data;
    phoneHost = '';
    paintPhone();
  });
  App.action('phone-host', (btn) => { phoneHost = btn.dataset.host; paintPhone(); });
  App.action('phone-copy', async () => {
    const link = phoneLink();
    if (!link) return;
    try {
      await navigator.clipboard.writeText(link.url);
      App.toast('Ссылка скопирована. Отправьте её себе на телефон', 'ok');
    } catch (e) {
      App.toast(link.url, 'info', 12000);
    }
  });

  App.action('portable-toggle', async (input) => {
    const want = input.checked;
    const res = await App.run(input, () => App.api.post('/api/settings', { portable: want }));
    if (!res || res.ok === false) { input.checked = !want; return; }
    if (res.data && res.data.settings && App.state.status) App.state.status.settings = res.data.settings;
    App.toast(want
      ? 'Портативный режим включён. Перезапустите программу, чтобы всё хранилось на этом диске.'
      : 'Портативный режим выключен. Действует после перезапуска программы.', 'ok');
  });

  // Флажок уже переключился: checked — то, чего хочет человек. Разрешение спрашиваем сразу,
  // в обработчике нажатия: после паузы Firefox и Safari вопрос не покажут
  App.action('notify-toggle', async (input) => {
    if (!input.checked) {
      App.notify.disable();
      paintNotify();
      App.toast('Уведомления выключены');
      return;
    }
    notifyAsking = true;
    let st;
    try {
      st = await App.notify.enable();
    } finally {
      notifyAsking = false;
    }
    input.checked = st === 'granted';
    paintNotify();
    if (st === 'granted') App.toast('Уведомления включены — сейчас браузер покажет пробное', 'ok');
    else if (st === 'denied') App.toast('Браузер не разрешил уведомления — как это исправить, написано под переключателем');
    else App.toast('Уведомления не включены: браузер не получил разрешения');
  });

  App.action('forget-list', async (btn) => {
    const src = btn.dataset.source;
    const yes = await App.confirm({ title: `Забыть список файлов ${src === 'disk' ? 'Диска' : 'Безлимита'}?`,
      text: 'Если сейчас идёт скачивание, оно остановится целиком — и Диск, и Безлимит; продолжить можно на Главной. ' +
        'Скачанные файлы останутся в папке. При следующем запуске программа соберёт список заново и не будет качать то, что уже лежит на месте. Файлы, которые вы перенесли из папки в другое место, она скачает снова.',
      ok: 'Забыть список', danger: true });
    if (yes) App.run(btn, () => App.api.post(`/api/${src}/clear`));
  });
})();
