/* Поддержать проект и «Нас поддерживают» — одна страница вместо ссылок на каждом экране.
   Список поддержавших — supporters.json на GitHub (/api/supporters): донаты DonationAlerts
   попадают туда сами. */
(function () {
  'use strict';
  const App = window.App;
  const { esc, fmt, byId } = App;
  const safeHref = (url, fb = '#') => (App.safeHref ? App.safeHref(url, fb) : (url || fb));

  const PAGE = 9;
  const SEASON_PAGE = 6;
  const WISH_PRESETS = [
    [300, '300 ₽ · Кружка какао'],
    [500, '500 ₽ · В топ помощников'],
    [1000, '1 000 ₽ · Игрушка на ёлке'],
    [2500, '2 500 ₽ · Меценат архива'],
  ];
  const WISH_DEFAULT_MSG = 'С наступающим! Спасибо, что спасли семейный архив фото!';
  let visible = PAGE;
  let seasonVisible = SEASON_PAGE;
  let lastSupportersRef;
  let lastHeroSig = '';
  let lastListSig = '';
  let lastAuthorSig = '';
  let wishPreviewBuilt = false;
  let wishDraft = { name: '', message: '', amount: 500 };
  let listFilter = 'all';
  let searchQuery = '';
  let isRefreshing = false;

  const DEFAULT_HERO = {
    title: 'Поддержать проект',
    sub: 'Программа бесплатная и открытая. Её делают в свободное время, чтобы люди не потеряли свои фото и файлы. ' +
      'Если она помогла — можно поддержать автора или просто рассказать о ней знакомым.',
    note: 'Имя и сообщение из доната появятся ниже, в «Нас поддерживают». ' +
      'Не хотите, чтобы имя было видно, — подпишитесь «Аноним».',
  };

  function festiveHeroSub(sp) {
    const d = new Date();
    const year = (sp && sp.season && sp.season.year)
      ? sp.season.year + 1
      : (d.getMonth() === 0 ? d.getFullYear() : d.getFullYear() + 1);
    return 'Программа бесплатная и открытая. Её делают в свободное время, чтобы люди не потеряли свои фото и файлы. ' +
      `Поддержите проект к Новому году — это помогает развивать его в ${year} году.`;
  }

  const FESTIVE_HERO = {
    title: 'Новогодний сбор на развитие проекта',
    note: 'Уже поддерживали раньше? Все донаты под одним именем складываются в «Больше всех помогли», ' +
      'а ваше пожелание из формы попадёт на доску новогодних поздравлений ниже.',
  };

  const isInSeason = (sp) => !!((App.festive && App.festive.season && App.festive.season()) || (sp && sp.season));

  function isSeasonItem(x) {
    if (!x || !x.date || !App.festive || !App.festive.isSeasonDate) return false;
    if (App.festive.season && App.festive.season()) return App.festive.isSeasonDate(x.date);
    const st = App.supporters && App.supporters.season;
    if (st && st.year) return App.festive.isSeasonDate(x.date, new Date(st.year, 11, 1));
    return false;
  }

  const seasonBadge = () => `<span class="season-badge" title="Поддержал(а) к Новому году">${App.icon('tree')}НГ</span>`;

  function card(x, i, forceSeasonal = false) {
    const seasonal = forceSeasonal || isSeasonItem(x);
    return `<li class="supporter${seasonal ? ' seasonal' : ''}"><div class="supporter-top">${App.avatar(x.name, i)}
        <div class="grow"><div class="supporter-name" title="${esc(x.name)}"><span class="supporter-name-text">${esc(x.name)}</span>${seasonal ? seasonBadge() : ''}</div>
          <div class="supporter-when">${esc(App.dayAgo(x.date))}</div></div>
        ${x.amount != null ? `<div class="supporter-sum">${esc(App.money(x.amount, x.currency))}</div>` : ''}</div>
      ${x.message ? `<blockquote>«${esc(x.message)}»</blockquote>` : ''}</li>`;
  }

  // «Больше всех помогли»: все донаты человека вместе, суммы в своих валютах
  function topCard(x, i, seasonNames) {
    const sums = (x.sums || []).map((s) => esc(App.money(s.amount, s.currency))).join(' + ');
    const when = x.donations > 1
      ? `${fmt.num(x.donations)} ${fmt.plural(x.donations, 'донат', 'доната', 'донатов')}, первый — ${esc(App.dayAgo(x.since))}`
      : esc(App.dayAgo(x.since));
    const hasSeason = !!(seasonNames && x.name && seasonNames.has(x.name.toLowerCase()));
    return `<li class="top-supporter"><span class="top-rank r${i + 1}">${i ? i + 1 : App.icon('award')}</span>
      ${App.avatar(x.name, i)}<div class="grow"><div class="supporter-name" title="${esc(x.name)}"><span class="supporter-name-text">${esc(x.name)}</span>${hasSeason ? seasonBadge() : ''}</div>
        <div class="supporter-when">${when}</div></div><div class="supporter-sum">${sums}</div></li>`;
  }

  function paintHero() {
    const hero = byId('support-hero');
    if (!hero) return;
    const sp = App.supporters;
    const inSeason = isInSeason(sp);
    const goalEl = byId('support-season-goal');
    const previewEl = byId('support-wish-preview');
    const gameCtaEl = byId('support-game-cta');
    const treeEl = byId('support-tree');
    hero.classList.toggle('festive', inSeason);

    if (!inSeason) {
      App.html(byId('support-hero-art'), App.icon('heart'));
      const donateBtn = byId('support-donate');
      if (donateBtn) App.html(donateBtn, `${App.icon('heart')}Поддержать на DonationAlerts`);
      App.text(byId('support-hero-title'), DEFAULT_HERO.title);
      App.text(byId('support-hero-sub'), DEFAULT_HERO.sub);
      App.text(byId('support-hero-note'), DEFAULT_HERO.note);
      if (treeEl) { treeEl.classList.add('hidden'); App.html(treeEl, ''); }
      if (goalEl) {
        goalEl.classList.add('hidden');
        App.html(goalEl, '');
      }
      if (previewEl) {
        previewEl.classList.add('hidden');
        App.html(previewEl, '');
        wishPreviewBuilt = false;
      }
      if (gameCtaEl) {
        gameCtaEl.classList.add('hidden');
        App.html(gameCtaEl, '');
      }
      return;
    }

    const star = App.festive && App.festive.art && App.festive.art.miniTreeSvg
      ? App.festive.art.miniTreeSvg()
      : App.icon('gift');
    App.html(byId('support-hero-art'), star);
    const donateBtn = byId('support-donate');
    if (donateBtn) App.html(donateBtn, `${App.icon('gift')}Поддержать к Новому году`);
    App.text(byId('support-hero-title'), FESTIVE_HERO.title);
    App.text(byId('support-hero-sub'), festiveHeroSub(sp));
    App.text(byId('support-hero-note'), FESTIVE_HERO.note);
    if (treeEl) {
      if (App.festive && App.festive.art) {
        const list = (sp && sp.supporters) || [];
        const sItems = list.filter(isSeasonItem);
        const ordered = [...sItems.filter((x) => x.message), ...sItems.filter((x) => !x.message)];
        App.html(treeEl, App.festive.art.communityTreeHtml(ordered, (sp && sp.season && sp.season.donations) || ordered.length));
        treeEl.classList.remove('hidden');
      } else {
        treeEl.classList.add('hidden');
        App.html(treeEl, '');
      }
    }

    if (goalEl) {
      if (sp && sp.season) {
        const st = sp.season;
        const rub = Number(st.rub) || 0;
        const goalRub = Number(st.goal_rub) || 0;
        const donations = Number(st.donations) || 0;
        const people = Number(st.people) || 0;
        const wishes = Number(st.wishes) || 0;
        if (goalRub > 0) {
          const pct = Math.max(0, Math.min(100, Math.round((rub / goalRub) * 100) || 0));
          const sub = donations > 0
            ? `Уже ${fmt.num(people)} ${fmt.plural(people, 'человек', 'человека', 'человек')} и ${fmt.num(wishes)} ${fmt.plural(wishes, 'поздравление', 'поздравления', 'поздравлений')} в этом сезоне`
            : 'Станьте первым, кто откроет новогодний сбор и доску поздравлений!';
          App.html(goalEl, `<div class="season-progress">
            <div class="season-progress-head"><span>Новогодняя цель</span><span><b>${esc(App.money(rub, 'RUB'))}</b> из ${esc(App.money(goalRub, 'RUB'))} (${pct}%)</span></div>
            <div class="season-progress-track" role="progressbar" aria-label="Новогодняя цель" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}" aria-valuetext="${esc(App.money(rub, 'RUB'))} из ${esc(App.money(goalRub, 'RUB'))} (${pct}%)"><div class="season-progress-fill" style="width:${pct}%"></div></div>
            <p class="season-progress-sub">${sub}</p>
          </div>`);
        } else {
          const verbDid = fmt.plural(people, 'поддержал', 'поддержали', 'поддержали');
          const verbLeft = fmt.plural(people, 'оставил', 'оставили', 'оставили');
          const txt = donations > 0
            ? `В этом сезоне ${verbDid} ${fmt.num(people)} ${fmt.plural(people, 'человек', 'человека', 'человек')} и ${verbLeft} ${fmt.num(wishes)} ${fmt.plural(wishes, 'поздравление', 'поздравления', 'поздравлений')}`
            : 'Новогодняя доска поздравлений открыта — оставьте пожелание в сообщении к донату';
          App.html(goalEl, `<div class="season-counter">${App.icon('tree')}<span>${txt}</span></div>`);
        }
        goalEl.classList.remove('hidden');
      } else {
        goalEl.classList.add('hidden');
        App.html(goalEl, '');
      }
    }

    if (previewEl) {
      if (!wishPreviewBuilt) {
        const chips = WISH_PRESETS.map(([amt, label]) =>
          `<button type="button" class="wish-chip" data-action="support-wish-preset" data-amount="${amt}" aria-pressed="${wishDraft.amount === amt ? 'true' : 'false'}">${esc(label)}</button>`
        ).join('');
        App.html(previewEl, `<div class="season-wish-preview">
          <span class="preview-label">Примерить поздравление — как оно будет выглядеть на доске</span>
          <p>«${esc(WISH_DEFAULT_MSG)}» — подпишите имя и тёплые слова в сообщении на DonationAlerts.</p>
          <div class="wish-builder">
            <div class="wish-chips" id="support-wish-presets" role="group" aria-label="Примеры суммы">${chips}</div>
            <div class="wish-builder-fields">
              <input type="text" id="support-wish-name" maxlength="40" placeholder="Имя (можно без)" aria-label="Имя для подписи" value="${esc(wishDraft.name)}">
              <input type="text" id="support-wish-msg" maxlength="140" placeholder="Тёплые слова или пожелание..." aria-label="Текст поздравления" value="${esc(wishDraft.message)}">
            </div>
            <div class="wish-preview-card" id="support-wish-card"></div>
            <div class="wish-preview-actions">
              <button type="button" class="small" data-action="support-wish-copy">${App.icon('copy')}Скопировать подпись</button>
              <span class="tiny">Потом нажмите «Поддержать к Новому году» или наведите телефон на QR-код</span>
            </div>
          </div>
        </div>`);
        const nameInp = byId('support-wish-name');
        const msgInp = byId('support-wish-msg');
        if (nameInp && typeof nameInp.addEventListener === 'function') {
          nameInp.addEventListener('input', () => { wishDraft.name = nameInp.value; paintWishBuilderState(); });
        }
        if (msgInp && typeof msgInp.addEventListener === 'function') {
          msgInp.addEventListener('input', () => { wishDraft.message = msgInp.value; paintWishBuilderState(); });
        }
        wishPreviewBuilt = true;
      }
      previewEl.classList.remove('hidden');
      paintWishBuilderState();
    }

    if (gameCtaEl) {
      const best = App.nyGame && typeof App.nyGame.bestScore === 'function' ? App.nyGame.bestScore() : 0;
      const meta = best > 0
        ? `Ваш рекорд: ${fmt.num(best)} очков — можно вписать в поздравление`
        : '25 секунд аркады: ловите файлы, уклоняйтесь от 503 и впишите счёт в донат';
      App.html(gameCtaEl, `<div class="support-game-info">${App.icon('gamepad')}<div><b>Новогодняя мини-игра «Спаси архив в метель»</b><span class="tiny">${esc(meta)}</span></div></div>
        <button type="button" class="small" data-action="ny-game-open">${App.icon('play')}${best > 0 ? 'Побить рекорд' : 'Играть'}</button>`);
      gameCtaEl.classList.remove('hidden');
    }
  }

  function paintWishBuilderState() {
    const presetsEl = byId('support-wish-presets');
    if (presetsEl && typeof presetsEl.querySelectorAll === 'function') {
      for (const btn of presetsEl.querySelectorAll('[data-action="support-wish-preset"]')) {
        btn.setAttribute('aria-pressed', Number(btn.dataset.amount) === wishDraft.amount ? 'true' : 'false');
      }
    }
    const cardEl = byId('support-wish-card');
    if (cardEl) {
      const displayName = wishDraft.name.trim() || 'Ваше имя';
      const displayMsg = wishDraft.message.trim() || WISH_DEFAULT_MSG;
      App.html(cardEl, `<div class="supporter-top">${App.avatar(displayName, 0)}
          <div class="grow"><div class="supporter-name"><span class="supporter-name-text">${esc(displayName)}</span>${seasonBadge()}</div>
            <div class="supporter-when">сегодня</div></div>
          <div class="supporter-sum">${esc(App.money(wishDraft.amount, 'RUB'))}</div></div>
        <blockquote>«${esc(displayMsg)}»</blockquote>`);
    }
    const treeEl = byId('support-tree');
    if (treeEl && typeof treeEl.querySelector === 'function') {
      const slot = treeEl.querySelector('.tree-ornament[data-idx="-1"]');
      if (slot) {
        const cleanName = wishDraft.name.trim();
        if (cleanName) {
          slot.textContent = App.initials(cleanName);
          if (slot.classList) slot.classList.add('previewing');
          slot.title = `Ваше место на ёлке: ${cleanName}`;
        } else {
          slot.textContent = '+';
          if (slot.classList) slot.classList.remove('previewing');
          slot.title = 'Ваше место на ёлке';
        }
      }
    }
  }

  function paintValueAnchor(s) {
    const anchor = byId('support-value-anchor');
    if (!anchor) return;
    const srcStatus = s || App.state.status || {};
    const sm = (srcStatus.rescue || {}).summary || {};
    const files = Number(sm.downloaded_files) || 0;
    const bytes = Number(sm.downloaded_bytes) || 0;
    if (files > 0) {
      App.html(anchor, `${App.icon('shield-check')}<span>Уже сохранено локально: <b>${fmt.files(files)}</b>${bytes > 0 ? ` (${esc(fmt.bytes(bytes))})` : ''} — бесплатно и без подписок</span>`);
      anchor.classList.remove('hidden');
    } else {
      App.html(anchor, '');
      anchor.classList.add('hidden');
    }
  }

  function paintSeasonList() {
    const wrap = byId('support-season-wrap');
    if (!wrap) return;
    const sp = App.supporters;
    if (!isInSeason(sp) || !sp) {
      wrap.classList.add('hidden');
      App.html(byId('support-season-list'), '');
      return;
    }
    const seasonItems = (sp.supporters || []).filter(isSeasonItem);
    seasonItems.sort((a, b) => (b.message ? 1 : 0) - (a.message ? 1 : 0));
    wrap.classList.toggle('hidden', !seasonItems.length);
    if (!seasonItems.length) {
      App.html(byId('support-season-list'), '');
      return;
    }
    App.text(byId('support-season-note'), 'Поздравления и поддержка с 1 декабря по 14 января');
    App.html(byId('support-season-list'), `<ul class="supporters">${seasonItems.slice(0, seasonVisible).map((x, i) => card(x, i, true)).join('')}</ul>
      ${seasonVisible < seasonItems.length ? '<div class="more-row"><button type="button" data-action="season-more">Показать ещё</button></div>' : ''}`);
  }

  function paintTop() {
    const wrap = byId('support-top-wrap');
    if (!wrap) return;
    const sp = App.supporters;
    const top = (sp && sp.top) || [];
    wrap.classList.toggle('hidden', !top.length);
    if (!top.length) return;
    const seasonNames = new Set((sp.supporters || [])
      .filter((x) => x && x.name && x.name !== 'Аноним' && isSeasonItem(x))
      .map((x) => x.name.toLowerCase()));
    App.text(byId('support-top-note'),
      `Все донаты одного человека складываются. Здесь те, кто поддержал проект на ${App.money(sp.top_min_rub || 500, 'RUB')} и больше`);
    App.html(byId('support-top'), top.map((x, i) => topCard(x, i, seasonNames)).join(''));
  }

  function paintSupportersList(force = false) {
    const sp = App.supporters;
    const inSeason = isInSeason(sp);
    const list = (sp && sp.supporters) || [];
    const hasSeasonItems = inSeason && list.some(isSeasonItem);
    if (!hasSeasonItems && listFilter === 'season') listFilter = 'all';
    const listSig = `${inSeason}|${hasSeasonItems}|${visible}|${listFilter}|${searchQuery}|${isRefreshing}|${App.supportersError || ''}`;
    if (!force && sp === lastSupportersRef && listSig === lastListSig) return;
    lastListSig = listSig;

    const toolbar = byId('support-toolbar');
    const seasonFilterBtn = byId('support-filter-season');
    const refreshBtn = byId('support-refresh');
    if (seasonFilterBtn && seasonFilterBtn.classList) {
      seasonFilterBtn.classList.toggle('hidden', !hasSeasonItems);
    }
    if (toolbar && typeof toolbar.querySelectorAll === 'function') {
      for (const b of toolbar.querySelectorAll('[data-action="supporters-filter"]')) {
        const on = b.dataset && b.dataset.filter === listFilter;
        b.classList.toggle('active', on);
        b.setAttribute('aria-pressed', on ? 'true' : 'false');
      }
    }
    if (refreshBtn) refreshBtn.disabled = isRefreshing;

    const box = byId('support-list');
    if (!box) return;
    if (!sp) {
      if (toolbar && toolbar.classList) toolbar.classList.add('hidden');
      if (App.supportersError) {
        App.html(box, `<div class="empty-box"><span class="icon-box">${App.icon('alert')}</span>
          <p>Не получилось загрузить список: ${esc(App.supportersError)}</p>
          <button type="button" class="small" data-action="supporters-retry">${App.icon('refresh')}Повторить</button></div>`);
      } else {
        App.html(box, `<div class="empty">${App.icon('hourglass')}Загружаю список…</div>`);
      }
      App.text(byId('support-count'), '');
      App.text(byId('support-updated'), '');
      return;
    }
    const people = sp.people || 0;
    const whoHelped = fmt.plural(people, 'который помог', 'которые помогли', 'которые помогли');
    App.text(byId('support-count'), people
      ? `Спасибо ${fmt.num(people)} ${fmt.plural(people, 'человеку', 'людям', 'людям')}, ${whoHelped} проекту` : '');
    App.text(byId('support-updated'), sp.updated ? `Обновлено: ${App.dayAgo(sp.updated)}` : '');
    if (toolbar && toolbar.classList) toolbar.classList.toggle('hidden', !list.length);
    if (!list.length) {
      App.html(box, `<div class="empty-box"><span class="icon-box">${App.icon('heart')}</span>
        <p>Здесь появятся имена тех, кто поддержал проект</p></div>`);
      return;
    }
    const q = searchQuery.trim().toLowerCase();
    const filtered = list.filter((x) => {
      if (listFilter === 'wishes' && !x.message) return false;
      if (listFilter === 'season' && !isSeasonItem(x)) return false;
      if (q) {
        const nm = (x.name || '').toLowerCase();
        const ms = (x.message || '').toLowerCase();
        if (!nm.includes(q) && !ms.includes(q)) return false;
      }
      return true;
    });
    if (!filtered.length) {
      App.html(box, `<div class="empty-box"><span class="icon-box">${App.icon('search')}</span>
        <p>Никого не нашлось по этому фильтру</p>
        <button type="button" class="small" data-action="supporters-reset-filter">${App.icon('refresh')}Сбросить фильтр</button></div>`);
      return;
    }
    App.html(box, `<ul class="supporters">${filtered.slice(0, visible).map((x, i) => card(x, i, false)).join('')}</ul>
      ${visible < filtered.length ? `<div class="more-row"><button type="button" data-action="supporters-more">Показать ещё</button></div>` : ''}`);
  }

  function paintList(force = false) {
    const sp = App.supporters;
    const inSeason = isInSeason(sp);
    const seasonKey = (App.festive && App.festive.seasonKey && App.festive.seasonKey()) || '';
    const hasArt = !!(App.festive && App.festive.art);
    const gameBest = (App.nyGame && typeof App.nyGame.bestScore === 'function') ? App.nyGame.bestScore() : 0;
    const today = new Date();
    const dayKey = `${today.getFullYear()}-${today.getMonth()}-${today.getDate()}`;
    const heroSig = `${inSeason}|${seasonKey}|${hasArt}|${gameBest}|${seasonVisible}|${dayKey}`;
    if (force || sp !== lastSupportersRef || heroSig !== lastHeroSig) {
      lastHeroSig = heroSig;
      paintHero();
      paintSeasonList();
      paintTop();
    }
    paintSupportersList(force);
    lastSupportersRef = sp;
  }

  // Другие программы автора и переключатель флажка «От автора» (flag.js). Все программы уже есть —
  // блока нет совсем
  function paintAuthor(force = false) {
    const apps = App.flag.apps();
    const note = App.flag.note();
    const sig = `${apps}\0${note}`;
    if (!force && sig === lastAuthorSig) return;
    lastAuthorSig = sig;
    App.html(byId('support-apps'), apps);
    byId('support-apps').classList.toggle('hidden', !apps);
    App.html(byId('support-flag'), note);
  }

  App.screens.support = {
    mount(el) {
      const I = App.icon;
      el.innerHTML = `<section class="card support-hero" id="support-hero">
          <div class="support-hero-grid">
            <div class="support-hero-main">
              <span class="badge-art" id="support-hero-art">${I('heart')}</span>
              <h1 id="support-hero-title">${esc(DEFAULT_HERO.title)}</h1>
              <p class="sub" id="support-hero-sub">${esc(DEFAULT_HERO.sub)}</p>
              <p class="support-note" id="support-hero-note">${esc(DEFAULT_HERO.note)}</p>
              <p class="support-value-anchor hidden" id="support-value-anchor"></p>
              <div id="support-season-goal" class="hidden"></div>
              <div class="donate-row">
                <div class="donate-main">
                  <div class="row actions">
                    <a class="btn primary big" id="support-donate" href="https://dalink.to/davronsvv" target="_blank" rel="noopener">${I('heart')}Поддержать на DonationAlerts</a>
                    <a class="btn small" id="support-telegram" href="https://t.me/davronsv" target="_blank" rel="noopener">${I('send')}Канал в Telegram</a>
                    <a class="btn small" href="https://github.com/PXSYS13/yadisk_backup" target="_blank" rel="noopener">${I('code')}Проект на GitHub</a>
                  </div>
                  <p class="tiny">Или наведите камеру телефона на QR-код — откроется та же страница DonationAlerts.</p>
                </div>
                <div class="support-qr-card">
                  <img class="donate-qr" id="support-qr" src="/static/donate-qr.png" width="132" height="132" alt="QR-код: поддержать проект через DonationAlerts">
                  <span class="support-qr-cap">Наведите камеру телефона</span>
                </div>
              </div>
              <div id="support-wish-preview" class="hidden"></div>
              <div id="support-game-cta" class="support-game-cta hidden"></div>
            </div>
            <div class="support-tree-col hidden" id="support-tree"></div>
          </div>
          <div class="support-flag" id="support-flag"></div>
        </section>
        <section class="support-apps hidden" id="support-apps" aria-labelledby="support-apps-title"></section>
        <section class="hidden" id="support-season-wrap" aria-labelledby="support-season-title">
          <div class="supporters-head"><div><h2 id="support-season-title">Новогодние поздравления</h2>
            <p id="support-season-note"></p></div></div>
          <div id="support-season-list"></div>
        </section>
        <section class="hidden" id="support-top-wrap" aria-labelledby="support-top-title">
          <div class="supporters-head"><div><h2 id="support-top-title">Больше всех помогли</h2>
            <p id="support-top-note"></p></div></div>
          <ol class="top-supporters" id="support-top"></ol>
        </section>
        <section aria-labelledby="support-title">
          <div class="supporters-head">
            <div><h2 id="support-title">Нас поддерживают</h2><p id="support-count"></p></div>
            <div class="support-head-end">
              <span class="tiny" id="support-updated"></span>
              <button type="button" class="small" id="support-refresh" data-action="supporters-refresh">${I('refresh')}Обновить</button>
            </div>
          </div>
          <div class="support-toolbar hidden" id="support-toolbar">
            <div class="seg-tabs support-filters" role="group" aria-label="Фильтр списка">
              <button type="button" class="seg-tab active" data-action="supporters-filter" data-filter="all" aria-pressed="true">Все</button>
              <button type="button" class="seg-tab" data-action="supporters-filter" data-filter="wishes" aria-pressed="false">С комментариями</button>
              <button type="button" class="seg-tab hidden" id="support-filter-season" data-action="supporters-filter" data-filter="season" aria-pressed="false">К Новому году</button>
            </div>
            <div class="search-wrap">
              ${I('search')}
              <input type="search" id="support-search" maxlength="60" placeholder="Найти имя или комментарий…" aria-label="Поиск в списке поддерживающих">
            </div>
          </div>
          <div id="support-list"></div>
          <p class="tiny" style="margin-top:24px">Спасибо и участникам сообщества, которые помогли с кодом и идеями.</p>
        </section>`;
      lastSupportersRef = undefined;
      lastHeroSig = '';
      lastListSig = '';
      lastAuthorSig = '';
      wishPreviewBuilt = false;
      listFilter = 'all';
      searchQuery = '';
      const searchEl = byId('support-search');
      if (searchEl && typeof searchEl.addEventListener === 'function') {
        searchEl.addEventListener('input', () => {
          searchQuery = searchEl.value || '';
          visible = PAGE;
          paintSupportersList(true);
        });
      }
    },
    show() {
      visible = PAGE;
      seasonVisible = SEASON_PAGE;
      App.loadSupporters();
      paintValueAnchor(App.state.status);
      paintAuthor(true);
      paintList(true);
      if (App.pendingWishScroll) {
        App.pendingWishScroll = false;
        const preview = byId('support-wish-preview');
        if (preview && typeof preview.scrollIntoView === 'function') {
          try { preview.scrollIntoView({ behavior: 'smooth', block: 'center' }); } catch (e) { /* игнор */ }
        }
      }
    },
    update(s) {
      if (s.donation_url) {
        const el = byId('support-donate');
        const nextHref = safeHref(s.donation_url, 'https://dalink.to/davronsvv');
        if (el && el.href !== nextHref) el.href = nextHref;
      }
      if (s.telegram_url) {
        const el = byId('support-telegram');
        const nextHref = safeHref(s.telegram_url, 'https://t.me/davronsv');
        if (el && el.href !== nextHref) el.href = nextHref;
      }
      const qr = byId('support-qr');
      if (qr && s.app_version && !qr.dataset.ver) {
        qr.dataset.ver = s.app_version;
        qr.src = `/static/donate-qr.png?v=${encodeURIComponent(s.app_version)}`;
      }
      paintValueAnchor(s);
      paintAuthor();
      paintList();
    },
  };

  App.action('support-wish-preset', (btn) => {
    const amt = Number(btn && btn.dataset && btn.dataset.amount);
    if (!amt) return;
    wishDraft.amount = amt;
    paintWishBuilderState();
  });
  App.action('support-wish-copy', async () => {
    const name = wishDraft.name.trim();
    const rawMsg = wishDraft.message.trim();
    const msg = rawMsg || WISH_DEFAULT_MSG;
    const text = name ? `${name}: ${msg}` : msg;
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        App.toast('Подпись скопирована — вставьте её в форму на DonationAlerts', 'ok');
        return;
      }
    } catch (e) { /* запасной путь */ }
    try {
      if (typeof document.createElement === 'function' && document.body && typeof document.body.appendChild === 'function') {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
        App.toast('Подпись скопирована — вставьте её в форму на DonationAlerts', 'ok');
        return;
      }
    } catch (e) { /* игнор */ }
    App.toast(text, 'info', 8000);
  });

  App.supportDraftWish = (message) => {
    wishDraft.message = String(message || '').slice(0, 140);
    const msgInp = byId('support-wish-msg');
    if (msgInp) msgInp.value = wishDraft.message;
    paintWishBuilderState();
    const preview = byId('support-wish-preview');
    if (preview && typeof preview.scrollIntoView === 'function') {
      try { preview.scrollIntoView({ behavior: 'smooth', block: 'center' }); } catch (e) { /* игнор */ }
    }
  };

  App.action('supporters-filter', (btn) => {
    const f = btn && btn.dataset && btn.dataset.filter;
    if (f !== 'all' && f !== 'wishes' && f !== 'season') return;
    listFilter = f;
    visible = PAGE;
    paintSupportersList(true);
  });
  App.action('supporters-reset-filter', () => {
    listFilter = 'all';
    searchQuery = '';
    const searchEl = byId('support-search');
    if (searchEl) searchEl.value = '';
    visible = PAGE;
    paintSupportersList(true);
  });
  // GitHub не ответил — честно говорим, какой список на экране и насколько он старый
  function listOrigin(sp) {
    if (sp.source === 'local') {
      return `показан список из программы${sp.updated ? `, обновлён ${App.dayAgo(sp.updated)}` : ''}`;
    }
    const age = sp.received_at ? fmt.duration(Date.now() / 1000 - sp.received_at) : '';
    return `показан прежний список${age ? `, получен ${age} назад` : ''}`;
  }

  App.action('supporters-refresh', async () => {
    if (isRefreshing) return;
    isRefreshing = true;
    paintSupportersList(true);
    try {
      const ok = await App.loadSupporters(true);
      const sp = App.supporters || {};
      if (!ok) App.toast('Не удалось обновить список', 'err');
      else if (sp.stale) App.toast(`GitHub не ответил — ${listOrigin(sp)}`, 'warn', 7000);
      else App.toast('Список поддержавших обновлён', 'ok');
    } finally {
      isRefreshing = false;
      paintSupportersList(true);
    }
  });
  App.action('season-more', () => {
    seasonVisible += SEASON_PAGE;
    paintSeasonList();
  });
  App.action('supporters-more', () => {
    visible += PAGE;
    paintSupportersList();
  });
  App.action('supporters-retry', () => {
    App.supportersError = null;
    paintSupportersList(true);
    App.loadSupporters();
  });
})();
