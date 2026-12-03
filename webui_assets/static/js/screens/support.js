/* Поддержать проект и «Нас поддерживают» — одна страница вместо ссылок на каждом экране.
   Список поддержавших — supporters.json на GitHub (/api/supporters): донаты DonationAlerts
   попадают туда сами. */
(function () {
  'use strict';
  const App = window.App;
  const { esc, fmt, byId } = App;

  const PAGE = 9;
  const SEASON_PAGE = 6;
  let visible = PAGE;
  let seasonVisible = SEASON_PAGE;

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
    const treeEl = byId('support-tree');
    hero.classList.toggle('festive', inSeason);

    if (!inSeason) {
      App.html(byId('support-hero-art'), App.icon('heart'));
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
      }
      return;
    }

    App.html(byId('support-hero-art'), App.icon('gift'));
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
            <div class="season-progress-track"><div class="season-progress-fill" style="width:${pct}%"></div></div>
            <p class="season-progress-sub">${sub}</p>
          </div>`);
        } else {
          const txt = donations > 0
            ? `В этом сезоне поддержали ${fmt.num(people)} ${fmt.plural(people, 'человек', 'человека', 'человек')} и оставили ${fmt.num(wishes)} ${fmt.plural(wishes, 'поздравление', 'поздравления', 'поздравлений')}`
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
      App.html(previewEl, `<div class="season-wish-preview">
        <span class="preview-label">Как будет выглядеть ваше поздравление</span>
        <p>«С наступающим! Спасибо, что спасли семейный архив фото!» — подпишите имя и тёплые слова в сообщении на DonationAlerts.</p>
      </div>`);
      previewEl.classList.remove('hidden');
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

  function paintList() {
    paintHero();
    paintSeasonList();
    paintTop();
    const sp = App.supporters;
    const box = byId('support-list');
    if (!box) return;
    if (!sp) {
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
    const list = sp.supporters || [];
    const people = sp.people || 0;
    App.text(byId('support-count'), people
      ? `Спасибо ${fmt.num(people)} ${fmt.plural(people, 'человеку', 'людям', 'людям')}, которые помогли проекту` : '');
    App.text(byId('support-updated'), sp.updated ? `Последнее обновление списка: ${App.dayAgo(sp.updated)}` : '');
    if (!list.length) {
      App.html(box, `<div class="empty-box"><span class="icon-box">${App.icon('heart')}</span>
        <p>Здесь появятся имена тех, кто поддержал проект</p></div>`);
      return;
    }
    App.html(box, `<ul class="supporters">${list.slice(0, visible).map((x, i) => card(x, i, false)).join('')}</ul>
      ${visible < list.length ? `<div class="more-row"><button type="button" data-action="supporters-more">Показать ещё</button></div>` : ''}`);
  }

  // Другие программы автора и переключатель флажка «От автора» (flag.js). Все программы уже есть —
  // блока нет совсем
  function paintAuthor() {
    const apps = App.flag.apps();
    App.html(byId('support-apps'), apps);
    byId('support-apps').classList.toggle('hidden', !apps);
    App.html(byId('support-flag'), App.flag.note());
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
              <div id="support-season-goal" class="hidden"></div>
              <div class="donate-row">
                <div class="donate-main">
                  <div class="row actions">
                    <a class="btn primary big" id="support-donate" href="https://dalink.to/davronsvv" target="_blank" rel="noopener">${I('heart')}Поддержать на DonationAlerts</a>
                    <a class="btn big" id="support-telegram" href="https://t.me/davronsv" target="_blank" rel="noopener">${I('send')}Канал в Telegram</a>
                    <a class="btn big" href="https://github.com/PXSYS13/yadisk_backup" target="_blank" rel="noopener">${I('code')}Проект на GitHub</a>
                  </div>
                  <p class="tiny">Или наведите камеру телефона на QR-код — откроется та же страница DonationAlerts.</p>
                </div>
                <img class="donate-qr" id="support-qr" src="/static/donate-qr.png" width="132" height="132" alt="QR-код: поддержать проект через DonationAlerts">
              </div>
              <div id="support-wish-preview" class="hidden"></div>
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
          <div class="supporters-head"><div><h2 id="support-title">Нас поддерживают</h2>
            <p id="support-count"></p></div><span class="tiny" id="support-updated"></span></div>
          <div id="support-list"></div>
          <p class="tiny" style="margin-top:24px">Спасибо и участникам сообщества, которые помогли с кодом и идеями.</p>
        </section>`;
    },
    show() {
      visible = PAGE;
      seasonVisible = SEASON_PAGE;
      App.loadSupporters();
      paintAuthor();
      paintList();
    },
    update(s) {
      if (s.donation_url) byId('support-donate').href = s.donation_url;
      if (s.telegram_url) byId('support-telegram').href = s.telegram_url;
      const qr = byId('support-qr');
      if (qr && s.app_version && !qr.dataset.ver) {
        qr.dataset.ver = s.app_version;
        qr.src = `/static/donate-qr.png?v=${encodeURIComponent(s.app_version)}`;
      }
      App.text(byId('footer-text'), `Бэкап Яндекс.Диска ${s.app_version || ''}`);
      paintAuthor();
      paintList();
    },
  };

  App.action('season-more', () => {
    seasonVisible += SEASON_PAGE;
    paintList();
  });
  App.action('supporters-more', () => {
    visible += PAGE;
    paintList();
  });
  App.action('supporters-retry', () => {
    App.supportersError = null;
    paintList();
    App.loadSupporters();
  });
})();
