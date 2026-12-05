/* Помощь: что происходит с Яндексом, частые вопросы, инструкция, отчёт для поддержки, журналы. */
(function () {
  'use strict';
  const App = window.App;
  const { esc, fmt, byId } = App;
  const safeHref = (url, fb = '#') => (App.safeHref ? App.safeHref(url, fb) : (url || fb));

  const STATE = { ok: ['ok', 'работает'], degraded: ['wait', 'с перебоями'], down: ['err', 'не отвечает'], unknown: ['', 'ещё не проверяли'] };

  // Подписи проверок без жаргона
  const PROBE_LABEL = { rest_api: 'Официальный доступ к Диску (обычные файлы)', web: 'Веб-версия Диска (Безлимит)' };

  let logsLoaded = false;

  function healthHtml(h, s) {
    if (!h) return '<p class="muted">Монитор запускается вместе с программой — данные появятся через минуту.</p>';
    const [cls, label] = STATE[h.overall] || STATE.unknown;
    const probes = (h.probes || []).map((p) => {
      const [pc, pl] = STATE[p.state] || STATE.unknown;
      const tl = (p.timeline || []).slice(-96).map((b) =>
        `<span class="${b.ok_ratio == null ? '' : b.ok_ratio >= 0.99 ? 'ok' : b.ok_ratio > 0.5 ? 'slow' : 'fail'}"></span>`).join('');
      const latency = p.latency_ms_p50 ? `ответ ≈ ${esc(p.latency_ms_p50)} мс` : '';
      const avail = p.availability && p.availability['1h'] != null
        ? ` · за час ${esc(String(p.availability['1h']).replace('.', ','))}%` : '';
      return `<div class="probe"><div style="flex:1"><b>${esc(PROBE_LABEL[p.key] || p.label)}</b>
          <div class="tiny">${latency}${avail}</div>
          <div class="timeline" title="последние сутки">${tl}</div></div>
        <span class="badge ${pc}">${pl}</span></div>`;
    }).join('');
    const src = (s.rescue || {}).sources || {};
    const silent = ((src.disk || {}).storage_hosts_down || 0) + ((src.unlim || {}).storage_hosts_down || 0);
    return `<div class="row" style="margin-bottom:8px"><span class="badge ${cls}">${label}</span><span class="muted">${esc(h.summary || '')}</span></div>
      ${probes}
      ${silent ? `<p class="small" style="margin-top:12px">Серверов хранения, которые сейчас не отвечают на ваши файлы: <b>${fmt.num(silent)}</b>.</p>` : ''}`;
  }

  App.screens.help = {
    mount(el) {
      const I = App.icon;
      const faqItems = Array.isArray(App.FAQ_ITEMS) ? App.FAQ_ITEMS : [];
      const head = (ic, cls, title, sub) => `<div class="card-head"><span class="icon-box ${cls}">${I(ic)}</span>
        <div class="grow"><h2>${title}</h2>${sub ? `<span class="tiny">${sub}</span>` : ''}</div></div>`;
      el.innerHTML = `<div class="page-head"><h1>Помощь</h1>
          <p>Что сейчас с Яндексом, ответы на частые вопросы и как получить помощь.</p></div>
        <div id="help-update"></div>
        <div class="stack">
        <div class="card">${head('server', 'info', 'Что происходит с Яндексом', 'Программа сама проверяет серверы Яндекса каждые несколько минут')}
          <div id="help-health"></div>
          <div class="section-title" style="margin-top:18px">Новости</div><ul class="news small" id="help-news"></ul></div>
        <div class="card faq">${head('help', '', 'Частые вопросы', '')}
          ${faqItems.map(([q, a]) => `<details><summary>${esc(q)}</summary><div class="body">${
            a.split('\n\n').map((p) => `<p>${esc(p)}</p>`).join('')}</div></details>`).join('')}</div>
        <div class="card">${head('lifebuoy', 'ok', 'Нужна помощь', '')}
          <p class="lead">Подробная инструкция для новичков — по шагам, с картинками. Если что-то не работает — скачайте отчёт
          и пришлите его в Telegram: в нём нет ключа и паролей.</p>
          <div class="row">
            <a class="btn" href="/guide" target="_blank" rel="noopener">${I('book')}Открыть инструкцию</a>
            <a class="btn primary" href="/api/logs/bundle">${I('download')}Скачать отчёт для поддержки</a>
            <a class="btn" id="help-telegram" href="https://t.me/davronsv" target="_blank" rel="noopener">${I('send')}Написать в Telegram</a>
            <button type="button" data-action="update-check" id="help-update-check-btn">${I('refresh')}Проверить обновления</button>
          </div></div>
        <div class="card"><details id="help-logs-box"><summary>Журналы программы — для поддержки</summary><div class="body">
          <div class="row" style="margin-bottom:10px"><select id="help-log-select" aria-label="Выбор журнала" style="max-width:360px"></select>
            <button type="button" data-action="help-log-show">Показать</button></div>
          <div class="console" id="help-log"></div></div></details></div>
      </div>`;
      byId('help-logs-box').addEventListener('toggle', (e) => { if (e.target.open && !logsLoaded) loadLogs(); });
    },
    update(s) {
      // Новая версия может уже исправлять то, с чем пришли в «Помощь», — поэтому первой строкой
      App.html(byId('help-update'), App.updateBlock(s));
      App.html(byId('help-health'), healthHtml(s.yandex_health, s));
      App.html(byId('help-news'), (s.news || []).map((n) =>
        `<li><a href="${esc(safeHref(n.url, '#'))}" target="_blank" rel="noopener">${App.icon('external')}${esc(n.title)}</a></li>`).join(''));
      const updBtn = byId('help-update-check-btn');
      if (updBtn) updBtn.disabled = !!App.state.offline || !!(s.update_meta && s.update_meta.busy);
      if (s.telegram_url) {
        const tg = byId('help-telegram');
        const nextHref = safeHref(s.telegram_url, 'https://t.me/davronsv');
        if (tg && tg.href !== nextHref) tg.href = nextHref;
      }
    },
  };

  async function loadLogs() {
    const res = await App.api.get('/api/logs');
    if (!res.ok) {
      App.text(byId('help-log'), `Не получилось загрузить список журналов: ${res.error || 'ошибка'}`);
      return;
    }
    logsLoaded = true;
    const logs = res.data.logs || [];
    App.html(byId('help-log-select'), logs.length
      ? logs.map((l) => `<option value="${esc(l.name)}">${esc(l.name)} · ${fmt.bytes(l.size)}</option>`).join('')
      : '<option value="">Журналов пока нет</option>');
  }

  App.action('help-log-show', async (btn) => {
    const name = byId('help-log-select').value;
    if (!name) return;
    btn.disabled = true;
    try {
      const res = await App.api.get(`/api/logs/tail?name=${encodeURIComponent(name)}&lines=300`);
      App.text(byId('help-log'), res.ok ? (res.data.lines || []).join('\n') : res.error);
    } finally {
      btn.disabled = false;
    }
  });
})();
