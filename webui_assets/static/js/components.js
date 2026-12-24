/* Общие части экранов: подключения в меню, баннеры, источники с этапами, лента событий,
   последние файлы, кольцо прогресса, «Где мои файлы», «Доступ». */
(function () {
  'use strict';
  const App = window.App;
  const { esc, fmt } = App;
  const icon = App.icon;
  const safeHref = (url, fb = '#') => (App.safeHref ? App.safeHref(url, fb) : (url || fb));

  const SOURCE_TITLE = { disk: 'Обычный Диск', unlim: 'Безлимит' };
  const SOURCE_SUB = { disk: 'ваши папки и файлы', unlim: 'фото и видео, загруженные с телефона' };
  const SOURCE_ICON = { disk: 'hdd', unlim: 'phone' };
  const SOURCE_TAG = { disk: 'Диск', unlim: 'Безлимит' };
  const STATE_BADGE = {
    idle: ['', 'готов'], off: ['', 'выключен'], checking: ['run', 'проверяю доступ'],
    listing: ['run', 'собираю список'], downloading: ['run', 'качается'],
    waiting: ['wait', 'ждёт Яндекса'], done: ['ok', 'готово'], needs_action: ['err', 'нужно действие'],
    stopped: ['', 'на паузе'], error: ['err', 'ошибка'],
  };
  App.SOURCE_NAMES = { disk: 'Обычный Диск', unlim: 'Безлимит (фото с телефона)' };
  App.SOURCE_TAG = SOURCE_TAG;
  const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : s);

  // ── Подключения в боковом меню: Диск, Безлимит, Папка ──
  App.renderHeader = (s, offline) => {
    const chips = App.byId('chips');
    if (!chips) return;
    paintThanks();
    if (offline || !s) {
      App.html(chips, `<div class="chip err"><span class="chip-label"><span class="dot"></span>${
        offline ? 'Программа не отвечает' : 'Подключаюсь…'}</span>
        <span class="chip-value">${offline ? 'окно программы закрыто?' : 'секунду'}</span></div>`);
      return;
    }
    const tok = s.token || {};
    const coo = s.cookies || {};
    const unlimSrc = ((s.rescue || {}).sources || {}).unlim || {};
    const disk = tok.ok ? ['ok', `подключён${tok.login ? ` · ${tok.login}` : ''}`]
      : tok.overdraft ? ['err', 'Диск переполнен']
      : tok.unreachable ? ['warn', 'Яндекс не ответил на проверку'] : ['err', 'нужен ключ доступа'];
    const unlim = unlimSrc.action === 'cookies' ? ['err', 'обновите доступ']
      : coo.ok ? ['ok', 'подключён'] : ['', 'не подключён'];
    const cfg = s.config || {};
    const folder = cfg.download_dir_set ? ['ok', cfg.download_dir || ''] : ['warn', 'выберите папку'];
    const chip = ([cls, value], label, field) =>
      `<button type="button" class="chip ${cls}" data-action="go-access" data-field="${field}" title="${esc(`${label}: ${value}`)}">` +
      `<span class="chip-label"><span class="dot"></span>${label}</span>` +
      `<span class="chip-value">${esc(field === 'folder' ? fmt.shortPath(value, 30) : value)}</span></button>`;
    App.html(chips, chip(disk, 'Диск', 'token') + chip(unlim, 'Безлимит', 'cookies') + chip(folder, 'Папка', 'folder'));
    const brandVer = App.byId('brand-version');
    const hasNewVer = !!(s.update && s.update.latest && !s.demo);
    App.text(brandVer, `версия ${s.app_version || ''}${s.demo ? ` · демо: ${s.demo}` : hasNewVer ? ` · новая ${s.update.latest}` : ''}`);
    if (brandVer && brandVer.classList) brandVer.classList.toggle('has-update', hasNewVer);
    App.text(App.byId('footer-text'), s.app_version ? `Бэкап Яндекс.Диска ${s.app_version}` : 'Бэкап Яндекс.Диска');
    const tgUrl = App.safeHref ? App.safeHref(s.telegram_url, '') : '';
    // Адрес пишем только при смене: одинаковая запись на каждом опросе — лишняя правка страницы
    if (tgUrl && /^https?:\/\//i.test(tgUrl) && tgUrl !== App._footerTg) {
      App._footerTg = tgUrl;
      const ftTg = App.byId('footer-telegram');
      if (ftTg) ftTg.href = tgUrl;
      if (typeof document.querySelectorAll === 'function') {
        for (const a of document.querySelectorAll('.main-foot a[href*="t.me"]')) a.href = tgUrl;
      }
    }
  };

  // ── Кнопки для «нужно ваше действие» ──
  App.actionButtons = (action, s, big = false) => {
    if (!action) return '';
    const p = big ? 'primary big' : 'primary';
    return {
      token: `<button type="button" class="${p}" data-action="go-access" data-field="token">${icon('key')}Получить новый ключ</button>`,
      cookies: `<button type="button" class="${p}" data-action="go-access" data-field="cookies">${icon('refresh')}Обновить доступ</button>`,
      free_space: `<button type="button" class="${p}" data-action="rescue-start">${icon('play')}${
        action.variant === 'folder' ? 'Попробовать снова' : 'Я освободил место — продолжить'}</button>` +
        `<button type="button" data-action="go-access" data-field="folder">${icon('folder')}Выбрать другую папку</button>`,
      send_logs: `<a class="btn ${p}" href="/api/logs/bundle">${icon('download')}Скачать отчёт для поддержки</a>` +
        `<a class="btn" href="${esc(safeHref(s && s.telegram_url, 'https://t.me/davronsv'))}" target="_blank" rel="noopener">${icon('send')}Написать в Telegram</a>`,
      folders: `<button type="button" class="${p}" data-action="go-folders">${icon('folder')}Выбрать папки</button>`,
      // Диск переполнен: помогает только место — кнопка продолжает, когда подписку продлили
      overdraft: `<button type="button" class="${p}" data-action="rescue-start">${icon('play')}Я продлил подписку — продолжить</button>` +
        `<a class="btn" href="https://disk.yandex.ru/client/disk" target="_blank" rel="noopener">${icon('external')}Открыть Яндекс Диск</a>`,
    }[action.id] || '';
  };

  // ── Баннер «нужно ваше действие»: только пока другая часть ещё качается,
  //    иначе действие показывает сама главная карточка ──
  App.actionBanner = (action, s) => {
    if (!action || action.id === 'setup' || !(s && s.rescue && s.rescue.running)) return '';
    return `<div class="banner action"><span class="b-icon">${icon('alert')}</span><div>
      <h3>${esc(action.title)}</h3><p>${esc(action.text)}</p>
      <div class="row actions">${App.actionButtons(action, s)}</div></div></div>`;
  };

  // ── Спокойная плашка: ничего делать не нужно ──
  App.noticeBanner = (notice) => notice
    ? `<div class="banner notice"><span class="b-icon">${icon(notice.kind === 'storage_down' ? 'server' : 'info')}</span>
        <div><h3>${esc(notice.title)}</h3><p>${esc(fmt.nb(notice.text))}</p></div></div>`
    : '';

  // ── Тихая строка под главной карточкой: пока не всё скачано, ничего не удалять ──
  App.safetyNote = () => `<p class="safety-note">${icon('alert')}<span>Не удаляйте файлы с Диска и не нажимайте
    в приложении Яндекса «Освободить место», пока всё не скачается.</span></p>`;

  // ── Кольцо прогресса: зелёное — скачано, жёлтое — ждёт Яндекса, красное — не скачалось ──
  App.ring = ({ done = 0, wait = 0, fail = 0, total = 0, label = '', caption = '', spin = false }) => {
    const R = 54, C = 2 * Math.PI * R, MIN = 3;
    const circle = (cls, len, start) =>
      `<circle class="${cls}" cx="64" cy="64" r="${R}" stroke-linecap="round" stroke-dasharray="${len.toFixed(1)} ${C.toFixed(1)}" stroke-dashoffset="${(-start).toFixed(1)}"/>`;
    let arcs = '';
    if (spin) {
      arcs = circle('arc-spin', C * 0.22, 0);
    } else if (total > 0) {
      // Маленькая доля всё равно видна (3 единицы), между скруглёнными концами — чистый зазор
      const parts = [['arc-done', done], ['arc-wait', wait], ['arc-fail', fail]].filter(([, n]) => n > 0);
      const lens = parts.map(([, n]) => Math.max(MIN, Math.min(1, n / total) * C));
      const sum = lens.reduce((a, b) => a + b, 0);
      if (sum > C) lens[lens.indexOf(Math.max(...lens))] -= sum - C;
      const gap = parts.length > 1 ? 3.5 : 0;
      let start = 0;
      arcs = parts.map(([cls], i) => {
        const out = circle(cls, Math.max(1, lens[i] - gap), start);
        start += lens[i];
        return out;
      }).join('');
    }
    // «20%» — число крупно, знак процента мельче
    const m = /^(.*\d)%$/.exec(label);
    const big = m ? `${esc(m[1])}<span class="pct-sign">%</span>` : esc(label);
    const long = String(m ? m[1] : label).length > 4 ? ' long' : '';
    return `<div class="ring" role="img" aria-label="${esc(`${label} ${caption}`)}">
      <svg viewBox="0 0 128 128">
        <defs>
          <linearGradient id="ring-done-grad" x1="0%" y1="0%" x2="100%" y2="100%">
            <stop offset="0%" style="stop-color:var(--ring-grad-a, #34d399)"/>
            <stop offset="55%" style="stop-color:var(--ring-grad-b, #10b981)"/>
            <stop offset="100%" style="stop-color:var(--ring-grad-c, #38bdf8)"/>
          </linearGradient>
        </defs>
        <circle class="dial-ticks" cx="64" cy="64" r="44"/>
        <circle class="track" cx="64" cy="64" r="${R}"/>${arcs}
      </svg>
      <div class="center"><div class="pct${long}">${big}</div><div class="cap">${esc(caption)}</div></div></div>`;
  };

  // ── Этапы источника: доступ → список файлов → скачивание → готово ──
  const STEP_NAMES = ['Доступ', 'Список файлов', 'Скачивание', 'Готово'];
  function stepModel(src) {
    const listed = ((src.files || {}).total || 0) > 0;
    switch (src.state) {
      case 'checking': return { at: 0, mode: 'current' };
      case 'listing': return { at: 1, mode: 'current' };
      case 'downloading': return { at: 2, mode: 'current' };
      case 'waiting': return { at: 2, mode: 'wait', sub: src.next_retry_at ? `повтор в ${fmt.hhmm(src.next_retry_at)}` : 'ждём Яндекса' };
      case 'done': return { at: 4, mode: 'done' };
      case 'needs_action': case 'error': return { at: listed ? 2 : 0, mode: 'err', sub: 'нужно действие' };
      case 'stopped': return { at: listed ? 2 : 1, mode: 'paused', sub: 'на паузе' };
      default: return null;
    }
  }
  App.steps = (src) => {
    const m = stepModel(src || {});
    if (!m) return '';
    return `<ol class="steps" aria-label="Этапы">${STEP_NAMES.map((name, i) => {
      if (i < m.at) {
        return `<li class="done"><span class="st-bar"></span><span class="st-name">${icon('check')}${name}</span></li>`;
      }
      if (i === m.at) {
        return `<li class="${m.mode}" aria-current="step"><span class="st-bar"></span><span class="st-name">${name}</span>` +
          `${m.sub ? `<span class="st-sub">${esc(m.sub)}</span>` : ''}</li>`;
      }
      return `<li><span class="st-bar"></span><span class="st-name">${name}</span></li>`;
    }).join('')}</ol>`;
  };

  // ── «Сейчас»: что источник делает в эту минуту — простыми словами ──
  function nowLine(src) {
    const f = src.files || {};
    const rc = src.recent;
    switch (src.state) {
      case 'checking': return ['live', 'activity', 'Проверяю доступ к Яндексу…'];
      case 'listing':
        return ['live', 'list', src.listing_found
          ? `Получаю список файлов — уже найдено ${fmt.num(src.listing_found)}` : 'Получаю у Яндекса список файлов…'];
      case 'downloading':
        if (rc && rc.checked) {
          const deferred = Math.max(0, rc.checked - rc.done);
          return ['live', 'activity', `${cap(fmt.lastMinutes(rc.window_sec))}: скачано ${fmt.num(rc.done)}` +
            (deferred ? `, отложено до повтора ${fmt.num(deferred)}` : '')];
        }
        if (rc) return ['live', 'hourglass', `${cap(fmt.lastMinutes(rc.window_sec))} новых файлов нет: Яндекс отвечает медленно, программа ждёт`];
        return ['live', 'activity', 'Скачиваю файлы…'];
      case 'waiting':
        return ['wait', 'clock', `${src.wait_kind === 'deferred' || !src.reason ? 'Всё доступное скачано' : src.reason}. ` +
          (src.next_retry_at ? `Следующая попытка в ${fmt.hhmm(src.next_retry_at)}` : 'Скоро попробую снова')];
      case 'done': return ['ok', 'check', f.failed ? `Готово. Не скачались: ${fmt.files(f.failed)}` : 'Готово: все файлы сохранены'];
      case 'needs_action': case 'error': return ['err', 'alert', src.reason || 'Нужно ваше действие — подробности выше'];
      case 'stopped': return ['', 'stop', 'На паузе. Всё скачанное сохранено'];
      default: return ['', 'info', f.total ? 'Готов к скачиванию' : 'Список файлов программа получит при запуске'];
    }
  }

  // ── «Список файлов собран в 14:05 · Обновить список»: список программа помнит между запусками ──
  const RELIST_STATES = new Set(['idle', 'waiting', 'done', 'stopped']);
  function whenText(ts) {
    const d = new Date(ts * 1000);
    const now = new Date();
    const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    const hm = fmt.hhmm(ts);
    if (d.toDateString() === now.toDateString()) return `в ${hm}`;
    if (d.toDateString() === yesterday.toDateString()) return `вчера в ${hm}`;
    return `${String(d.getDate()).padStart(2, '0')}.${String(d.getMonth() + 1).padStart(2, '0')} в ${hm}`;
  }
  function listedLine(name, src) {
    if (!src.listed_at || src.state === 'listing') return '';
    const hint = `Программа сразу запросит у Яндекса свежий список. Нажмите, если ${
      name === 'unlim' ? 'с телефона только что загрузились новые фото' : 'только что добавили файлы на Диск'}`;
    const btn = RELIST_STATES.has(src.state)
      ? `<span aria-hidden="true">·</span><button type="button" class="link" data-action="relist" data-source="${name}" title="${esc(hint)}">Обновить список</button>` : '';
    return `<div class="listed"><span>Список собран ${whenText(src.listed_at)}</span>${btn}</div>`;
  }

  // ── Карточка источника ──
  App.sourceBlock = (name, src, r) => {
    src = src || {};
    const [badgeCls, badge] = !src.configured ? ['', 'не подключён'] : (STATE_BADGE[src.state] || ['', src.state || '']);
    const head = `<div class="source-head"><span class="icon-box">${icon(SOURCE_ICON[name])}</span>
      <div class="grow"><div class="source-title">${SOURCE_TITLE[name]}</div><div class="source-sub">${SOURCE_SUB[name]}</div></div>
      <span class="badge ${badgeCls}">${esc(badge)}</span></div>`;
    if (!src.configured) {
      return `<div class="card source">${head}
        <p class="muted">${name === 'disk' ? 'Чтобы скачать обычные файлы, нужен ключ доступа к Диску.'
          : 'Чтобы скачать фото, загруженные с телефона в безлимит, нужен доступ к Безлимиту.'}</p>
        <div class="row"><button type="button" data-action="go-access" data-field="${name === 'disk' ? 'token' : 'cookies'}">${icon('key')}${
          name === 'disk' ? 'Подключить Диск' : 'Подключить Безлимит'}</button></div></div>`;
    }
    const steps = r && r.started_at ? App.steps(src) : '';
    const [nowCls, nowIcon, nowText] = nowLine(src);
    const activity = `<div class="activity ${nowCls}">${icon(nowIcon)}<span>${esc(nowText)}</span></div>`;
    const foot = `<div class="source-foot">${listedLine(name, src) || '<span></span>'}
      <a class="more" href="#/details/${name}">Подробнее ${icon('chevron')}</a></div>`;
    const f = src.files || {};
    const b = src.bytes || {};
    if (!f.total) return `<div class="card source">${head}${steps}${activity}${foot}</div>`;
    const selected = f.selected || 0;
    const seg = (cls, n) => `<span class="${cls}" style="width:${fmt.pct(n, selected).toFixed(2)}%"></span>`;
    const queue = (f.pending || 0) + (f.in_progress || 0);
    const bar = `<div class="bar" role="img" aria-label="Скачано ${f.done} из ${selected}">${
      seg('done', f.done)}${seg('work', queue)}${seg('wait', f.deferred)}${seg('fail', f.failed)}</div>`;
    const legend = [
      `<span><i class="l-done"></i>скачано <b>${fmt.num(f.done)}</b></span>`,
      queue ? `<span><i class="l-pend"></i>в очереди <b>${fmt.num(queue)}</b></span>` : '',
      f.deferred ? `<span><i class="l-wait"></i>ждут Яндекса <b>${fmt.num(f.deferred)}</b></span>` : '',
      f.failed ? `<span><i class="l-fail"></i>не скачались <b>${fmt.num(f.failed)}</b></span>` : '',
      f.preview_only ? `<span><i class="l-prev"></i>есть превью <b>${fmt.num(f.preview_only)}</b></span>` : '',
    ].join('');
    // Куски строки не рвутся внутри: на телефоне «осталось ≈ | 1 ч 25 мин» читалось плохо
    const speed = src.state === 'downloading' && src.speed_bps
      ? ` · <span>${fmt.speed(src.speed_bps)}</span>${src.eta_sec ? ` · <span>осталось ≈ ${fmt.duration(src.eta_sec)}</span>` : ''}` : '';
    return `<div class="card source">${head}${steps}
      <div><div class="progress-line"><div class="big-number"><b>${fmt.num(f.done)}</b> из ${fmt.filesOf(selected)}</div>
        <span class="pct-badge">${fmt.pctText(f.done, selected)}</span></div>
        <div class="bytes-line"><span>${fmt.bytes(b.done)} из ${fmt.bytes(b.selected || b.total)}</span>${speed}</div>
        <div style="margin-top:10px">${bar}</div><div class="legend">${legend}</div>${foldersLine(name, src)}</div>
      ${activity}${foot}</div>`;
  };

  // «Скачаны целиком: 2 из 6 папок» — такие папки можно переносить, не дожидаясь остальных
  function foldersLine(name, src) {
    const fl = src.folders;
    if (name !== 'disk' || !fl || fl.total < 2) return '';
    const text = fl.complete >= fl.total ? 'Все папки скачаны целиком'
      : `Скачаны целиком: <b>${fmt.num(fl.complete)}</b> из ${fmt.num(fl.total)} ${fmt.plural(fl.total, 'папки', 'папок', 'папок')}`;
    return `<a class="folders-line" href="#/details/disk">${icon('folder')}<span>${text}</span>${icon('chevron')}</a>`;
  }

  // ── «Места может не хватить»: осталось скачать больше, чем свободно на диске с папкой ──
  App.spaceBanner = (r) => {
    const sp = r && r.space;
    const act = r && r.action && r.action.id;
    if (!sp || !sp.short || act === 'free_space' || act === 'setup') return '';
    const btn = r.running ? ''
      : `<div class="row actions"><button type="button" data-action="go-access" data-field="folder">${icon('folder')}Выбрать другую папку</button></div>`;
    return `<div class="banner safety"><span class="b-icon">${icon('hdd')}</span><div>
      <h3>Места на диске может не хватить</h3>
      <p>Осталось скачать ${fmt.bytes(sp.need)}, а на диске с папкой свободно ${fmt.bytes(sp.free)}. Когда место
        закончится, программа остановится и попросит выбрать другую папку — например, на внешнем диске. Скачанное
        останется где лежит и второй раз качаться не будет.</p>${btn}</div></div>`;
  };

  // ── Новая версия программы. /api/status.update — вышла ли она и можно ли поставить её
  //    кнопкой (install), update_job — как идёт обновление, updated — только что обновились ──
  App.UPDATE_ZIP_URL = 'https://github.com/PXSYS13/yadisk_backup/releases/latest/download/yadisk_backup-main.zip';
  const RELEASES_URL = 'https://github.com/PXSYS13/yadisk_backup/releases/latest';
  // Помнит одну версию: скрытую плашку или уже показанное «Программа обновлена».
  // Без хранилища (приватный режим) помнит до перезагрузки страницы
  const remembered = (key) => {
    let memory = '';
    return {
      get() {
        if (App.storage) {
          const v = App.storage.get(key, null);
          if (typeof v === 'string') memory = v;
          return memory;
        }
        try {
          const v = localStorage.getItem(key);
          if (typeof v === 'string') memory = v;
        } catch (e) { /* без хранилища — память страницы */ }
        return memory;
      },
      save(version) {
        memory = String(version || '');
        if (App.storage) { App.storage.set(key, memory); return; }
        try { localStorage.setItem(key, memory); } catch (e) { /* то же */ }
      },
    };
  };
  App.updateHidden = remembered('yadisk-update-hidden');
  App.updatedSeen = remembered('yadisk-updated-seen');

  const updBanner = (cls, ic, title, body, actions = '') =>
    `<section class="banner update${cls ? ` ${cls}` : ''}" aria-label="Обновление программы"><span class="b-icon">${ic}</span>
      <div><h3>${title}</h3>${body}${actions ? `<div class="row actions">${actions}</div>` : ''}</div></section>`;
  const whatsNew = (url) => `<a class="btn" href="${esc(safeHref(url, RELEASES_URL))}" target="_blank" rel="noopener">${icon('external')}Что нового</a>`;
  const zipButton = (label) => `<a class="btn" href="${esc(safeHref(App.UPDATE_ZIP_URL, '#'))}" target="_blank" rel="noopener">${icon('download')}${label}</a>`;
  const spinner = (cls = '') => `<span class="upd-spin${cls ? ` ${cls}` : ''}" aria-hidden="true"></span>`;
  const note = (text) => `<p class="upd-note">${icon('info')}<span>${esc(text)}</span></p>`;

  // «Вышла версия X.Y.Z»: кнопка «Обновить программу», а где кнопкой нельзя — архив вручную
  App.updateBanner = (u, hideable = false) => {
    if (!u || !u.latest) return '';
    const inst = u.install || {};
    const hide = hideable
      ? `<button type="button" class="link" data-action="update-hide" data-version="${esc(u.latest)}">Скрыть до следующей версии</button>` : '';
    const title = `Вышла версия ${esc(u.latest)}`;
    if (!inst.ok) {
      return updBanner('', icon('sparkles'), title,
        `<p>У вас версия ${esc(u.current)}. Скачайте архив, закройте чёрное окно программы и распакуйте архив
          поверх старой папки с заменой файлов, затем запустите программу снова. Ключ, данные входа, папка
          и прогресс скачивания сохранятся.</p>${inst.why ? note(inst.why) : ''}`,
        zipButton('Скачать новую версию') + whatsNew(u.url) + hide);
    }
    const after = inst.restart === 'auto'
      ? 'Программа сама скачает её с GitHub, сохранит копию нынешней версии и перезапустится — это займёт около минуты.'
      : `Программа сама скачает её с GitHub и сохранит копию нынешней версии. Потом программу нужно будет
          перезапустить: закрыть чёрное окно и снова запустить ${esc(inst.launcher || 'webui.bat')}.`;
    return updBanner('', icon('sparkles'), title,
      `<p>У вас версия ${esc(u.current)}. ${after} Скачанные файлы, ключ, данные входа и настройки останутся
        на месте.</p>${inst.busy ? note(inst.busy) : ''}`,
      `<button type="button" class="primary" data-action="update-install"${inst.busy ? ' disabled' : ''}>${icon('download')}Обновить программу</button>` +
      whatsNew(u.url) + hide);
  };

  // Шаги обновления: сделанные — с галочкой, текущий — с вращением и подробностью, остальные — серые
  function updateSteps(job) {
    const steps = job.steps || [];
    const at = steps.findIndex(([id]) => id === job.step);
    return `<ol class="upd-steps">${steps.map(([id, text], i) => {
      const now = i === at;
      const mark = i < at ? icon('check') : now ? spinner() : '<span class="upd-dot" aria-hidden="true"></span>';
      const detail = now && job.detail ? ` <span class="tiny">· ${esc(job.detail)}</span>` : '';
      return `<li class="${i < at ? 'done' : now ? 'now' : ''}">${mark}<span>${esc(now && job.text ? job.text : text)}${detail}</span></li>`;
    }).join('')}</ol>`;
  }

  // Как идёт обновление (/api/status.update_job)
  App.updateJobBanner = (job, u) => {
    if (!job) return '';
    const version = job.to ? ` ${esc(job.to)}` : '';
    switch (job.state) {
      case 'running':
        return updBanner('busy', spinner('big'), `Обновляю программу${job.to ? ` до версии ${esc(job.to)}` : ''}`,
          `<p>Не закрывайте чёрное окно программы — это займёт около минуты. Скачанные файлы, ключ и настройки
            останутся на месте.</p>${updateSteps(job)}`);
      case 'restarting':
        return updBanner('busy', spinner('big'), 'Перезапускаю программу',
          `<p>Новая версия${version} установлена. Страница обновится сама через несколько секунд.</p>`);
      case 'restart_manual':
        return updBanner('ok', icon('check'), `Новая версия${version} установлена`,
          `<p>Осталось перезапустить программу: закройте её чёрное окно и снова запустите
            ${esc(job.launcher || 'webui.bat')}. До перезапуска работает прежняя версия, и скачивание не запустится.</p>`);
      case 'failed': {
        const retry = job.rolled_back && u && (u.install || {}).ok
          ? `<button type="button" class="primary" data-action="update-install">${icon('refresh')}Попробовать ещё раз</button>` : '';
        return updBanner('err', icon('alert'), 'Обновить не получилось', `<p>${esc(job.error || '')}</p>`,
          retry + (job.rolled_back ? zipButton('Скачать архив вручную') : '') +
          `<a class="btn" href="${esc(safeHref(App.telegramUrl(), 'https://t.me/davronsv'))}" target="_blank" rel="noopener">${icon('send')}Написать в Telegram</a>`);
      }
      default:
        return '';
    }
  };

  // «Программа обновлена до версии X» — первые минуты после перезапуска
  App.updatedBanner = (upd) => !upd ? '' : updBanner('ok', icon('check'), `Программа обновлена до версии ${esc(upd.to)}`,
    `<p>Скачанные файлы, ключ и настройки на месте.${upd.backup
      ? ` Копия прежней версии${upd.from ? ` ${esc(upd.from)}` : ''} — в папке программы: ${esc(upd.backup)}.` : ''}</p>`,
    whatsNew('') + `<button type="button" class="link" data-action="updated-ok" data-version="${esc(upd.to)}">Понятно</button>`);

  // Что показать про обновление. Идущее обновление — всегда; остальное на Главной молчит,
  // пока нужно ваше действие или плашку скрыли до следующей версии
  App.updateBlock = (s, home = false) => {
    const u = s.update;
    const job = s.update_job;
    if (job && job.state !== 'failed') return App.updateJobBanner(job, u);
    const quiet = home && !!(((s.rescue || {}).action) || (u && App.updateHidden.get() === u.latest));
    if (job) return quiet ? '' : App.updateJobBanner(job, u);
    if (home && s.updated && App.updatedSeen.get() !== s.updated.to) return App.updatedBanner(s.updated);
    return !u || quiet ? '' : App.updateBanner(u, home);
  };

  App.telegramUrl = () => ((App.state.status || {}).telegram_url) || 'https://t.me/davronsv';

  App.action('update-check', async (btn) => {
    if (App.demo) { App.toast('Это демо: проверка обновлений на GitHub здесь не запускается', 'info'); return; }
    const res = await App.run(btn, () => App.api.post('/api/update/check'), { okToast: false });
    if (!res || !res.ok) return;
    const d = res.data || {};
    if (d.state === 'available' && d.latest) {
      if (App.updateHidden.get() === d.latest) App.updateHidden.save('');
      App.toast(d.msg || `Вышла версия ${d.latest}`, 'ok', 6500);
    } else if (d.msg) {
      App.toast(d.msg, 'ok');
    }
  });

  App.action('update-install', async (btn) => {
    const u = (App.state.status || {}).update || {};
    const inst = u.install || {};
    if (App.demo) { App.toast('Это демо: обновление здесь не запускается', 'info'); return; }
    if (inst.busy) { App.toast(inst.busy, 'err', 8000); return; }
    const sure = await App.confirm({
      title: `Обновить программу${u.latest ? ` до версии ${u.latest}` : ''}?`,
      text: inst.restart === 'auto'
        ? 'Программа скачает новую версию с GitHub, сохранит копию нынешней и перезапустится — это займёт около минуты. ' +
          'Скачанные файлы, ключ, данные входа и настройки останутся на месте.'
        : 'Программа скачает новую версию с GitHub и сохранит копию нынешней. Потом её нужно будет перезапустить: ' +
          `закрыть чёрное окно и снова запустить ${inst.launcher || 'webui.bat'}. Скачанные файлы, ключ и настройки останутся на месте.`,
      ok: 'Обновить',
    });
    if (sure) await App.run(btn, () => App.api.post('/api/update/install'));
  });

  App.action('updated-ok', (el) => {
    App.updatedSeen.save(el.dataset.version);
    App.render();
  });

  // ── Лента «Что происходит» ──
  App.feedCard = (r) => {
    const items = ((r && r.events) || []).slice(0, 8).map((e) => `<li class="${esc(e.kind)}">
        <time>${fmt.hhmm(e.at)}</time><span class="f-dot"></span>
        <div class="f-text">${esc(e.text)}${e.source ? `<span class="f-src">${SOURCE_TAG[e.source] || ''}</span>` : ''}</div></li>`).join('');
    return `<div class="card"><div class="card-head"><div class="grow"><h3>Что происходит</h3>
      <span class="tiny">Главные события, новые сверху</span></div></div>
      ${items ? `<ul class="feed">${items}</ul>` : `<div class="empty">${icon('hourglass')}Событий пока нет</div>`}</div>`;
  };

  // ── Последние скачанные файлы — видно, что файлы правда появляются в папке ──
  const IMG = /\.(jpe?g|png|heic|heif|gif|webp|bmp|tiff?|dng|raw|cr2|nef|arw)$/i;
  const VID = /\.(mp4|mov|avi|mkv|3gp|m4v|webm|mts|wmv)$/i;
  App.recentCard = (r) => {
    const src = (r && r.sources) || {};
    const now = (r && r.now) || Date.now() / 1000;
    const list = [];
    for (const name of ['disk', 'unlim']) {
      for (const f of ((src[name] || {}).recent_files || [])) list.push(Object.assign({ source: name }, f));
    }
    list.sort((a, b) => (b.at || 0) - (a.at || 0));
    const rows = list.slice(0, 6).map((f) => {
      const kind = IMG.test(f.name) ? 'image' : VID.test(f.name) ? 'video' : 'file';
      const when = f.at ? (now - f.at < 3600 ? fmt.ago(now - f.at, f.at) : fmt.hhmm(f.at)) : '';
      return `<li><span class="f-ico">${icon(kind)}</span>
        <div class="f-main"><span class="f-name" title="${esc(f.name)}">${esc(f.name)}</span>
        <span class="f-meta">${fmt.bytes(f.size)} · ${SOURCE_TAG[f.source]}</span></div>
        ${when ? `<span class="f-time">${esc(when)}</span>` : ''}</li>`;
    }).join('');
    if (!rows) return '';
    return `<div class="card"><div class="card-head"><div class="grow"><h3>Последние скачанные</h3>
      <span class="tiny">Эти файлы уже лежат в вашей папке</span></div></div>
      <ul class="files">${rows}</ul></div>`;
  };

  // ── Где мои файлы ──
  App.whereFiles = (s) => {
    const dir = (s.config || {}).download_dir || '';
    const r = s.rescue || {};
    const disk = (r.sources || {}).disk || {};
    const unlim = (r.sources || {}).unlim || {};
    const size = fmt.folderSize(disk.folder);
    const previews = ((disk.files || {}).preview_only || 0) + ((unlim.files || {}).preview_only || 0);
    const links = ((s.links || {}).items || []).length;
    const free = s.free_space && s.free_space.free != null ? ` · свободно ${fmt.bytes(s.free_space.free)}` : '';
    return `<div class="card"><div class="card-head"><div class="grow"><h3>Где мои файлы</h3>
      <span class="tiny">Уже в папке: ${size}${free}</span></div></div>
      <div class="path-box" title="${esc(dir)}">${icon('folder')}<code>${esc(dir)}</code></div>
      <p class="tiny" style="margin-top:10px">Обычный Диск — с сохранением ваших папок, фото из Безлимита — в подпапке «_unlim»${
        previews ? ', превью — в подпапке «_превью»' : ''}${links ? ', скачанное по ссылкам — в подпапке «_ссылки»' : ''}.</p>
      <div class="row" style="margin-top:14px;gap:6px">
        <button type="button" class="small" data-action="open-folder" data-which="download">${icon('folder')}Открыть папку</button>
        <button type="button" class="small ghost" data-action="copy-path" data-path="${esc(dir)}">${icon('copy')}Скопировать путь</button>
        ${previews ? `<button type="button" class="small ghost" data-action="open-folder" data-which="previews">${icon('image')}Открыть превью</button>` : ''}
      </div></div>`;
  };

  // ── «Нас поддерживают» ──
  const CURRENCY = { RUB: '₽', USD: '$', EUR: '€', KZT: '₸', UAH: '₴', BYN: 'Br' };
  // Неразрывный пробел: «500 ₽» не разрывается на две строки
  App.money = (amount, currency) => (amount == null ? '' : `${String(amount).includes('.')
    ? Number(amount).toLocaleString('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    : fmt.num(amount)} ${CURRENCY[currency] || currency || '₽'}`);
  App.initials = (name) => String(name || '?').replace(/\./g, '').split(/\s+/).filter(Boolean).slice(0, 2)
    .map((p) => [...p][0].toUpperCase()).join('') || '?';
  App.avatar = (name, i, small = false) =>
    `<span class="avatar t${i % 5}${small ? ' sm' : ''}" aria-hidden="true">${esc(App.initials(name))}</span>`;
  // «сегодня», «вчера», «3 дня назад», «2 недели назад», иначе «12 сентября»
  App.dayAgo = (iso) => {
    if (!iso) return '';
    const [y, mo, d] = iso.split('-').map(Number);
    const then = new Date(y, mo - 1, d);
    const now = new Date();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const days = Math.round((today - then) / 86400000);
    if (days <= 0) return 'сегодня';
    if (days === 1) return 'вчера';
    if (days < 7) return `${days} ${fmt.plural(days, 'день', 'дня', 'дней')} назад`;
    if (days < 28) {
      const w = Math.floor(days / 7);
      return w === 1 ? 'неделю назад' : `${w} ${fmt.plural(w, 'неделю', 'недели', 'недель')} назад`;
    }
    return then.toLocaleDateString('ru-RU', { day: 'numeric', month: 'long', ...(y !== now.getFullYear() ? { year: 'numeric' } : {}) });
  };

  // Тихая строка внизу главной: «Проект живёт благодаря вам: Анна П., Сергей и ещё 45»
  App.thanksStrip = () => {
    const sp = App.supporters;
    if (!sp) return '';
    const festive = !!(App.festive && App.festive.season());
    const cls = festive ? 'thanks-strip festive' : 'thanks-strip';
    const ico = icon(festive ? 'tree' : 'heart');
    const list = sp.supporters || [];
    if (!list.length) {
      return `<aside class="${cls}" aria-label="Поддержка проекта"><div class="thanks-who">
        <p>Программа бесплатная и живёт на поддержке тех, кому она помогла. Имена поддержавших появляются здесь.</p></div>
        <a href="#/support">${ico}Поддержать</a></aside>`;
    }
    // Сначала те, кто помог больше всех, потом последние по времени
    const seen = new Set();
    const first = [...(sp.top || []), ...list]
      .filter((x) => x.name !== 'Аноним' && !seen.has(x.name) && seen.add(x.name)).slice(0, 3);
    const rest = Math.max(0, (sp.people || list.length) - first.length);
    const names = first.length ? first.map((x) => esc(x.name)).join(', ') : '';
    const text = names
      ? `Проект живёт благодаря вам: ${names}${rest ? ` и ещё ${fmt.num(rest)}` : ''}`
      : `Проект живёт благодаря вам: спасибо ${fmt.num(rest)} ${fmt.plural(rest, 'человеку', 'людям', 'людям')}`;
    return `<aside class="${cls}" aria-label="Поддержка проекта"><div class="thanks-who">
      ${first.length ? `<span class="avatars">${first.map((x, i) => App.avatar(x.name, i, true)).join('')}</span>` : ''}
      <p>${text}</p></div><a href="#/support">${ico}Поддержать</a></aside>`;
  };

  function paintThanks() {
    const link = App.byId('side-thanks');
    if (!link) return;
    const festive = !!(App.festive && App.festive.season());
    const people = (App.supporters && App.supporters.people) || 0;
    link.classList.toggle('hidden', !festive && !people);
    link.classList.toggle('festive', festive);
    const ico = typeof link.querySelector === 'function' ? link.querySelector('.ico') : null;
    if (ico) App.html(ico, icon(festive ? 'gift' : 'heart'));
    if (festive) {
      App.text(App.byId('side-thanks-text'), people
        ? `Новогодний сбор · ${fmt.num(people)} ${fmt.plural(people, 'помощник', 'помощника', 'помощников')}`
        : 'Новогодний сбор');
    } else if (people) {
      App.text(App.byId('side-thanks-text'), `Спасибо ${fmt.num(people)} ${fmt.plural(people, 'помощнику', 'помощникам', 'помощникам')}`);
    }
  }

  // ── «Помогло? Поддержите» — в момент результата: после «Готово» и на круглых числах ──
  // Каждый порог спрашиваем один раз: «Не сейчас» закрывает его, «Уже поддерживаю» — навсегда,
  // но в новогодний сезон (seasonKey) показываем один мягкий сезонный повод
  App.DONATE_MILESTONES = [1000, 10000, 50000, 100000];
  const DONATE_KEY = 'yadisk-donate';
  let donateMemory = { donated: false, closed: [], season: [] };
  App.donateSeen = {
    get() {
      const v = App.storage ? App.storage.getJson(DONATE_KEY, null) : (() => {
        try { return JSON.parse(localStorage.getItem(DONATE_KEY) || 'null'); } catch (e) { return null; }
      })();
      if (v && Array.isArray(v.closed)) {
        donateMemory = {
          donated: !!v.donated,
          closed: v.closed.slice(-50),
          season: Array.isArray(v.season) ? v.season.slice(-12) : [],
        };
      }
      return donateMemory;
    },
    save(next) {
      donateMemory = {
        donated: !!(next && next.donated),
        closed: Array.isArray(next && next.closed) ? next.closed.slice(-50) : [],
        season: Array.isArray(next && next.season) ? next.season.slice(-12) : [],
      };
      if (App.storage) { App.storage.setJson(DONATE_KEY, donateMemory); return; }
      try { localStorage.setItem(DONATE_KEY, JSON.stringify(donateMemory)); } catch (e) { /* то же */ }
    },
  };

  App.donateMoment = (r, seen, seasonKey = null) => {
    const sm = (r && r.summary) || {};
    const files = sm.downloaded_files || 0;
    if (!r || !seen || !files || r.action) return null;
    const reached = App.DONATE_MILESTONES.filter((m) => files >= m);
    const milestone = reached.length ? reached[reached.length - 1] : 0;
    const closed = Array.isArray(seen.closed) ? seen.closed : [];
    const season = Array.isArray(seen.season) ? seen.season : [];
    const key = `m-${milestone}`;
    const eligible = r.state === 'done' || ((r.state === 'running' || r.state === 'waiting') && milestone);
    if (!eligible) return null;
    if (!seen.donated && !closed.includes(key)) {
      const moment = { key, milestone, files, bytes: sm.downloaded_bytes || 0 };
      if (r.state === 'done') return { ...moment, kind: 'done' };
      return { ...moment, kind: 'milestone' };
    }
    if (seasonKey && !season.includes(seasonKey)) {
      return { key: seasonKey, milestone, files, bytes: sm.downloaded_bytes || 0, kind: 'season' };
    }
    return null;
  };

  App.donateCard = (m, url, seasonKey = null) => {
    if (!m) return '';
    const festive = m.kind === 'season' || !!seasonKey;
    const isJan = new Date().getMonth() === 0;
    let title;
    if (m.kind === 'season') {
      title = isJan ? 'С Новым годом! Поддержите проект' : 'С наступающим! Поддержите проект к Новому году';
    } else if (m.kind === 'done') {
      title = festive
        ? (isJan ? 'Программа помогла? С Новым годом — поддержите проект' : 'Программа помогла? Поддержите проект к Новому году')
        : 'Программа помогла? Поддержите её';
    } else {
      // В «Готово» цифры уже крупно написаны выше — здесь не повторяем
      title = `Уже ${fmt.files(m.milestone)} на вашем компьютере`;
    }
    const body = festive
      ? 'Программа бесплатная, её делает один человек в свободное время. Поддерживали раньше? Все донаты под одним именем суммируются в «Больше всех помогли», а ваше новогоднее пожелание появится на доске поздравлений.'
      : 'Программа бесплатная, её делает один человек в свободное время. Любая сумма помогает её развивать, а ваше имя появится в «Нас поддерживают».';
    const doneLabel = m.kind === 'season' ? 'Уже поддержал в этом сезоне' : 'Уже поддерживаю';
    const openLabel = festive ? 'Поддержать к Новому году' : 'Поддержать проект';
    // В сезон в значке баннера — ёлка с огоньками (festive.js), в кнопке — контурная иконка
    const art = festive && App.festive && App.festive.art;
    const badgeIco = art ? art.miniTreeSvg() : icon(festive ? 'gift' : 'heart');
    const btnIco = icon(festive ? 'gift' : 'heart');
    const kind = esc(m.kind || '');
    const key = esc(m.key || '');
    return `<section class="banner donate${festive ? ' festive' : ''}" aria-label="Поддержать проект"><span class="b-icon">${badgeIco}</span>
      <div><h3>${esc(title)}</h3>
        <p>${body}</p>
        <div class="row actions">
          <a class="btn primary" href="${esc(safeHref(url, 'https://dalink.to/davronsvv'))}" target="_blank" rel="noopener"
            data-action="donate-open" data-key="${key}" data-kind="${kind}">${btnIco}${openLabel}</a>
          <button type="button" data-action="donate-later" data-key="${key}" data-kind="${kind}">Не сейчас</button>
          <button type="button" class="link" data-action="donate-done" data-key="${key}" data-kind="${kind}">${doneLabel}</button>
          <a class="link" href="#/support">Как это работает и QR</a>
        </div></div></section>`;
  };

  App.quietWhisper = (text, { iconName = 'heart', actionHtml = '' } = {}) => {
    if (!text) return '';
    if (App.donateSeen && App.donateSeen.get && App.donateSeen.get().donated) return '';
    const festive = !!(App.festive && App.festive.season && App.festive.season());
    const ico = icon(festive && iconName === 'heart' ? 'gift' : iconName);
    return `<div class="quiet-whisper"><span class="quiet-whisper-msg">${ico}<span>${esc(text)}</span></span>` +
      `<span class="row" style="gap:10px">${actionHtml}<a href="#/support">Поддержать проект</a></span></div>`;
  };

  // ── Уведомления браузера: «Готово», «Нужно ваше действие», «Всё доступное скачано» ──
  // Большой Диск качается сутками, его оставляют на ночь. Включает человек сам — переключателем
  // в «Настройках»; выбор помнит этот браузер, а разрешение хранит сам браузер
  const NOTIFY_KEY = 'yadisk-notify';
  let notifyMemory = { on: false, fired: [] };
  App.notifyPrefs = {
    get() {
      const v = App.storage ? App.storage.getJson(NOTIFY_KEY, null) : (() => {
        try { return JSON.parse(localStorage.getItem(NOTIFY_KEY) || 'null'); } catch (e) { return null; }
      })();
      if (v && Array.isArray(v.fired)) notifyMemory = { on: !!v.on, fired: v.fired.slice(-20) };
      return notifyMemory;
    },
    save(next) {
      notifyMemory = next;
      if (App.storage) { App.storage.setJson(NOTIFY_KEY, next); return; }
      try { localStorage.setItem(NOTIFY_KEY, JSON.stringify(next)); } catch (e) { /* то же */ }
    },
  };

  // Скачано всё, что есть у человека: и очередь пуста, и Безлимит с фото не остался неподключённым
  App.allSaved = (sm) => !!(sm && sm.complete && !sm.unlim_left_bytes);

  // О чём стоит сообщить в этом состоянии. «Нужно действие» — каждый раз, когда программа снова
  // ждёт человека; «Готово» и «Всё доступное скачано» — один раз за запуск (started_at):
  // отложенные файлы повторяются каждые 30 минут, и сообщение приходило бы всю ночь
  function attention(r) {
    if (!r) return null;
    const run = r.started_at || 0;
    if (r.state === 'needs_action') {
      // Вместо действия «настройка» бывает, когда ключ перестал работать, а Безлимит не подключён
      const a = r.action && r.action.id !== 'setup' ? r.action : null;
      return { key: 'action', kind: 'action', sticky: true, title: (a && a.title) || 'Нужно ваше действие',
        body: (a && a.text) || 'Откройте программу: на Главной написано, что сделать.' };
    }
    if (r.auto && (r.state === 'done' || r.state === 'waiting')) {
      // Автоматическая проверка идёт несколько раз в день: сообщаем, только если скачалось новое
      return r.state === 'done' && r.auto_new ? { key: `done:${run}`, kind: 'done', once: true, sticky: false,
        title: `Новые файлы сохранены: ${fmt.num(r.auto_new)}`, body: r.subline || '' } : null;
    }
    if (r.state === 'done') {
      const complete = App.allSaved(r.summary);
      return { key: `done:${run}`, kind: 'done', once: true, sticky: true,
        title: complete ? 'Готово: все файлы сохранены' : r.headline || 'Скачано почти всё', body: r.subline || '' };
    }
    if (r.state === 'waiting') {
      // Перезапуск после сбоя и «Яндекс не отвечает» — не повод звать человека: программа повторит сама
      const act = Object.values(r.sources || {}).filter((x) => x.enabled);
      const kinds = act.filter((x) => x.state === 'waiting').map((x) => x.wait_kind);
      if (act.some((x) => x.wait_kind === 'crash') || (kinds.length && kinds.every((k) => k === 'outage'))) return null;
      return { key: `wait:${run}`, kind: 'wait', once: true,
        title: 'Всё доступное скачано, ждём Яндекса', body: r.subline || '' };
    }
    return null;
  }

  // prev и cur — /api/status.rescue прошлого и этого опроса. prev = null — первый опрос после
  // загрузки страницы: молчим, человек и так смотрит на экран. fired — уже показанные разовые ключи.
  // То же состояние узнаём по виду, а не по ключу: в демо started_at меняется на каждом опросе
  App.notifyMoment = (prev, cur, fired = []) => {
    const now = attention(cur);
    if (!prev || !now) return null;
    const before = attention(prev);
    if (before && before.kind === now.kind) return null;
    if (now.once && fired.includes(now.key)) return null;
    return now;
  };

  // Метка в названии вкладки: среди десятка вкладок видно и без уведомлений
  App.titleMark = (r, offline) => {
    if (offline) return '● Программа не отвечает';
    if (r && r.state === 'needs_action') return '● Нужно действие';
    if (r && r.state === 'done') return '✓ Готово';
    return '';
  };

  const BASE_TITLE = document.title || 'Бэкап Яндекс.Диска';
  App.notify = {
    // unsupported — браузер не умеет, insecure — страница открыта не по 127.0.0.1 или localhost,
    // иначе ответ браузера: default (ещё не спрашивали), granted или denied
    status() {
      const N = window.Notification;
      if (typeof N === 'undefined') return 'unsupported';
      if (window.isSecureContext === false) return 'insecure';
      return N.permission || 'default';
    },
    enabled: () => App.notifyPrefs.get().on && App.notify.status() === 'granted',
    // Разрешение спрашиваем только по нажатию переключателя: без нажатия браузер вопрос и не покажет
    async enable() {
      let st = App.notify.status();
      if (st === 'default') {
        st = await new Promise((resolve) => {
          try {
            // Старый Safari отвечает через функцию, а не через обещание
            const p = window.Notification.requestPermission(resolve);
            if (p && p.then) p.then(resolve, () => resolve(App.notify.status()));
          } catch (e) {
            resolve(App.notify.status());
          }
        });
      }
      App.notifyPrefs.save({ ...App.notifyPrefs.get(), on: st === 'granted' });
      if (st === 'granted') {
        App.notify.show({ kind: 'test', title: 'Уведомления включены',
          body: 'Так браузер сообщит, когда всё скачается или программе понадобится ваше действие.' }, true);
      }
      return st;
    },
    disable() { App.notifyPrefs.save({ ...App.notifyPrefs.get(), on: false }); },
    show(m, force = false) {
      // Человек смотрит на вкладку — он и так всё видит на экране
      if (!force && document.visibilityState === 'visible' && document.hasFocus && document.hasFocus()) return null;
      try {
        const n = new window.Notification(m.title, { body: m.body || '', tag: `yadisk-${m.kind}`,
          requireInteraction: !!m.sticky, lang: 'ru' });
        n.onclick = () => {
          try { window.focus(); } catch (e) { /* окно уже на виду */ }
          n.close();
          App.go('#/home');
        };
        return n;
      } catch (e) {
        return null;  // Chrome на Android требует service worker — там обходимся без уведомлений
      }
    },
  };

  // На каждом опросе статуса: метка в названии вкладки и уведомление, если состояние сменилось.
  // prev = null — первый удачный опрос после загрузки страницы, cur = null — программа не ответила
  App.watchStatus = (prev, cur, offline) => {
    const r = cur ? cur.rescue : (App.state.status || {}).rescue;
    const mark = App.titleMark(r, offline);
    const title = mark ? `${mark} — ${BASE_TITLE}` : BASE_TITLE;
    if (document.title !== title) document.title = title;
    if (!prev || !cur) return;
    const prefs = App.notifyPrefs.get();
    const m = App.notifyMoment(prev.rescue, cur.rescue, prefs.fired);
    if (!m) return;
    // Разовое запоминаем, даже когда уведомления выключены: включат позже — старое не придёт
    if (m.once) App.notifyPrefs.save({ ...prefs, fired: [...prefs.fired, m.key].slice(-20) });
    if (App.notify.enabled()) App.notify.show(m);
  };

  // ── «Доступ»: ключ Диска, папка, доступ к Безлимиту (общий для настройки и «Настроек») ──
  const POLYGON_URL = 'https://yandex.ru/dev/disk/poligon/';
  const FORMS = {
    token: `<div class="access-form" data-form="token">
        <ol class="small muted" style="padding-left:18px">
          <li>Нажмите «Открыть страницу Яндекса» и войдите в аккаунт, файлы которого спасаете.</li>
          <li>Нажмите там «Получить OAuth-токен» и скопируйте длинную строку целиком.</li>
          <li>Вставьте её сюда и нажмите «Проверить и сохранить».</li>
        </ol>
        <div class="row" style="margin-top:12px"><a class="btn" href="${POLYGON_URL}" target="_blank" rel="noopener">${icon('external')}Открыть страницу Яндекса</a></div>
        <label class="field"><span>Ключ доступа (токен)</span>
          <input type="password" data-field="token-input" autocomplete="off" spellcheck="false" placeholder="y0_…"></label>
        <div class="row"><button type="button" class="primary" data-action="token-save">${icon('check')}Проверить и сохранить</button>
          <span class="small muted" data-field="token-result"></span></div></div>`,
    folder: `<div class="access-form" data-form="folder">
        <div class="field"><span>Куда сохранять файлы</span>
          <div class="path-row">
            <input type="text" data-field="folder-input" aria-label="Куда сохранять файлы" spellcheck="false" placeholder="D:\\YandexBackup">
            <button type="button" data-action="folder-pick">${icon('folder')}Выбрать папку</button></div></div>
        <p class="tiny">Лучше отдельная папка на диске, где хватит места, — подойдёт и внешний диск, например
          E:\\Яндекс Диск. Если сменить папку посреди скачивания, скачанное останется в старой папке,
          а остальное докачается в новую — второй раз ничего не качается.</p>
        <div class="row" style="margin-top:10px"><button type="button" class="primary" data-action="folder-save">${icon('check')}Сохранить папку</button>
          <span class="small muted" data-field="folder-result"></span></div></div>`,
    cookies: `<div class="access-form" data-form="cookies">
        <ol class="small muted" style="padding-left:18px">
          <li>Установите в браузер расширение Cookie-Editor.</li>
          <li>Откройте disk.yandex.ru (или ваш региональный домен Диска) и войдите в свой аккаунт.</li>
          <li>Нажмите на значок Cookie-Editor → Export → Export as JSON.</li>
          <li>Вставьте скопированное сюда или загрузите файл и нажмите «Сохранить доступ».</li>
        </ol>
        <p class="small" style="margin-top:8px"><a href="/guide" target="_blank" rel="noopener">Подробная инструкция с картинками</a></p>
        <p class="tiny" style="margin-top:4px">Подходят JSON из Cookie-Editor, cookies.txt (Netscape), Header String и Copy as cURL.</p>
        <label class="field"><span>Данные входа (cookies)</span>
          <textarea data-field="cookies-input" spellcheck="false" placeholder='[{"name":"Session_id", …}]'></textarea></label>
        <input type="file" accept=".json,.txt,application/json,text/plain" class="hidden" data-field="cookies-file">
        <div class="row"><button type="button" class="primary" data-action="cookies-save">${icon('check')}Сохранить доступ</button>
          <button type="button" class="small" data-action="cookies-pick-file">${icon('upload')}Загрузить из файла</button>
          <span class="small muted" data-field="cookies-result"></span></div></div>`,
  };
  let picking = false;  // открыто системное окно «Выбрать папку»
  const ROW_TITLES = { token: 'Ключ доступа к Диску', folder: 'Папка для файлов', cookies: 'Доступ к Безлимиту' };
  const ROW_ICON = { token: 'key', folder: 'folder', cookies: 'image' };

  App.Access = {
    // kinds — какие строки показать; open — какие формы сразу раскрыты
    mount(el, kinds = ['token', 'folder', 'cookies'], open = [], { buttons = true } = {}) {
      el.setAttribute('data-access', '1');
      el.dataset.buttons = buttons ? '1' : '0';
      el.innerHTML = kinds.map((k) => `<div class="access-row" data-row="${k}">
          <div class="what"><span class="icon-box">${icon(ROW_ICON[k])}</span><div class="what-text">
            <div class="what-title">${ROW_TITLES[k]}</div>
            <div class="state" data-field="${k}-line"><span class="dot" data-field="${k}-dot"></span><span data-field="${k}-state">…</span></div>
          </div></div>
          <div class="row" data-field="${k}-buttons"></div>
          <div class="${open.includes(k) ? '' : 'hidden'}" data-wrap="${k}" style="width:100%">${FORMS[k]}</div>
        </div>`).join('');
      if (!el._cookiesFileBound) {
        el._cookiesFileBound = true;
        el.addEventListener('change', (ev) => {
          const inp = ev.target;
          if (!inp || !inp.dataset || inp.dataset.field !== 'cookies-file') return;
          const file = inp.files && inp.files[0];
          if (!file) return;
          const reader = new FileReader();
          reader.onload = () => {
            const ta = el.querySelector('[data-field="cookies-input"]');
            if (ta) ta.value = String(reader.result || '');
            App.text(el.querySelector('[data-field="cookies-result"]'), `Загружен файл ${file.name} — нажмите «Сохранить доступ»`);
          };
          reader.readAsText(file, 'utf-8');
          inp.value = '';
        });
      }
    },
    update(el, s) {
      if (!el || !s) return;
      const q = (sel) => el.querySelector(sel);
      // Цветная точка у состояния: ok — работает, wait — проверить не удалось, err — нужно действие
      const tone = (k, cls) => {
        const dot = q(`[data-field="${k}-dot"]`);
        if (dot && dot.className !== `dot ${cls}`) dot.className = `dot ${cls}`;
        const line = q(`[data-field="${k}-line"]`);
        if (line) line.classList.toggle('err', cls === 'err');
      };
      const actionId = (((s.rescue || {}).action) || {}).id;
      const running = !!(s.pipeline && s.pipeline.running);
      const withButtons = el.dataset.buttons !== '0';
      const tok = s.token || {};
      if (q('[data-row="token"]')) {
        const acc = tok.account || {};
        App.text(q('[data-field="token-state"]'), tok.ok
          ? `Работает: ${tok.login || ''}${acc.total ? `, занято ${fmt.bytes(acc.used)} из ${fmt.bytes(acc.total)}` : ''}${
            acc.photo_unlim ? `, в Безлимите ${fmt.bytes(acc.photo_unlim)}` : ''}`
          : tok.overdraft ? `Ключ в порядке, но Диск переполнен${tok.total ? `: занято ${fmt.bytes(tok.used)} из ${
            fmt.bytes(tok.total)}` : ''}. Яндекс закрыл по ключу доступ, пока не продлена подписка — новый ключ не поможет`
          : tok.unreachable ? 'Яндекс сейчас не ответил на проверку — ключ, скорее всего, в порядке'
            : 'Не задан — без него обычный Диск не скачать');
        tone('token', tok.ok ? 'ok' : tok.overdraft ? 'err' : tok.unreachable ? 'wait' : actionId === 'token' ? 'err' : '');
        const tokWrap = q('[data-wrap="token"]');
        const tokOpen = !!(tokWrap && tokWrap.classList && !tokWrap.classList.contains('hidden'));
        App.html(q('[data-field="token-buttons"]'), !withButtons ? '' : tok.ok || tok.unreachable || tok.overdraft
          ? `<button type="button" class="small" data-action="toggle-form" data-form-kind="token" aria-expanded="${tokOpen}">Заменить ключ</button>` +
            '<button type="button" class="small danger" data-action="token-clear">Удалить ключ</button>'
          : `<button type="button" class="small primary" data-action="toggle-form" data-form-kind="token" aria-expanded="${tokOpen}">${icon('key')}Ввести ключ</button>`);
      }
      if (q('[data-row="folder"]')) {
        const cfg = s.config || {};
        const fsp = s.free_space || {};
        const space = (s.rescue || {}).space || {};
        const free = fsp.free != null ? ` · свободно ${fmt.bytes(fsp.free)}` : '';
        const short = space.short ? `<span class="note">Осталось скачать ${fmt.bytes(space.need)} — всё не поместится</span>` : '';
        const fat = fsp.fat ? `<span class="note">Диск в формате ${esc(fsp.fs || 'FAT32')}: файлы больше 4 ГБ на него не запишутся</span>` : '';
        App.html(q('[data-field="folder-state"]'),
          `${esc(cfg.download_dir || '—')}${cfg.download_dir_set ? '' : ' (по умолчанию)'}${free}${short}${fat}`);
        tone('folder', actionId === 'free_space' ? 'err' : short || fat || !cfg.download_dir_set ? 'wait' : 'ok');
        const linksRunning = !!(s.links && s.links.running);
        const dirLocked = running || linksRunning;
        const fWrap = q('[data-wrap="folder"]');
        // В мастере настройки кнопок рядом нет: спрятанную форму было бы нечем открыть снова
        if (dirLocked && withButtons && fWrap && fWrap.classList) fWrap.classList.add('hidden');
        const fOpen = !!(fWrap && fWrap.classList && !fWrap.classList.contains('hidden'));
        App.html(q('[data-field="folder-buttons"]'), dirLocked
          ? `<span class="tiny">Сменить папку можно после остановки скачивания${running ? '' : ' по ссылкам'}</span>`
          : !withButtons ? '' : `<button type="button" class="small" data-action="toggle-form" data-form-kind="folder" aria-expanded="${fOpen}">Сменить папку</button>`);
        const input = q('[data-field="folder-input"]');
        const fSave = q('[data-action="folder-save"]');
        if (input) {
          input.disabled = dirLocked;
          if (( !fOpen || !input.value ) && document.activeElement !== input) input.value = cfg.download_dir || '';
        }
        if (fSave) fSave.disabled = dirLocked;
        const fPick = q('[data-action="folder-pick"]');
        if (fPick) fPick.disabled = dirLocked || picking;
      }
      if (q('[data-row="cookies"]')) {
        const coo = s.cookies || {};
        App.text(q('[data-field="cookies-state"]'), coo.ok
          ? `Подключён${coo.count ? ` (${fmt.num(coo.count)} ${fmt.plural(coo.count, 'запись', 'записи', 'записей')})` : ''}`
          : 'Не подключён — нужен, чтобы скачать фото, загруженные с телефона');
        const unlimAction = ((((s.rescue || {}).sources || {}).unlim) || {}).action;
        tone('cookies', unlimAction === 'cookies' ? 'err' : coo.ok ? 'ok' : '');
        const cooWrap = q('[data-wrap="cookies"]');
        const cooOpen = !!(cooWrap && cooWrap.classList && !cooWrap.classList.contains('hidden'));
        App.html(q('[data-field="cookies-buttons"]'), !withButtons ? '' : coo.ok
          ? `<button type="button" class="small" data-action="toggle-form" data-form-kind="cookies" aria-expanded="${cooOpen}">Обновить доступ</button>` +
            '<button type="button" class="small danger" data-action="cookies-clear">Удалить доступ</button>'
          : `<button type="button" class="small primary" data-action="toggle-form" data-form-kind="cookies" aria-expanded="${cooOpen}">${icon('image')}Подключить Безлимит</button>`);
      }
    },
    open(el, kind) {
      const wrap = el && el.querySelector(`[data-wrap="${kind}"]`);
      if (!wrap) return;
      wrap.classList.remove('hidden');
      const toggle = el.querySelector(`[data-action="toggle-form"][data-form-kind="${kind}"]`);
      if (toggle) toggle.setAttribute('aria-expanded', 'true');
      const input = wrap.querySelector('input,textarea');
      if (input && !input.disabled) input.focus();
    },
  };

  const accessRoot = (btn) => btn.closest('[data-access]');
  const field = (root, name) => root.querySelector(`[data-field="${name}"]`);

  App.action('toggle-form', (btn) => {
    const root = accessRoot(btn);
    const wrap = root.querySelector(`[data-wrap="${btn.dataset.formKind}"]`);
    wrap.classList.toggle('hidden');
    const isOpen = !wrap.classList.contains('hidden');
    btn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
    if (isOpen) {
      const input = wrap.querySelector('input,textarea');
      if (input && !input.disabled) input.focus();
    }
  });

  App.action('token-save', (btn) => App.run(btn, async () => {
    const root = accessRoot(btn);
    const token = field(root, 'token-input').value.trim();
    const out = field(root, 'token-result');
    if (!token) return { ok: false, error: 'Вставьте ключ — длинную строку со страницы Яндекса' };
    App.text(out, 'Проверяю…');
    const check = await App.api.post('/api/config/token/check', { token });
    const c = check.data || {};
    if (!check.ok && c.ok !== false) { App.text(out, ''); return check; }  // сбой самой программы: ключ ни при чём
    if (!c.ok && !c.unreachable && !c.overdraft) {
      App.text(out, '');
      return { ok: false, error: `Ключ не подошёл: ${c.msg || check.error || 'Яндекс его не принял'}. Скопируйте его заново целиком.` };
    }
    const saved = await App.api.post('/api/config/token', { token });
    if (!saved.ok) { App.text(out, ''); return saved; }
    field(root, 'token-input').value = '';
    App.text(out, c.ok ? `Сохранено: ${c.login}`
      : c.overdraft ? 'Сохранено. Ключ рабочий, но Диск переполнен: Яндекс пустит к нему программу, когда продлите подписку.'
        : 'Сохранено. Яндекс сейчас не ответил на проверку — проверю позже.');
    root.dispatchEvent(new CustomEvent('access-saved', { bubbles: true, detail: { kind: 'token', warn: !!(c.overdraft || c.unreachable) } }));
    return { ok: true, data: { msg: 'Ключ сохранён' } };
  }));

  App.action('token-clear', async (btn) => {
    const yes = await App.confirm({ title: 'Удалить ключ доступа?', danger: true, ok: 'Удалить ключ',
      text: 'Обычный Диск перестанет скачиваться, пока вы не введёте ключ снова. Скачанные файлы останутся.' });
    if (yes) {
      const res = await App.run(btn, () => App.api.post('/api/config/token/clear'));
      if (res && res.ok) App.text(field(accessRoot(btn), 'token-result'), '');
    }
  });

  async function saveFolder(root) {
    const dir = field(root, 'folder-input').value.trim();
    if (!dir) return { ok: false, error: 'Укажите папку — например D:\\YandexBackup' };
    const res = await App.api.post('/api/config/download_dir', { download_dir: dir });
    if (res.ok) {
      const fsp = (res.data || {}).free_space || {};
      const fat = fsp.fat ? ` Диск в формате ${fsp.fs || 'FAT32'}: файлы больше 4 ГБ на него не запишутся — лучше диск в NTFS или exFAT.` : '';
      App.text(field(root, 'folder-result'), `Сохранено.${fat}`);
      root.dispatchEvent(new CustomEvent('access-saved', { bubbles: true, detail: { kind: 'folder', warn: !!fat } }));
      return { ok: true, data: { msg: `Папка сохранена.${fat}` } };
    }
    return res;
  }
  App.action('folder-save', (btn) => App.run(btn, () => saveFolder(accessRoot(btn))));
  // Системное окно выбора открывает сама программа: браузер не сообщает странице полный путь к папке
  App.action('folder-pick', (btn) => App.run(btn, async () => {
    const root = accessRoot(btn);
    const out = field(root, 'folder-result');
    App.text(out, 'Выберите папку в открывшемся окне…');
    picking = true;
    const res = await App.api.post('/api/config/pick_dir').finally(() => { picking = false; });
    App.text(out, '');
    if (!res.ok) return res;
    if (!res.data.picked) return { ok: true, data: {} };
    field(root, 'folder-input').value = res.data.path;
    return saveFolder(root);
  }));

  App.action('cookies-pick-file', (btn) => {
    const inp = field(accessRoot(btn), 'cookies-file');
    if (inp && inp.click) inp.click();
  });

  App.action('cookies-save', (btn) => App.run(btn, async () => {
    const root = accessRoot(btn);
    const raw = field(root, 'cookies-input').value.trim();
    if (!raw) return { ok: false, error: 'Вставьте данные из Cookie-Editor (Export → Export as JSON)' };
    // Формат разбирает сервер: JSON, Header String и cookies.txt — и сразу спрашивает Яндекс,
    // пускает ли он с этими данными
    App.text(field(root, 'cookies-result'), 'Проверяю у Яндекса…');
    const res = await App.api.post('/api/cookies', { text: raw });
    if (res.ok) {
      field(root, 'cookies-input').value = '';
      const live = (res.data || {}).live || {};
      App.text(field(root, 'cookies-result'), live.unreachable
        ? 'Сохранено. Яндекс сейчас не ответил на проверку — проверю при скачивании.'
        : 'Сохранено: Яндекс пускает с этими данными');
      root.dispatchEvent(new CustomEvent('access-saved', { bubbles: true, detail: { kind: 'cookies' } }));
      return { ok: true, data: { msg: 'Доступ к Безлимиту сохранён' } };
    }
    App.text(field(root, 'cookies-result'), '');
    return res;
  }));

  App.action('cookies-clear', async (btn) => {
    const yes = await App.confirm({ title: 'Удалить доступ к Безлимиту?', danger: true, ok: 'Удалить доступ',
      text: 'Фото из Безлимита перестанут скачиваться, пока вы не подключите доступ снова. Скачанное останется.' });
    if (yes) {
      const res = await App.run(btn, () => App.api.post('/api/cookies/clear'));
      if (res && res.ok) App.text(field(accessRoot(btn), 'cookies-result'), '');
    }
  });

  // ── Общие действия ──
  // Уже в «Настройках» — только показываем нужное место: заход на экран заново сбросил бы
  // несохранённый выбор файлов и папок
  const toSettings = () => {
    if (App.state.route === 'settings') App.screens.settings.reveal();
    else App.go('#/settings');
  };
  App.action('go-access', (btn) => {
    App.pendingAccessFocus = btn.dataset.field;
    toSettings();
  });
  // К отдельной настройке: data-target — id её строки
  App.action('go-setting', (btn) => {
    App.pendingSetting = btn.dataset.target;
    toSettings();
  });
  App.action('go-folders', () => {
    App.pendingFoldersFocus = true;
    toSettings();
  });
  App.action('go-setup', () => App.go('#/setup'));
  App.action('rescue-start', (btn) => App.run(btn, () => App.api.post('/api/rescue/start')));
  App.action('rescue-stop', async (btn) => {
    const yes = await App.confirm({ title: 'Остановить скачивание?', ok: 'Остановить',
      text: 'Уже скачанное сохранено. «Продолжить» докачает остальное без повторов.' });
    if (yes) App.run(btn, () => App.api.post('/api/start/stop'));
  });
  App.action('retry-now', (btn) => App.run(btn, () => App.api.post('/api/rescue/retry_now')));
  App.action('relist', (btn) => App.run(btn, () =>
    App.api.post('/api/rescue/relist', { source: btn.dataset.source })));
  App.action('retry-failed', (btn) => App.run(btn, () =>
    App.api.post('/api/rescue/retry_failed', { source: btn.dataset.source || 'all' })));
  App.action('open-folder', (btn) => App.run(btn, () =>
    App.api.post('/api/open_folder', { which: btn.dataset.which || 'download' })));
  App.action('create-shortcut', (btn) => App.run(btn, () =>
    App.api.post('/api/shortcut/desktop')));
  App.action('copy-path', async (btn) => {
    try {
      await navigator.clipboard.writeText(btn.dataset.path || '');
      App.toast('Путь скопирован', 'ok');
    } catch (e) {
      App.toast(btn.dataset.path || '', 'info', 8000);
    }
  });
})();
