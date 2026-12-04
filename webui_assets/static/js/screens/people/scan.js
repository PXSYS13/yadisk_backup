/* Сортировка по людям — Шаг 1: папка с архивом, выбор модели/GPU, сканирование и прогресс. */
(function () {
  'use strict';

  const App = window.App;
  const P = App.People;
  if (!P) return;
  const { esc, fmt, byId } = App;
  const s = P.s;

  P.scanMarkup = function scanMarkup() {
    return `<!-- ШАГ 1: Папка и поиск лиц -->
        <section id="ppl-panel-1" class="stack" role="tabpanel" aria-labelledby="ppl-tab-1">
          <div class="card">
            <div class="card-head">
              <span class="icon-box accent">${App.icon('users')}</span>
              <div class="grow">
                <h2>Папка с архивом и параметры поиска лиц</h2>
                <p class="tiny">Исходная папка открывается только на чтение — оригиналы остаются на месте.</p>
              </div>
              <span class="ppl-hw-pill" id="ppl-hw-pill">Проверка оборудования…</span>
            </div>

            <label class="field">
              <span>Папка с фотографиями и видео</span>
              <div class="row">
                <input type="text" id="ppl-src" class="grow" placeholder="Например: D:\\Фото\\Архив" spellcheck="false">
                <button type="button" id="ppl-pick-src-btn" data-action="ppl-pick-src">${App.icon('folder')}Выбрать папку…</button>
                <button type="button" id="ppl-use-dl-btn" data-action="ppl-use-dl">${App.icon('download')}Взять папку скачивания</button>
              </div>
            </label>

            <div class="grid-2">
              <label class="field">
                <span>Пакет моделей распознавания</span>
                <select id="ppl-model-pack">
                  <option value="antelopev2">antelopev2 — Рекомендуется для детей (точнее)</option>
                  <option value="buffalo_l">buffalo_l — Быстрее</option>
                </select>
              </label>
              <div class="field ppl-checks-row" style="align-self:end;padding-bottom:10px">
                <label class="check-inline">
                  <input type="checkbox" class="cbx" id="ppl-prefer-gpu" checked>
                  <span>Использовать видеокарту (GPU), если доступна</span>
                </label>
              </div>
            </div>

            <div class="row" style="margin-top:16px">
              <button type="button" class="primary" id="ppl-scan-btn" data-action="ppl-scan">${App.icon('play')}Сканировать и найти лица</button>
              <button type="button" class="danger hidden" id="ppl-stop-btn" data-action="ppl-stop">${App.icon('stop')}Остановить</button>
              <button type="button" id="ppl-cluster-btn" data-action="ppl-cluster">${App.icon('refresh')}Перекластеризовать</button>
              <span class="spacer"></span>
              <button type="button" class="danger" id="ppl-reset-btn" data-action="ppl-reset">${App.icon('trash')}Сбросить индекс</button>
            </div>
          </div>

          <div class="card">
            <div class="card-head">
              <span class="icon-box">${App.icon('activity')}</span>
              <div class="grow">
                <div class="row">
                  <h2>Прогресс и статистика</h2>
                  <span class="pill" id="ppl-phase-pill"><span class="pdot"></span>Ожидание</span>
                </div>
                <p class="tiny" id="ppl-phase-msg">Ожидание</p>
              </div>
              <b class="num" id="ppl-progress-pct">0%</b>
            </div>

            <progress id="ppl-progress-bar" class="ppl-progress" value="0" max="100"></progress>
            <p class="tiny ppl-current-file" id="ppl-current-file"></p>

            <div class="ppl-kpis" id="ppl-kpis"></div>

            <div class="row" style="margin-top:16px">
              <button type="button" class="primary" id="ppl-goto-step2-btn" data-action="ppl-step" data-step="2" disabled>Перейти к разметке людей ${App.icon('arrow')}</button>
            </div>

            <div class="section-title" style="margin-top:20px">Журнал событий</div>
            <div class="ppl-feed" id="ppl-events">
              <p class="tiny">События появятся после запуска сканирования.</p>
            </div>
          </div>
        </section>`;
  };

  P.paintHardwarePill = function paintHardwarePill(model) {
    const pill = byId('ppl-hw-pill');
    if (!pill) return;
    const m = model || {};
    const providers = Array.isArray(m.providers) ? m.providers : [];
    const activeGpu = providers.find((p) => p && p !== 'CPUExecutionProvider');
    const gpuName = activeGpu
      ? activeGpu
          .replace('ExecutionProvider', '')
          .replace('Dml', 'DirectML')
          .replace('CUDA', 'CUDA')
          .replace('CoreML', 'CoreML')
      : '';
    const hwLabel = activeGpu
      ? `GPU: ${gpuName}`
      : m.gpu_available
        ? 'CPU (GPU доступна)'
        : 'CPU';
    const readyLabel = m.ready
      ? `Модель ${m.pack || 'antelopev2'} готова`
      : `Модель ${m.pack || 'antelopev2'} загрузится при старте`;
    const cls = activeGpu && m.ready ? 'ppl-hw-pill ok' : m.ready ? 'ppl-hw-pill info' : 'ppl-hw-pill warn';
    pill.className = cls;
    App.text(pill, `${hwLabel} · ${readyLabel}`);
  };

  P.paintStatus = function paintStatus() {
    const st = s.statusData;
    if (!st || !byId('ppl-src')) return;
    const cfg = st.config || {};
    const stats = st.stats || {};
    const prog = st.progress || {};
    const running = !!st.running;
    const phase = st.phase || 'idle';

    const unavailable = st.available === false;
    P.hydrateConfigFields(cfg);
    if (unavailable) {
      const pill = byId('ppl-hw-pill');
      if (pill) {
        pill.className = 'ppl-hw-pill warn';
        App.text(pill, 'Модуль недоступен на этой ОС');
      }
    } else {
      P.paintHardwarePill(st.model);
    }

    const unavailBanner = byId('ppl-unavail-banner');
    if (unavailBanner) {
      if (unavailable) {
        unavailBanner.classList.remove('hidden');
        App.text(
          byId('ppl-unavail-text'),
          st.unavailable_reason ||
            'Дополнительные библиотеки распознавания лиц недоступны на этой системе. Бэкап Яндекс.Диска, Безлимит, ссылки и загрузка работают полностью.'
        );
      } else {
        unavailBanner.classList.add('hidden');
      }
    }

    // Заметный баннер ошибки при наличии st.error
    const errBanner = byId('ppl-error-banner');
    if (errBanner) {
      if (st.error) {
        errBanner.classList.remove('hidden');
        App.text(byId('ppl-error-text'), st.error);
      } else {
        errBanner.classList.add('hidden');
      }
    }

    // Кнопки шага 1
    const locked = running || unavailable;
    byId('ppl-pick-src-btn').disabled = locked;
    byId('ppl-use-dl-btn').disabled = locked;
    byId('ppl-model-pack').disabled = locked;
    byId('ppl-prefer-gpu').disabled = locked;
    byId('ppl-scan-btn').disabled = locked;
    byId('ppl-cluster-btn').disabled = locked || !(stats.faces_active > 0);
    byId('ppl-reset-btn').disabled = locked;
    byId('ppl-stop-btn').classList.toggle('hidden', !running);

    // Прогресс шага 1
    const phaseLabel = P.PHASE_LABELS[phase] || phase;
    const phasePill = byId('ppl-phase-pill');
    phasePill.className = P.phasePillClass(phase, running);
    App.html(phasePill, `<span class="pdot"></span>${esc(phaseLabel)}`);
    App.text(byId('ppl-phase-msg'), st.message || phaseLabel);

    const pct = Math.max(0, Math.min(100, Number(prog.percent || 0)));
    const bar = byId('ppl-progress-bar');
    bar.max = 100;
    bar.value = pct;
    App.text(byId('ppl-progress-pct'), `${Math.round(pct)}%`);
    App.text(byId('ppl-current-file'), prog.current_file ? `Файл: ${prog.current_file}` : '');

    // KPI плитки: Фото, Видео, Лиц, Людей, Ошибок
    App.html(
      byId('ppl-kpis'),
      `<div class="ppl-kpi"><span class="ppl-kpi-label">Фото</span><b class="ppl-kpi-val num">${fmt.num(stats.photos || 0)}</b><span class="ppl-kpi-sub">обработано ${fmt.num(stats.scanned || 0)}</span></div>` +
        `<div class="ppl-kpi"><span class="ppl-kpi-label">Видео</span><b class="ppl-kpi-val num">${fmt.num(stats.videos || 0)}</b><span class="ppl-kpi-sub">${esc(fmt.bytes(stats.total_bytes || 0))}</span></div>` +
        `<div class="ppl-kpi"><span class="ppl-kpi-label">Лиц</span><b class="ppl-kpi-val num">${fmt.num(stats.faces_active || 0)}</b><span class="ppl-kpi-sub">назначено ${fmt.num(stats.faces_assigned || 0)}</span></div>` +
        `<div class="ppl-kpi ok"><span class="ppl-kpi-label">Людей</span><b class="ppl-kpi-val num">${fmt.num(stats.persons_total || 0)}</b><span class="ppl-kpi-sub">названо ${fmt.num(stats.persons_named || 0)}</span></div>` +
        `<div class="ppl-kpi${stats.errors > 0 ? ' err' : ''}"><span class="ppl-kpi-label">Ошибок</span><b class="ppl-kpi-val num">${fmt.num(stats.errors || 0)}</b><span class="ppl-kpi-sub">чтения медиа</span></div>`
    );

    const goto2 = byId('ppl-goto-step2-btn');
    if (goto2) goto2.disabled = !(stats.persons_total > 0 || s.persons.length > 0);

    // Лента событий
    const events = Array.isArray(st.events) ? st.events : [];
    const feedEl = byId('ppl-events');
    if (feedEl) {
      if (!events.length) {
        App.html(feedEl, '<p class="tiny">События появятся после запуска сканирования.</p>');
      } else {
        App.html(
          feedEl,
          events
            .slice(0, 30)
            .map((ev) => {
              const kind = ['ok', 'warn', 'err', 'run', 'info'].includes(ev.kind) ? ev.kind : 'info';
              return `<div class="ppl-feed-row ${kind}"><span class="tiny num">${esc(ev.at || '')}</span><span>${esc(ev.text || '')}</span></div>`;
            })
            .join('')
        );
      }
    }

    // Undo кнопка на шаге 2
    const undoBtn = byId('ppl-undo-btn');
    const undoHint = byId('ppl-undo-hint');
    const lastUndo = st.last_undo || null;
    if (undoBtn) {
      undoBtn.disabled = !lastUndo || running;
      undoBtn.title = lastUndo && lastUndo.description ? `Отменить: ${lastUndo.description}` : 'Нет действий для отмены';
    }
    if (undoHint) {
      App.text(undoHint, lastUndo && lastUndo.description ? lastUndo.description : '');
    }

    if (P.paintStudioCounts) P.paintStudioCounts();
    P.paintStepBadges();
    if (P.paintStep4Summary) P.paintStep4Summary();
    if (P.paintSortProgress) P.paintSortProgress();
    if (P.updateRunsActionDisabled) P.updateRunsActionDisabled(running);
  };

  P.bindScan = function bindScan() {
    const srcEl = byId('ppl-src');
    if (srcEl) srcEl.addEventListener('input', () => P.markStep3Dirty('source_dir'));

    const packEl = byId('ppl-model-pack');
    if (packEl) {
      packEl.addEventListener('change', async () => {
        const prev = s.lastSavedModelPack;
        const next = packEl.value || 'antelopev2';
        packEl.disabled = true;
        try {
          const res = await App.api.post('/api/people/settings', { model_pack: next });
          s.dirtyFields.delete('model_pack');
          if (!res.ok) {
            packEl.value = prev;
            App.toast(res.error || 'Не удалось сохранить выбор модели', 'err');
          } else {
            s.lastSavedModelPack = next;
          }
          await P.refreshPeopleStatus(true);
        } finally {
          const locked = !!(s.statusData && (s.statusData.running || s.statusData.available === false));
          packEl.disabled = locked;
        }
      });
    }

    const gpuEl = byId('ppl-prefer-gpu');
    if (gpuEl) {
      gpuEl.addEventListener('change', async () => {
        const prev = s.lastSavedPreferGpu;
        const next = !!gpuEl.checked;
        gpuEl.disabled = true;
        try {
          const res = await App.api.post('/api/people/settings', { prefer_gpu: next });
          s.dirtyFields.delete('prefer_gpu');
          if (!res.ok) {
            gpuEl.checked = prev;
            App.toast(res.error || 'Не удалось сохранить настройку GPU', 'err');
          } else {
            s.lastSavedPreferGpu = next;
          }
          await P.refreshPeopleStatus(true);
        } finally {
          const locked = !!(s.statusData && (s.statusData.running || s.statusData.available === false));
          gpuEl.disabled = locked;
        }
      });
    }
  };

  // ── Действия шага 1 ──

  App.action('ppl-pick-src', (btn) =>
    App.run(
      btn,
      async () => {
        const res = await App.api.post('/api/people/folder/pick', { field: 'source_dir' });
        if (res.ok && res.data && res.data.picked && res.data.path) {
          byId('ppl-src').value = res.data.path;
          s.dirtyFields.delete('source_dir');
          P.invalidatePlan();
          await P.refreshPeopleStatus(true);
        }
        return res;
      },
      { okToast: false }
    )
  );

  App.action('ppl-use-dl', (btn) =>
    App.run(
      btn,
      async () => {
        const dlDir =
          App.state.status && App.state.status.config && App.state.status.config.download_dir;
        if (!dlDir) {
          App.toast('Папка скачивания пока не указана в разделе «Настройки»', 'warn');
          return { ok: true };
        }
        byId('ppl-src').value = dlDir;
        s.dirtyFields.delete('source_dir');
        P.invalidatePlan();
        const res = await App.api.post('/api/people/settings', { source_dir: dlDir });
        await P.refreshPeopleStatus(true);
        if (res.ok) App.toast('Подставлена папка скачивания', 'ok');
        return res;
      },
      { okToast: false }
    )
  );

  App.action('ppl-scan', (btn) =>
    App.run(
      btn,
      async () => {
        const s1 = P.collectStep1Settings();
        if (!s1.source_dir) return { ok: false, error: 'Укажите папку с фотографиями и видео' };
        const cfgRes = await App.api.post('/api/people/settings', s1);
        if (!cfgRes.ok) return cfgRes;
        const res = await App.api.post('/api/people/scan/start', {
          source_dir: s1.source_dir,
          recluster: true,
          model_pack: s1.model_pack,
          prefer_gpu: s1.prefer_gpu,
        });
        if (res.ok) {
          s.dirtyFields.delete('source_dir');
          s.dirtyFields.delete('model_pack');
          s.dirtyFields.delete('prefer_gpu');
          s.lastSavedModelPack = s1.model_pack;
          s.lastSavedPreferGpu = s1.prefer_gpu;
          s.wasRunning = true;
          s.lastRunningTask = 'scan';
          App.toast('Сканирование и поиск лиц запущены', 'ok');
        }
        await P.refreshPeopleStatus(true);
        return res;
      },
      { okToast: false }
    )
  );

  App.action('ppl-cluster', (btn) =>
    App.run(
      btn,
      async () => {
        const res = await App.api.post('/api/people/cluster/run', {});
        if (res.ok) {
          s.wasRunning = true;
          s.lastRunningTask = 'cluster';
          App.toast('Перекластеризация запущена', 'ok');
        }
        await P.refreshPeopleStatus(true);
        return res;
      },
      { okToast: false }
    )
  );

  App.action('ppl-stop', (btn) =>
    App.run(
      btn,
      async () => {
        const res = await App.api.post('/api/people/task/stop', {});
        if (res.ok) App.toast('Запрошена остановка текущей операции', 'info');
        await P.refreshPeopleStatus(true);
        return res;
      },
      { okToast: false }
    )
  );

  App.action('ppl-reset', async (btn) => {
    const yes = await App.confirm({
      title: 'Сбросить индекс распознанных лиц?',
      text: 'Очистятся локальная база лиц, имена людей и кеш миниатюр. Оригиналы фото и видео на диске остаются на месте.',
      ok: 'Сбросить индекс',
      danger: true,
    });
    if (!yes) return;
    await App.run(
      btn,
      async () => {
        const res = await App.api.post('/api/people/reset', {});
        if (res.ok) {
          s.selectedPersonIds.clear();
          P.invalidatePlan();
          App.toast('Индекс лиц очищен', 'ok');
        }
        await Promise.all([P.refreshPeopleStatus(true), P.refreshStudio ? P.refreshStudio() : Promise.resolve()]);
        return res;
      },
      { okToast: false }
    );
  });
})();
