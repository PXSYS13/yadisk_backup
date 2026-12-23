/* Сортировка по людям — Шаг 4: запуск сортировки, живой прогресс, история запусков, откат и передача в Безлимит. */
(function () {
  'use strict';

  const App = window.App;
  const P = App.People;
  if (!P) return;
  const { esc, fmt, byId } = App;
  const s = P.s;

  P.sortMarkup = function sortMarkup() {
    return `<!-- ШАГ 4: Сортировка и откат -->
        <section id="ppl-panel-4" class="stack hidden" role="tabpanel" aria-labelledby="ppl-tab-4">
          <div class="card">
            <div class="card-head">
              <span class="icon-box accent">${App.icon('play')}</span>
              <div class="grow">
                <h2>Запуск сортировки</h2>
                <p class="tiny">Каждая операция записывается в журнал с SHA-256 и inode для безопасного отката и продолжения.</p>
              </div>
            </div>

            <div class="ppl-sort-summary" id="ppl-sort-summary"></div>

            <div id="ppl-move-guard" class="ppl-move-guard hidden">
              <label class="check-inline">
                <input type="checkbox" class="cbx" id="ppl-allow-move" data-action="ppl-toggle-move">
                <span><b>Подтверждаю перемещение (move):</b> исходные файлы перенесутся из исходной папки в целевую. Вернуть их можно кнопкой «Откатить» в журнале ниже.</span>
              </label>
            </div>

            <div class="row" style="margin-top:16px">
              <button type="button" class="primary big" id="ppl-sort-start-btn" data-action="ppl-sort-start">${App.icon('play')}Запустить сортировку</button>
              <button type="button" class="danger hidden" id="ppl-sort-stop-btn" data-action="ppl-stop">${App.icon('stop')}Остановить</button>
              <span class="spacer"></span>
              <button type="button" id="ppl-handoff-upload-btn" data-action="ppl-handoff-upload">${App.icon('upload')}Загрузить результат в Безлимит ${App.icon('arrow')}</button>
            </div>

            <div class="ppl-sort-progress" id="ppl-sort-progress-box">
              <div class="card-head" style="margin-bottom:10px">
                <div class="grow">
                  <div class="row">
                    <span class="pill" id="ppl-sort-phase-pill"><span class="pdot"></span>Ожидание</span>
                    <span class="small" id="ppl-sort-msg">Сортировка ещё не запускалась</span>
                  </div>
                </div>
                <b class="num" id="ppl-sort-pct">0%</b>
              </div>
              <progress id="ppl-sort-bar" aria-label="Прогресс сортировки" class="ppl-progress" value="0" max="100"></progress>
              <p class="tiny ppl-current-file" id="ppl-sort-file"></p>
              <div class="ppl-sort-counters" id="ppl-sort-counters"></div>
              <div id="ppl-sort-whisper"></div>
            </div>
          </div>

          <div class="card">
            <div class="card-head">
              <span class="icon-box">${App.icon('clock')}</span>
              <div class="grow">
                <h2>Журнал запусков и безопасный откат</h2>
                <p class="tiny">При откате проверяется целостность файла: изменённые вручную файлы пропускаются.</p>
              </div>
              <button type="button" class="small" id="ppl-runs-refresh-btn" data-action="ppl-runs-refresh">${App.icon('refresh')}Обновить</button>
            </div>

            <div class="table-wrap ppl-runs-wrap">
              <table class="list ppl-runs-table">
                <thead>
                  <tr>
                    <th>#</th>
                    <th>Дата</th>
                    <th>Режим</th>
                    <th>Целевая папка</th>
                    <th>Операции</th>
                    <th>Статус</th>
                    <th>Действия</th>
                  </tr>
                </thead>
                <tbody id="ppl-runs-tbody">
                  <tr><td colspan="7" class="muted">Загрузка журнала…</td></tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>`;
  };

  P.loadRuns = App.coalesce(async () => {
    const res = await App.api.get('/api/people/runs');
    s.runsError = res.ok ? '' : res.error || 'программа не ответила';
    if (!res.ok) {
      App.toast(res.error || 'Не удалось загрузить журнал запусков', 'err');
      if (!s.runs.length) P.renderRunsTable();
    } else if (res.data) {
      s.runs = Array.isArray(res.data.items) ? res.data.items : [];
      P.renderRunsTable();
      P.paintSortProgress();
      P.paintStepBadges();
    }
  });

  P.paintStep4Summary = function paintStep4Summary() {
    const sumEl = byId('ppl-sort-summary');
    const moveGuard = byId('ppl-move-guard');
    const allowCb = byId('ppl-allow-move');
    const startBtn = byId('ppl-sort-start-btn');
    const stopBtn = byId('ppl-sort-stop-btn');
    const handoffBtn = byId('ppl-handoff-upload-btn');
    if (!sumEl || !moveGuard || !startBtn) return;

    const opts = P.collectSortOptions();
    const running = !!(s.statusData && s.statusData.running);
    const effMode = (s.lastPlan && s.lastPlan.effective_mode) || opts.mode || 'hardlink';
    const isMove = opts.mode === 'move' || effMode === 'move';

    moveGuard.classList.toggle('hidden', !isMove);
    if (!isMove && allowCb) allowCb.checked = false;

    const lines = [];
    lines.push(`Источник: ${opts.source_dir || 'не указан'}`);
    lines.push(`Назначение: ${opts.target_dir || 'не указано'}`);
    lines.push(`Режим: ${P.MODE_LABELS[effMode] || effMode}`);
    if (s.lastPlan && !s.planDirty) {
      const n = Number(s.lastPlan.total_ops || 0);
      lines.push(
        `План: ${fmt.num(n)} ${fmt.plural(n, 'операция', 'операции', 'операций')}, требуется ${fmt.bytes(s.lastPlan.required_bytes || 0)}`
      );
    } else {
      lines.push('План не построен или настройки изменены — рекомендуется проверить на шаге 3.');
    }

    App.html(sumEl, lines.map((ln) => `<div>${esc(ln)}</div>`).join(''));

    const blockedBySpace = !!(s.lastPlan && !s.planDirty && s.lastPlan.enough_space === false);
    const blockedByMove = isMove && !(allowCb && allowCb.checked);
    startBtn.disabled = running || !opts.source_dir || !opts.target_dir || blockedByMove || blockedBySpace;
    if (stopBtn) stopBtn.classList.toggle('hidden', !running);

    const effectiveTarget =
      opts.target_dir ||
      (s.lastPlan && s.lastPlan.target_dir) ||
      (s.runs[0] && s.runs[0].target_dir) ||
      ((s.statusData && s.statusData.config && s.statusData.config.target_dir) || '');
    if (handoffBtn) handoffBtn.disabled = !effectiveTarget;
  };

  P.paintSortProgress = function paintSortProgress() {
    const phasePill = byId('ppl-sort-phase-pill');
    const msgEl = byId('ppl-sort-msg');
    const pctEl = byId('ppl-sort-pct');
    const bar = byId('ppl-sort-bar');
    const fileEl = byId('ppl-sort-file');
    const countersEl = byId('ppl-sort-counters');
    if (!phasePill || !bar || !countersEl) return;

    const st = s.statusData || {};
    const prog = st.progress || {};
    const running = !!st.running;
    const isSortOrRollback = st.task === 'sort' || st.task === 'rollback';
    const phase = isSortOrRollback ? (st.phase || 'idle') : 'idle';
    const label = P.PHASE_LABELS[phase] || phase;

    phasePill.className = P.phasePillClass(phase, running && isSortOrRollback);
    App.html(phasePill, `<span class="pdot"></span>${esc(label)}`);

    const latestRun = s.runs[0] || null;
    const activeRun = st.active_run || latestRun;

    const doneOps =
      prog.done_ops != null
        ? Number(prog.done_ops)
        : activeRun && activeRun.done_ops != null
          ? Number(activeRun.done_ops)
          : isSortOrRollback
            ? Number(prog.done || 0)
            : 0;
    const skippedOps =
      prog.skipped_ops != null
        ? Number(prog.skipped_ops)
        : activeRun && activeRun.skipped_ops != null
          ? Number(activeRun.skipped_ops)
          : 0;
    const failedOps =
      prog.failed_ops != null
        ? Number(prog.failed_ops)
        : activeRun && activeRun.failed_ops != null
          ? Number(activeRun.failed_ops)
          : 0;
    const totalOps =
      prog.total_ops != null
        ? Number(prog.total_ops)
        : isSortOrRollback && Number(prog.total || 0) > 0
          ? Number(prog.total)
          : activeRun && activeRun.total_ops != null
            ? Number(activeRun.total_ops)
            : 0;

    const pct = isSortOrRollback
      ? Math.max(0, Math.min(100, Number(prog.percent || 0)))
      : totalOps > 0
        ? Math.min(100, Math.round(((doneOps + skippedOps + failedOps) / totalOps) * 100))
        : 0;

    bar.max = 100;
    bar.value = pct;
    App.text(pctEl, `${Math.round(pct)}%`);
    App.text(
      msgEl,
      isSortOrRollback && st.message
        ? st.message
        : latestRun
          ? `Последний запуск #${latestRun.id}: ${P.RUN_STATUS_LABELS[latestRun.status] || latestRun.status}`
          : 'Сортировка ещё не запускалась'
    );
    App.text(
      fileEl,
      isSortOrRollback && prog.current_file ? `Текущий файл: ${prog.current_file}` : ''
    );

    App.html(
      countersEl,
      `<div class="ppl-kpi ok"><span class="ppl-kpi-label">Выполнено</span><b class="ppl-kpi-val num">${fmt.num(doneOps)}</b></div>` +
        `<div class="ppl-kpi"><span class="ppl-kpi-label">Пропущено</span><b class="ppl-kpi-val num">${fmt.num(skippedOps)}</b></div>` +
        `<div class="ppl-kpi${failedOps > 0 ? ' err' : ''}"><span class="ppl-kpi-label">Ошибок</span><b class="ppl-kpi-val num">${fmt.num(failedOps)}</b></div>` +
        `<div class="ppl-kpi"><span class="ppl-kpi-label">Всего операций</span><b class="ppl-kpi-val num">${fmt.num(totalOps)}</b></div>`
    );

    const whisperEl = byId('ppl-sort-whisper');
    if (whisperEl) {
      const doneSort = !running && !!(activeRun && activeRun.status === 'completed');
      App.html(
        whisperEl,
        doneSort && App.quietWhisper ? App.quietWhisper('Семейный архив разложен по людям.') : ''
      );
    }
  };

  P.updateRunsActionDisabled = function updateRunsActionDisabled(running) {
    const tbody = byId('ppl-runs-tbody');
    if (!tbody) return;
    for (const btn of tbody.querySelectorAll('button[data-action="ppl-run-resume"], button[data-action="ppl-run-rollback"]')) {
      if (btn.dataset.action === 'ppl-run-resume') {
        btn.disabled = !!running || btn.dataset.canResume !== '1';
      } else {
        btn.disabled = !!running;
      }
    }
  };

  P.renderRunsTable = function renderRunsTable() {
    const tbody = byId('ppl-runs-tbody');
    if (!tbody) return;
    tbody.replaceChildren();
    const running = !!(s.statusData && s.statusData.running);

    if (!s.runs.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 7;
      td.className = 'muted';
      td.textContent = s.runsError
        ? `Журнал не загрузился: ${s.runsError}. Нажмите «Обновить», чтобы попробовать ещё раз.`
        : 'Запусков сортировки ещё не было.';
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    const frag = document.createDocumentFragment();
    for (const r of s.runs) {
      const rid = Number(r.id);
      const tr = document.createElement('tr');

      const tdId = document.createElement('td');
      tdId.className = 'num';
      tdId.textContent = `#${rid}`;

      const tdDate = document.createElement('td');
      tdDate.className = 'tiny num';
      tdDate.textContent = P.formatTimestamp(r.created_at);

      const effMode = String(r.effective_mode || r.mode || '');
      const tdMode = document.createElement('td');
      tdMode.textContent = P.MODE_LABELS[effMode] || effMode || '—';

      const tdTarget = document.createElement('td');
      const pathSpan = document.createElement('span');
      pathSpan.className = 'ppl-path-cell';
      pathSpan.title = r.target_dir || '';
      pathSpan.textContent = r.target_dir || '—';
      tdTarget.appendChild(pathSpan);

      const tdOps = document.createElement('td');
      tdOps.className = 'tiny num';
      const done = Number(r.done_ops || 0);
      const skip = Number(r.skipped_ops || 0);
      const fail = Number(r.failed_ops || 0);
      const tot = Number(r.total_ops || 0);
      const pendingOps = r.pending_ops != null ? Number(r.pending_ops) : Math.max(0, tot - done - skip - fail);
      const rolledBackOps = Number(r.rolled_back_ops || 0);
      tdOps.textContent =
        `${fmt.num(done)} / ${fmt.num(tot)}` +
        (skip ? ` (проп. ${fmt.num(skip)})` : '') +
        (fail ? ` (ош. ${fmt.num(fail)})` : '') +
        (rolledBackOps ? ` (отк. ${fmt.num(rolledBackOps)})` : '');

      const tdStatus = document.createElement('td');
      const sp = P.runStatusPill(r.status);
      const pill = document.createElement('span');
      pill.className = sp.cls;
      pill.textContent = sp.label;
      tdStatus.appendChild(pill);

      const tdAct = document.createElement('td');
      const actWrap = document.createElement('div');
      actWrap.className = 'ppl-runs-actions';

      const canResume =
        r.status !== 'completed' &&
        r.status !== 'rolled_back' &&
        r.status !== 'running' &&
        pendingOps > 0 &&
        !(rolledBackOps > 0);
      const canRollback =
        r.status !== 'rolled_back' &&
        r.status !== 'running' &&
        (done > 0 || r.status === 'completed' || r.status === 'partial' || r.status === 'cancelled');

      if (canResume) {
        const resBtn = document.createElement('button');
        resBtn.type = 'button';
        resBtn.className = 'small';
        resBtn.dataset.action = 'ppl-run-resume';
        resBtn.dataset.runId = String(rid);
        resBtn.dataset.canResume = '1';
        resBtn.dataset.effectiveMode = effMode;
        resBtn.disabled = running;
        resBtn.textContent = 'Продолжить';
        actWrap.appendChild(resBtn);
      }

      if (canRollback) {
        const rbBtn = document.createElement('button');
        rbBtn.type = 'button';
        rbBtn.className = 'small danger';
        rbBtn.dataset.action = 'ppl-run-rollback';
        rbBtn.dataset.runId = String(rid);
        rbBtn.disabled = running;
        rbBtn.textContent = 'Откатить';
        actWrap.appendChild(rbBtn);
      }

      if (!canResume && !canRollback) {
        const dash = document.createElement('span');
        dash.className = 'tiny';
        dash.textContent = '—';
        actWrap.appendChild(dash);
      }
      tdAct.appendChild(actWrap);

      tr.append(tdId, tdDate, tdMode, tdTarget, tdOps, tdStatus, tdAct);
      frag.appendChild(tr);
    }
    tbody.appendChild(frag);
  };

  // ── Действия шага 4 ──

  App.action('ppl-toggle-move', () => {
    P.paintStep4Summary();
  });

  App.action('ppl-sort-start', (btn) =>
    P.run(
      btn,
      async () => {
        const opts = P.collectSortOptions();
        if (!opts.source_dir) return { ok: false, error: 'Укажите исходную папку на шаге 1' };
        if (!opts.target_dir) return { ok: false, error: 'Укажите целевую папку на шаге 3' };
        const isMove = opts.mode === 'move' || (s.lastPlan && s.lastPlan.effective_mode === 'move');
        const allowMove = isMove ? !!(byId('ppl-allow-move') && byId('ppl-allow-move').checked) : false;
        if (isMove && !allowMove) {
          return { ok: false, error: 'Подтвердите режим перемещения галочкой перед запуском' };
        }

        const res = await App.api.post('/api/people/sort/start', {
          ...opts,
          allow_move: allowMove,
        });
        if (res.ok) {
          s.wasRunning = true;
          s.lastRunningTask = 'sort';
          App.toast('Сортировка запущена', 'ok');
          await Promise.all([P.refreshPeopleStatus(true), P.loadRuns()]);
        }
        return res;
      },
      { okToast: false }
    )
  );

  App.action('ppl-handoff-upload', () => {
    const opts = P.collectSortOptions();
    const targetDir =
      opts.target_dir ||
      (s.lastPlan && s.lastPlan.target_dir) ||
      (s.runs[0] && s.runs[0].target_dir) ||
      ((s.statusData && s.statusData.config && s.statusData.config.target_dir) || '');
    if (!targetDir) {
      App.toast('Сначала укажите целевую папку сортировки', 'warn');
      return;
    }
    if (typeof App.uploadPrefillDir === 'function') {
      App.uploadPrefillDir(targetDir);
    }
    App.go('#/upload');
  });

  App.action('ppl-runs-refresh', () => P.loadRuns());

  App.action('ppl-run-resume', async (btn) => {
    const rid = Number(btn.dataset.runId);
    if (!rid) return;
    const run = s.runs.find((item) => Number(item.id) === rid);
    if (run) {
      const pendingOps = run.pending_ops != null ? Number(run.pending_ops) : 1;
      const rolledBackOps = Number(run.rolled_back_ops || 0);
      if (!(pendingOps > 0) || rolledBackOps > 0) {
        App.toast('Этот запуск нельзя продолжить: нет ожидающих операций или он уже частично откачен', 'warn');
        return;
      }
    }
    const effMode = (run && (run.effective_mode || run.mode)) || btn.dataset.effectiveMode || '';
    const isMove = effMode === 'move';
    if (isMove) {
      const yes = await App.confirm({
        title: 'Продолжить перемещение?',
        text: `Запуск #${rid} работает в режиме перемещения (move): оставшиеся исходные файлы перенесутся в целевую папку. Продолжить?`,
        ok: 'Продолжить перемещение',
        danger: true,
      });
      if (!yes) return;
    }
    await P.run(
      btn,
      async () => {
        const res = await App.api.post(
          `/api/people/runs/${encodeURIComponent(String(rid))}/resume`,
          { allow_move: isMove }
        );
        if (res.ok) {
          s.wasRunning = true;
          s.lastRunningTask = 'sort';
          App.toast(`Продолжение запуска #${rid} начато`, 'ok');
          await Promise.all([P.refreshPeopleStatus(true), P.loadRuns()]);
        }
        return res;
      },
      { okToast: false }
    );
  });

  App.action('ppl-run-rollback', async (btn) => {
    const rid = Number(btn.dataset.runId);
    if (!rid) return;
    const yes = await App.confirm({
      title: `Откатить запуск #${rid}?`,
      text: 'Программа безопасно вернёт перемещённые файлы и удалит только немодифицированные ссылки/копии с проверкой SHA-256. Изменённые вручную файлы затронуты не будут.',
      ok: 'Откатить запуск',
      danger: true,
    });
    if (!yes) return;
    await P.run(
      btn,
      async () => {
        const res = await App.api.post(`/api/people/runs/${encodeURIComponent(String(rid))}/rollback`, {});
        if (res.ok) {
          s.wasRunning = true;
          s.lastRunningTask = 'rollback';
          App.toast(`Откат запуска #${rid} начат`, 'ok');
          await Promise.all([P.refreshPeopleStatus(true), P.loadRuns()]);
        }
        return res;
      },
      { okToast: false }
    );
  });
})();
