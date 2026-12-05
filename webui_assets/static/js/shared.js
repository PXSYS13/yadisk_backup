/* Общие утилиты интерфейса: безопасное хранилище, слияние запросов, проверка ссылок,
   индикатор активности, форматирование дат, захват фокуса в модалках и общая таблица файлов. */
(function () {
  'use strict';
  const App = (window.App = window.App || {});
  const esc = (s) => (App.esc ? App.esc(s) : String(s == null ? '' : s));
  const fmt = App.fmt || {};
  const icon = (name, cls) => (App.icon ? App.icon(name, cls) : '');

  // ── Хранилище: обёртка над localStorage с резервом в памяти (приватный режим) ──
  const memStore = Object.create(null);
  App.storage = {
    get(key, fallback = null) {
      try {
        const v = localStorage.getItem(key);
        if (v !== null) {
          memStore[key] = v;
          return v;
        }
        return fallback;
      } catch (e) {
        return Object.prototype.hasOwnProperty.call(memStore, key) ? memStore[key] : fallback;
      }
    },
    set(key, val) {
      const str = String(val);
      memStore[key] = str;
      try { localStorage.setItem(key, str); } catch (e) { /* приватный режим — память страницы */ }
    },
    getJson(key, fallback = null) {
      const raw = App.storage.get(key, null);
      if (raw == null) return fallback;
      try {
        const parsed = JSON.parse(raw);
        return parsed == null ? fallback : parsed;
      } catch (e) {
        return fallback;
      }
    },
    setJson(key, val) {
      App.storage.set(key, JSON.stringify(val));
    },
  };

  // ── Асинхронный коалесер: один запрос в полёте + один повтор, если позвали снова ──
  App.coalesce = (fn) => {
    let inFlight = false;
    let again = false;
    let nextArgs = null;
    let activePromise = null;
    return function coalesced(...args) {
      if (inFlight && activePromise) {
        again = true;
        nextArgs = args;
        return activePromise;
      }
      inFlight = true;
      let curArgs = args;
      activePromise = (async () => {
        let result;
        try {
          do {
            again = false;
            nextArgs = null;
            result = await fn(...curArgs);
            if (again && nextArgs) curArgs = nextArgs;
          } while (again);
        } finally {
          inFlight = false;
          again = false;
          nextArgs = null;
          activePromise = null;
        }
        return result;
      })();
      return activePromise;
    };
  };

  // ── Проверка URL для динамических href: только http(s), локальные / и якоря # ──
  App.safeHref = (url, fallback = '#') => {
    const raw = String(url == null ? '' : url).trim();
    if (!raw) return fallback;
    if (/[\u0000-\u001f\u007f]/.test(raw)) return fallback;
    if (/^https?:\/\//i.test(raw)) return raw;
    if (raw.startsWith('#')) return raw;
    if (raw.startsWith('/') && !raw.startsWith('//')) return raw;
    return fallback;
  };

  // ── Индикатор активности («Программа работает · последнее действие …») ──
  const DEFAULT_STALE_SEC = 180;
  App.heartbeatHtml = ({
    running = false,
    lastActivityAt = null,
    now = Date.now() / 1000,
    staleSec = DEFAULT_STALE_SEC,
    allowStale = true,
    waiting = false,
    nextRetryAt = null,
    paused = false,
  } = {}) => {
    if (waiting) {
      return `<span class="heartbeat">${icon('clock')}Ждём Яндекса${nextRetryAt ? ` — следующая попытка в ${esc(fmt.hhmm(nextRetryAt))}` : ''}</span>`;
    }
    if (!running) {
      return paused ? `<span class="heartbeat">${icon('hourglass')}На паузе</span>` : '';
    }
    if (!lastActivityAt) {
      return `<span class="heartbeat">${icon('activity')}Запускаю…</span>`;
    }
    const ago = now - lastActivityAt;
    if (allowStale && ago > staleSec) {
      return `<span class="heartbeat stale">${icon('hourglass')}Последний отклик ${esc(fmt.ago(ago, lastActivityAt))} — ` +
        'Яндекс отвечает медленно или качается большой файл</span>';
    }
    return `<span class="heartbeat">${icon('activity')}Программа работает · последнее действие ${esc(fmt.ago(ago, lastActivityAt))}</span>`;
  };

  // ── Общее форматирование даты и времени: дд.мм чч:мм (ru-RU) ──
  App.fmtDateTime = (ts, fallback = '') => {
    if (!ts) return fallback;
    const num = Number(ts);
    if (!Number.isFinite(num)) return fallback;
    const d = new Date(num * 1000);
    if (Number.isNaN(d.getTime())) return fallback;
    try {
      return d.toLocaleString('ru-RU', {
        day: '2-digit',
        month: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
      });
    } catch (e) {
      return (fmt.hhmm && fmt.hhmm(num)) || fallback;
    }
  };

  // ── Доступный захват фокуса в модальном окне (стек вложенных окон, Tab/Shift+Tab, Esc) ──
  const FOCUSABLE_SEL = 'a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])';
  const trapStack = [];
  let trapListenerBound = false;

  function getFocusables(root) {
    if (!root || typeof root.querySelectorAll !== 'function') return [];
    return [...root.querySelectorAll(FOCUSABLE_SEL)].filter((el) => {
      if (el.disabled) return false;
      if (typeof el.closest === 'function' && el.closest('.hidden')) return false;
      return true;
    });
  }

  function onTrapKeydown(ev) {
    if (!trapStack.length) return;
    // Поверх модалки может быть открыт диалог подтверждения App.confirm — уступаем ему
    if (typeof document.querySelector === 'function' && document.querySelector('#dialog-root .dialog-backdrop')) return;
    const top = trapStack[trapStack.length - 1];
    if (!top) return;
    if (ev.key === 'Escape') {
      ev.preventDefault();
      if (typeof top.onClose === 'function') top.onClose();
      return;
    }
    if (ev.key === 'Tab') {
      const list = getFocusables(top.modalEl);
      if (!list.length) {
        ev.preventDefault();
        return;
      }
      const first = list[0];
      const last = list[list.length - 1];
      const cur = document.activeElement;
      const inside = typeof top.modalEl.contains === 'function' ? top.modalEl.contains(cur) : list.includes(cur);
      if (ev.shiftKey) {
        if (!inside || cur === first) {
          ev.preventDefault();
          if (typeof last.focus === 'function') last.focus();
        }
      } else if (!inside || cur === last) {
        ev.preventDefault();
        if (typeof first.focus === 'function') first.focus();
      }
    }
  }

  App.trapFocus = (modalEl, onClose) => {
    if (!modalEl) return () => {};
    const prevFocus = document.activeElement || null;
    const entry = { modalEl, onClose, prevFocus };
    trapStack.push(entry);
    if (!trapListenerBound && typeof document.addEventListener === 'function') {
      trapListenerBound = true;
      document.addEventListener('keydown', onTrapKeydown);
    }
    const list = getFocusables(modalEl);
    if (list.length && typeof list[0].focus === 'function') {
      list[0].focus();
    } else if (typeof modalEl.focus === 'function') {
      if (typeof modalEl.setAttribute === 'function' && !modalEl.getAttribute?.('tabindex')) {
        modalEl.setAttribute('tabindex', '-1');
      }
      modalEl.focus();
    }
    let released = false;
    return function release() {
      if (released) return;
      released = true;
      const idx = trapStack.lastIndexOf(entry);
      if (idx !== -1) trapStack.splice(idx, 1);
      if (!trapStack.length && trapListenerBound && typeof document.removeEventListener === 'function') {
        trapListenerBound = false;
        document.removeEventListener('keydown', onTrapKeydown);
      }
      if (prevFocus && typeof prevFocus.focus === 'function' && prevFocus.isConnected !== false) {
        prevFocus.focus();
      }
    };
  };

  // ── Общий помощник таблицы файлов («Подробнее» и «По ссылке») ──
  const FILE_BADGES = {
    downloaded: ['ok', 'скачан'],
    queued: ['', 'в очереди'],
    deferred: ['wait', 'ждёт Яндекса'],
    failed: ['err', 'не скачался'],
    excluded: ['', 'не выбран'],
    limited: ['wait', 'лимит Яндекса'],
  };

  App.FileTable = {
    BADGES: FILE_BADGES,

    tabsHtml(tabs, activeStatus, action) {
      return tabs.map(([st, label, n]) => {
        const active = activeStatus === st;
        return `<button type="button" class="seg-tab${active ? ' active' : ''}" aria-pressed="${active ? 'true' : 'false'}" ` +
          `data-action="${esc(action)}" data-status="${esc(st)}">` +
          `${esc(label)}${n != null ? ` <span class="cnt">${fmt.num(n)}</span>` : ''}</button>`;
      }).join('');
    },

    subtabsHtml(subs, activeStatus, action) {
      return subs.map(([st, label, n]) => {
        const active = activeStatus === st;
        return `<button type="button" class="sub-tab${active ? ' active' : ''}" aria-pressed="${active ? 'true' : 'false'}" ` +
          `data-action="${esc(action)}" data-status="${esc(st)}">` +
          `${esc(label)}${n != null ? ` (${fmt.num(n)})` : ''}</button>`;
      }).join('');
    },

    rowHtml(item, { pickHtml = '', actionHtml = '', badges = FILE_BADGES } = {}) {
      const [cls, label] = item.trashed
        ? ['', 'в Корзине Яндекса']
        : item.ignored
          ? ['', 'забыт']
          : (badges[item.state] || ['', item.state_label || item.state]);
      const detail = item.trashed
        ? 'копия на компьютере, оригинал в Корзине Яндекса'
        : item.state === 'downloaded'
          ? (item.downloaded_at ? App.fmtDateTime(item.downloaded_at) : 'уже в папке')
          : (item.reason || (item.state === 'queued' ? 'ждёт своей очереди' : ''));
      const dirLine = item.dir && item.dir !== '/' ? `<div class="file-path">${esc(item.dir)}</div>` : '';
      return `<tr>${pickHtml}<td class="name">${esc(item.name)}${item.preview ? ' <span class="badge">есть превью</span>' : ''}${dirLine}</td>` +
        `<td>${item.size ? fmt.bytes(item.size) : '—'}</td>` +
        `<td><span class="badge ${cls}">${esc(label)}</span></td>` +
        `<td class="small muted">${esc(detail)}</td>${actionHtml}</tr>`;
    },

    renderTable(bodyEl, { headHtml, rowsHtml }) {
      if (!bodyEl) return;
      const prevScroll = bodyEl.querySelector ? bodyEl.querySelector('.scroll') : null;
      const savedScrollTop = prevScroll ? prevScroll.scrollTop : 0;
      App.html(bodyEl, `<div class="scroll"><table class="list"><thead><tr>${headHtml}</tr></thead><tbody>${rowsHtml}</tbody></table></div>`);
      if (savedScrollTop) {
        const nextScroll = bodyEl.querySelector ? bodyEl.querySelector('.scroll') : null;
        if (nextScroll) nextScroll.scrollTop = savedScrollTop;
      }
    },

    pagerHtml(data, itemsLen, pageAction) {
      const total = (data && data.total) || 0;
      const limit = (data && data.limit) || 100;
      const page = (data && data.page) || 1;
      const pages = (data && data.pages) || 1;
      const from = (page - 1) * limit + 1;
      const to = Math.min(total, from + itemsLen - 1);
      if (total > limit) {
        return `<span class="tiny">Показаны ${fmt.num(from)}–${fmt.num(to)} из ${fmt.num(total)}</span>` +
          `<div class="row" style="gap:6px"><button type="button" class="small" data-action="${esc(pageAction)}" data-page="${page - 1}"${page <= 1 ? ' disabled' : ''}>Назад</button>` +
          `<span class="tiny">Стр. ${fmt.num(page)} из ${fmt.num(pages)}</span>` +
          `<button type="button" class="small" data-action="${esc(pageAction)}" data-page="${page + 1}"${page >= pages ? ' disabled' : ''}>Далее</button></div>`;
      }
      return `<span class="tiny">Всего: ${fmt.files(total)}</span>`;
    },

    syncExports({ csvEl, txtEl, baseUrl, buildParams }) {
      if (csvEl) csvEl.href = App.safeHref(`${baseUrl}?${buildParams({ format: 'csv' })}`, '#');
      if (txtEl) txtEl.href = App.safeHref(`${baseUrl}?${buildParams({ format: 'txt' })}`, '#');
    },

    bindSearch(inputEl, onChange, delay = 280) {
      let timer = null;
      const cancel = () => {
        clearTimeout(timer);
        timer = null;
      };
      if (inputEl && inputEl.addEventListener) {
        inputEl.addEventListener('input', () => {
          cancel();
          timer = setTimeout(() => {
            timer = null;
            onChange((inputEl.value || '').trim());
          }, delay);
        });
      }
      return { cancel };
    },
  };
})();
