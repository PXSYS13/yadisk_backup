/* Главная: с одного взгляда видно, идёт ли скачивание, что уже скачано, на каком этапе
   каждая часть и что делать дальше. */
(function () {
  'use strict';
  const App = window.App;
  const { esc, fmt, byId } = App;
  const icon = App.icon;
  const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : s);

  // Столько секунд без единой строки от задач — повод сказать, что Яндекс отвечает медленно
  const STALE_SEC = 180;
  let lastCelebratedAt = null;
  let burstUntil = 0;

  const isSetup = (r) => !!(r.action && r.action.id === 'setup');
  const nowOf = (r) => r.now || Date.now() / 1000;

  // Обе части ещё проверяют доступ или получают список — скачивание не началось
  function preparing(r) {
    const act = Object.values(r.sources || {}).filter((x) => x.enabled);
    return r.state === 'running' && act.length > 0 && act.every((x) => x.state === 'checking' || x.state === 'listing');
  }

  function summaryAction(big = false) {
    if (!App.festive || !App.festive.season || !App.festive.season()) return '';
    if (App.festive.mode && App.festive.mode() === 'plain') return '';
    const yr = App.festive.summaryYear ? App.festive.summaryYear() : new Date().getFullYear();
    return `<button type="button" class="btn-festive-gold${big ? ' big' : ''}" data-action="year-summary-open">${icon('award')}Итоги ${yr} года</button>`;
  }

  function heroActions(r, s) {
    const failed = (r.summary || {}).failed_files || 0;
    // Настройка нужна и после прошлого запуска (ключ и доступ удалили) — тогда состояние
    // «готово» или «нужно действие», и без этой кнопки карточка оставалась без кнопок
    if (isSetup(r)) return `<button type="button" class="primary big" data-action="go-setup">Начать настройку${icon('arrow')}</button>`;
    switch (r.state) {
      case 'idle':
        return `<button type="button" class="primary big" data-action="rescue-start">${icon('download')}Сохранить мои файлы</button>${summaryAction(false)}`;
      case 'running':
        return `<button type="button" class="big" data-action="rescue-stop">${icon('stop')}Остановить</button>` +
          `<button type="button" class="ghost big" data-action="open-folder" data-which="download">${icon('folder')}Открыть папку</button>${summaryAction(false)}`;
      case 'waiting':
        return `<button type="button" class="primary big" data-action="retry-now">${icon('refresh')}Попробовать сейчас</button>` +
          `<button type="button" data-action="rescue-stop">${icon('stop')}Остановить</button>${summaryAction(false)}`;
      case 'needs_action':
        return r.running ? `<button type="button" data-action="rescue-stop">${icon('stop')}Остановить</button>` : App.actionButtons(r.action, s, true);
      case 'done':
        return ((r.summary || {}).unlim_left_bytes
          ? `<button type="button" class="primary big" data-action="go-access" data-field="cookies">${icon('key')}Подключить Безлимит</button>` : '') +
          `<button type="button" class="${(r.summary || {}).unlim_left_bytes ? '' : 'primary '}big" data-action="open-folder" data-which="download">${icon('folder')}Открыть папку</button>` +
          (failed ? `<button type="button" data-action="retry-failed" data-source="all">${icon('refresh')}Повторить для ${fmt.filesOf(failed)}</button>` : '') +
          `<button type="button" data-action="relist" data-source="all">${icon('download')}Проверить новые файлы</button>${summaryAction(true)}`;
      case 'stopped':
        return `<button type="button" class="primary big" data-action="rescue-start">${icon('play')}Продолжить</button>${summaryAction(false)}`;
      default:
        return summaryAction(false);
    }
  }

  // Плашка состояния: живой пульс, пока программа работает
  function pill(r, offline) {
    const p = (cls, text) => `<span class="pill ${cls}"><span class="pdot"></span>${esc(text)}</span>`;
    if (offline) return p('err', 'Программа не отвечает');
    const running = r.started_at && r.running ? nowOf(r) - r.started_at : null;
    const since = running == null ? '' : running < 60 ? ' · только начали' : ` · ${fmt.duration(running)}`;
    switch (r.state) {
      case 'running': return p('live', (preparing(r) ? 'Готовлюсь к скачиванию' : 'Идёт скачивание') + since);
      case 'waiting': {
        const kinds = Object.values(r.sources || {}).filter((x) => x.state === 'waiting').map((x) => x.wait_kind);
        const what = kinds.includes('crash') ? 'Перезапуск' : kinds.length && kinds.every((k) => k === 'outage')
          ? 'Яндекс не отвечает' : 'Ждём Яндекса';
        return p('wait', `${what}${r.next_retry_at ? ` · повтор в ${fmt.hhmm(r.next_retry_at)}` : ''}`);
      }
      case 'needs_action': return p('err', 'Нужно ваше действие');
      case 'done': return p('ok', 'Готово');
      case 'stopped': return p('', 'На паузе');
      default: return isSetup(r) ? p('', 'Нужна настройка') : p('ok', 'Всё готово к запуску');
    }
  }

  // «Программа работает · последнее действие 3 сек назад»
  function heartbeat(r, offline) {
    if (offline || !r.running || !(r.state === 'running' || r.state === 'needs_action')) return '';
    if (App.heartbeatHtml) {
      return App.heartbeatHtml({
        running: true,
        lastActivityAt: r.last_activity_at,
        now: nowOf(r),
        staleSec: STALE_SEC,
        allowStale: !preparing(r),
      });
    }
    const last = r.last_activity_at;
    if (!last) return `<span class="heartbeat">${icon('activity')}Запускаю…</span>`;
    const ago = nowOf(r) - last;
    if (ago > STALE_SEC && !preparing(r)) {
      return `<span class="heartbeat stale">${icon('hourglass')}Последний отклик ${esc(fmt.ago(ago, last))} — Яндекс отвечает медленно или качается большой файл</span>`;
    }
    return `<span class="heartbeat">${icon('activity')}Программа работает · последнее действие ${esc(fmt.ago(ago, last))}</span>`;
  }

  function visual(r, offline) {
    const sm = r.summary || {};
    if (offline) return `<div class="hero-art off">${icon('power')}</div>`;
    if (isSetup(r)) return `<div class="hero-art">${icon('cloud-down')}</div>`;
    if (preparing(r)) {
      const found = Object.values(r.sources || {}).reduce((n, x) => n + (x.listing_found || 0), 0);
      return App.ring({ spin: true, label: found ? fmt.num(found) : '…', caption: found ? 'файлов уже найдено' : 'получаю список' });
    }
    const total = sm.selected_files || 0;
    if (r.state === 'idle' && !sm.downloaded_files) return `<div class="hero-art">${icon('download')}</div>`;
    if (r.state === 'done' && App.allSaved(sm)) {
      if (App.festive && App.festive.season() && (!App.festive.mode || App.festive.mode() !== 'plain')) {
        return `<div class="hero-art ok festive" role="img" aria-label="Все файлы сохранены"><span>${icon('check')}</span><span class="festive-star" aria-hidden="true">${icon('star')}</span></div>`;
      }
      return `<div class="hero-art ok" role="img" aria-label="Все файлы сохранены"><span>${icon('check')}</span></div>`;
    }
    return App.ring({ done: sm.downloaded_files || 0, wait: sm.deferred_files || 0, fail: sm.failed_files || 0, total,
      label: fmt.pctText(sm.downloaded_files || 0, total), caption: 'сохранено' });
  }

  function tile(cls, label, value, sub) {
    return `<div class="stat ${cls}"><div class="s-label"><span class="s-dot"></span>${esc(label)}</div>
      <div class="s-value">${value}</div><div class="s-sub">${sub}</div></div>`;
  }

  // Всё скачано и ничего не ждёт: пустые «ждут Яндекса» и «в очереди» уступают место свежести копии
  function freshTiles(r, s) {
    const listed = Math.max(0, ...Object.values(r.sources || {}).map((x) => (x.enabled && x.listed_at) || 0));
    const found = !r.auto ? '' : r.auto_new ? ` · новых: ${fmt.num(r.auto_new)}` : ' · новых нет';
    const a = s.autocheck || {};
    return tile('', 'Список проверен', listed ? fmt.hhmm(listed) : '—', listed ? `${fmt.day(listed)}${found}` : 'ещё не собран') +
      (a.next_at
        ? tile('', 'Следующая проверка', fmt.hhmm(a.next_at), `${fmt.day(a.next_at)}, автоматически`)
        : tile('', 'Следующая проверка', '—',
          `<button type="button" class="link" data-action="go-setting" data-target="set-autocheck">${
            a.hours ? 'настроить' : 'включить автоматическую'}</button>`));
  }

  function stats(r, s, offline) {
    if (offline) return '';
    const sm = r.summary || {};
    const src = r.sources || {};
    if (isSetup(r)) {
      return `<ol class="how">
        <li><span class="n">1</span><div><b>Подключите Диск</b>Ключ доступа — одна строка со страницы Яндекса</div></li>
        <li><span class="n">2</span><div><b>Выберите папку</b>Куда сложить файлы на этом компьютере</div></li>
        <li><span class="n">3</span><div><b>Нажмите «Сохранить»</b>Дальше программа всё сделает сама</div></li></ol>`;
    }
    if (r.state === 'idle') {
      const part = (name, title) => {
        const x = src[name] || {};
        const f = x.files || {};
        const b = x.bytes || {};
        if (!x.configured) return tile('', title, '—', 'не подключён');
        if (!f.total) return tile('', title, '?', 'список получу при запуске');
        return tile('', title, fmt.num(f.selected), `${fmt.plural(f.selected, 'файл', 'файла', 'файлов')} · ${fmt.bytes(b.selected || b.total)}`);
      };
      const free = s.free_space && s.free_space.free != null ? fmt.bytes(s.free_space.free) : '—';
      return `<div class="stats">${part('disk', 'Обычный Диск')}${part('unlim', 'Безлимит')}
        ${tile('ok', 'Уже скачано', fmt.num(sm.downloaded_files || 0), fmt.bytes(sm.downloaded_bytes || 0))}
        ${tile('', 'Свободно', free, 'на диске с папкой')}</div>`;
    }
    if (preparing(r)) {
      const part = (name, title) => {
        const x = src[name] || {};
        if (!x.enabled) return '';
        return tile('run', title, x.listing_found ? fmt.num(x.listing_found) : '…',
          x.state === 'checking' ? 'проверяю доступ' : 'файлов найдено, ищу дальше');
      };
      return `<div class="stats">${part('disk', 'Обычный Диск')}${part('unlim', 'Безлимит')}</div>`;
    }
    const left = sm.left_files || 0;
    const etas = Object.values(src).map((x) => x.eta_sec).filter(Boolean);
    const eta = etas.length ? Math.max(...etas) : null;
    const done = tile('ok', 'Скачано', fmt.num(sm.downloaded_files || 0),
      `${fmt.bytes(sm.downloaded_bytes || 0)} · из ${fmt.filesOf(sm.selected_files || 0)}`);
    const wait = tile('wait', 'Ждут Яндекса', fmt.num(sm.deferred_files || 0), sm.deferred_files
      ? (r.next_retry_at ? `повтор в ${fmt.hhmm(r.next_retry_at)}` : r.running ? 'программа повторит сама' : 'повторю после «Продолжить»') : 'таких пока нет');
    const queue = tile('', 'В очереди', fmt.num(left), left ? (eta ? `осталось ≈ ${fmt.duration(eta)}` : 'ждут своей очереди') : 'очередь пуста');
    let fourth;
    const rc = r.recent;
    if (r.state === 'running') {
      fourth = rc
        ? tile('run', cap(fmt.lastMinutes(rc.window_sec)), `+${fmt.num(rc.checked)}`,
          `скачано ${fmt.num(rc.done)}, отложено ${fmt.num(Math.max(0, rc.checked - rc.done))}`)
        : tile('run', 'Скорость', '…', 'считаю — нужно полминуты');
    } else if (sm.failed_files) {
      fourth = tile('err', 'Не скачались', fmt.num(sm.failed_files), 'повторить или забыть');
    } else if (sm.preview_only_files) {
      fourth = tile('violet', 'Есть превью', fmt.num(sm.preview_only_files), 'уменьшенные копии фото');
    } else {
      // Большую папку программа не успевает посчитать целиком — тогда «больше X»;
      // на телефоне «больше» уходит на свою строку, а не обрезает число многоточием
      const folder = (src.disk || {}).folder || {};
      fourth = folder.size_partial
        ? tile('wrap', 'В папке', `<small>больше</small> ${fmt.bytes(folder.size_bytes || 0)}`,
          'уже на вашем диске')
        : tile('', 'В папке', fmt.bytes(folder.size_bytes || 0), 'уже на вашем диске');
    }
    const fresh = r.state === 'done' && !left && !sm.deferred_files;
    return `<div class="stats">${done}${fresh ? freshTiles(r, s) : wait + queue}${fourth}</div>`;
  }

  function folderNames(folders) {
    const names = folders.map((p) => p.replace(/^disk:\/*/, ''));
    return names.slice(0, 2).join(', ') + (names.length > 2 ? ` и ещё ${names.length - 2}` : '');
  }

  function whatLine(s) {
    const st = s.settings || {};
    const labels = st.category_labels || {};
    const folders = st.disk_folders && st.disk_folders.length ? st.disk_folders : null;
    const sources = (st.sources || ['disk', 'unlim']).map((x) => (x !== 'disk' ? 'Безлимит'
      : folders ? `Диск (папки: ${folderNames(folders)})` : 'Диск')).join(' и ');
    const cats = st.categories ? st.categories.map((c) => labels[c] || c).join(', ') : 'все файлы';
    return `Что скачиваем: ${esc(sources)} — ${esc(cats)}${st.gentle ? ' · бережный режим' : ''} · <a href="#/settings">изменить</a>`;
  }

  // Спокойное пояснение, пока часть файлов ждёт Яндекса: они не потеряны
  function reassure(r, offline) {
    // Плашка про молчащие серверы говорит то же самое — тогда строка в карточке не нужна
    if (offline || r.notice || r.state !== 'waiting' || !((r.summary || {}).deferred_files)) return '';
    return `<p class="reassure">${icon('shield-check')}<span>Файлы не потеряны — они на серверах Яндекса,
      которые сейчас не отвечают. Программа повторит сама.</span></p>`;
  }

  // Карточка «Поддержать» прячется сразу, не дожидаясь следующего опроса статуса
  function closeDonate(key, donated, kind = '') {
    const seen = App.donateSeen.get();
    const season = Array.isArray(seen.season) ? seen.season : [];
    const sKey = App.festive && App.festive.seasonKey ? App.festive.seasonKey() : null;
    if (kind === 'season') {
      const nextSeason = key && !season.includes(key) ? [...season, key] : season;
      App.donateSeen.save({ donated: seen.donated, closed: seen.closed, season: nextSeason });
    } else {
      const nextClosed = key && !seen.closed.includes(key) ? [...seen.closed, key] : seen.closed;
      const nextSeason = sKey && !season.includes(sKey) ? [...season, sKey] : season;
      App.donateSeen.save({ donated: seen.donated || donated, closed: nextClosed, season: nextSeason });
    }
    App.html(byId('home-donate'), '');
    byId('home-donate').classList.add('hidden');
  }

  App.action('donate-open', (el, ev) => {
    if (ev && (ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.button === 1)) return;
    const href = App.safeHref ? App.safeHref(el.href, 'https://dalink.to/davronsvv') : el.href;
    window.open(href, '_blank', 'noopener');
    closeDonate(el.dataset.key, false, el.dataset.kind);
  });
  App.action('donate-later', (el) => closeDonate(el.dataset.key, false, el.dataset.kind));
  App.action('donate-done', (el) => {
    if (el && el.dataset && el.dataset.kind === 'season') {
      closeDonate(el.dataset.key, false, 'season');
    } else {
      closeDonate('', true, '');
    }
    App.toast('Спасибо, что поддерживаете проект!', 'ok');
  });

  App.action('update-hide', (el) => {
    App.updateHidden.save(el.dataset.version);
    App.html(byId('home-update'), '');
    App.toast('Скрыто до следующей версии. Ссылка на обновление осталась в «Помощи»', 'ok');
  });

  App.screens.home = {
    mount(el) {
      el.innerHTML = `<div id="home-banner"></div>
        <div id="home-update"></div>
        <section class="card hero" id="home-hero" aria-labelledby="home-headline">
          <div class="hero-top"><span id="home-pill"></span>
            <span class="hero-top-end"><span id="home-beat"></span><span id="home-flag"></span></span></div>
          <div class="hero-body">
            <div id="home-visual"></div>
            <div>
              <h1 id="home-headline">Загружаю…</h1>
              <p class="sub" id="home-subline"></p>
              <div id="home-reassure"></div>
              <div class="row actions" id="home-actions"></div>
            </div>
          </div>
          <div id="home-stats"></div>
          <p class="hero-what" id="home-what"></p>
        </section>
        <div class="mt" id="home-flag-card"></div>
        <div class="mt" id="home-space"></div>
        <div class="mt" id="home-safety"></div>
        <div class="mt" id="home-notice"></div>
        <div class="grid-2 mt" id="home-sources"></div>
        <div class="mt" id="home-donate"></div>
        <div class="home-grid mt" id="home-grid">
          <div id="home-feed"></div>
          <div class="stack"><div id="home-where"></div><div id="home-recent"></div></div>
        </div>
        <div id="home-thanks"></div>`;
    },
    // Заход на Главную: флажок «От автора» считает их, чтобы карточка не висела вечно;
    // салют завершённого скачивания при повторном возврате на экран не перезапускается
    show() { App.flag.visit(); burstUntil = 0; },
    update(s) {
      const r = s.rescue || {};
      const offline = App.state.offline;
      const setup = isSetup(r);
      App.html(byId('home-banner'), offline ? '' : App.actionBanner(r.action, s));
      // «Вышла версия X.Y.Z» и кнопка «Обновить программу»: не мешает, пока нужно ваше действие
      App.html(byId('home-update'), offline ? '' : App.updateBlock(s, true));
      const hero = byId('home-hero');
      const festive = !!(App.festive && App.festive.season());
      const canBurst = !offline && r.state === 'done' && !!((r.summary || {}).complete)
        && festive && !(App.festive.calm && App.festive.calm());
      const finKey = r.finished_at || 'done';
      if (canBurst && lastCelebratedAt !== finKey) {
        lastCelebratedAt = finKey;
        burstUntil = Date.now() + 2200;
      }
      const showBurst = canBurst && Date.now() < burstUntil;
      const nextHeroCls = `card hero state-${offline ? 'needs_action' : r.state || 'idle'}${showBurst ? ' festive-burst' : ''}`;
      if (hero.className !== nextHeroCls) hero.className = nextHeroCls;
      App.html(byId('home-pill'), pill(r, offline));
      App.html(byId('home-beat'), heartbeat(r, offline));
      App.html(byId('home-visual'), visual(r, offline));
      App.text(byId('home-headline'), offline ? 'Программа не отвечает' : r.headline || '');
      App.text(byId('home-subline'), offline
        ? 'Похоже, окно программы закрыто. Запустите её снова — всё скачанное сохранено, она продолжит с того же места.'
        : fmt.nb(r.subline));
      App.html(byId('home-reassure'), reassure(r, offline));
      App.html(byId('home-actions'), offline ? '' : heroActions(r, s));
      App.html(byId('home-stats'), stats(r, s, offline));
      App.html(byId('home-what'), setup || offline ? '' : whatLine(s));
      byId('home-what').classList.toggle('hidden', setup || offline);
      App.html(byId('home-space'), offline || setup ? '' : App.spaceBanner(r));
      // Плашка про молчащие серверы уже просит ничего не удалять — второй раз не повторяем
      const showSafety = r.state !== 'idle' && !App.allSaved(r.summary) && !r.notice;
      App.html(byId('home-safety'), showSafety && !offline ? App.safetyNote() : '');
      App.html(byId('home-notice'), offline ? '' : App.noticeBanner(r.notice));
      // Флажок «От автора» (flag.js) — только после удачного скачивания целиком. Пока карточка
      // автора раскрыта (flag.card), вторую просьбу рядом не показываем; в новогодний сезон
      // осенние завершения с закрытой/скрытой карточкой всё равно видят сезонный баннер один раз
      const flag = App.flag.home(s, offline);
      App.html(byId('home-flag'), flag.pennant);
      App.html(byId('home-flag-card'), flag.card);
      const sKey = App.festive && App.festive.seasonKey ? App.festive.seasonKey() : null;
      let moment = null;
      if (!offline && !flag.card) {
        if (!flag.finished) {
          moment = App.donateMoment(r, App.donateSeen.get(), sKey);
        } else if (sKey && !flag.seasonHandled) {
          const seen = App.donateSeen.get();
          moment = App.donateMoment(r, { ...seen, donated: true }, sKey);
        }
      }
      App.html(byId('home-donate'), App.donateCard(moment, s.donation_url, sKey));
      byId('home-donate').classList.toggle('hidden', !moment);
      const src = r.sources || {};
      App.html(byId('home-sources'), setup ? '' : App.sourceBlock('disk', src.disk, r) + App.sourceBlock('unlim', src.unlim, r));
      // Внизу: лента событий слева, «Где мои файлы» и последние файлы справа
      const feed = r.started_at && !setup ? App.feedCard(r) : '';
      App.html(byId('home-feed'), feed);
      byId('home-feed').classList.toggle('hidden', !feed);
      byId('home-grid').classList.toggle('single', !feed);
      byId('home-grid').classList.toggle('hidden', setup);
      App.html(byId('home-where'), setup ? '' : App.whereFiles(s));
      App.html(byId('home-recent'), setup ? '' : App.recentCard(r));
      const quiet = !offline && !setup && r.state !== 'needs_action';
      App.html(byId('home-thanks'), quiet ? App.thanksStrip() : '');
    },
  };
})();
