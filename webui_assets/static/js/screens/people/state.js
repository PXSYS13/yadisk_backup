/* Сортировка по людям — общее состояние, константы, утилиты, маршрутизация шагов и делегированные события. */
(function () {
  'use strict';

  const App = window.App;
  const { fmt, byId } = App;

  const P = (App.People = {
    PHASE_LABELS: {
      idle: 'Ожидание',
      downloading_model: 'Загрузка моделей распознавания',
      scanning: 'Сканирование папки',
      detecting: 'Поиск лиц на фото и видео',
      clustering: 'Кластеризация лиц по людям',
      sorting: 'Сортировка файлов',
      rollback: 'Безопасный откат',
      cancelled: 'Остановлено',
      done: 'Готово',
      error: 'Ошибка',
    },
    MODE_LABELS: {
      hardlink: 'Жёсткие ссылки',
      copy: 'Копирование',
      move: 'Перемещение',
    },
    CATEGORY_LABELS: {
      person: 'По людям',
      shared: 'Совместные',
      by_date: 'По датам',
      unnamed: 'Нераспознанные',
      no_faces: 'Без лиц',
    },
    RUN_STATUS_LABELS: {
      running: 'Выполняется',
      completed: 'Завершён',
      partial: 'Частично',
      cancelled: 'Остановлен',
      rolled_back: 'Откачен',
      failed: 'Ошибка',
    },
    s: {
      activeStep: 1,
      studioSubtab: 'all', // 'all' | 'bridges' | 'ignored'
      bridgeIndex: 0,
      statusData: null,
      persons: [],
      ageBridges: [],
      runs: [],
      studioSearch: '',
      studioFilter: 'all', // 'all' | 'named' | 'unnamed'
      selectedPersonIds: new Set(),
      lastPlan: null,
      planDirty: false,
      planEdits: 0,
      wasRunning: false,
      lastRunningTask: null,
      statusFetchInFlight: false,
      statusPendingForce: false,
      lastStatusFetchAt: 0,
      lastRunsPollAt: 0,
      inspectorPersonId: null,
      inspectorReqId: 0,
      inspectorFaces: [],
      inspectorSelectedFaceIds: new Set(),
      configHydrated: false,
      dirtyFields: new Set(),
      keyListenerBound: false,
      lastSavedModelPack: 'antelopev2',
      lastSavedPreferGpu: true,
    },
  });

  const s = P.s;

  // ── Вспомогательные функции ──

  P.run = function run(btn, fn, opts) {
    return App.run(btn, fn, opts).finally(() => {
      if (P.paintStatus) P.paintStatus();
    });
  };

  P.isCannotLinkError = function isCannotLinkError(res) {
    const raw = (res && (res.error || (res.data && (res.data.detail || res.data.msg)))) || '';
    const msg = String(raw).toLowerCase();
    return (
      msg.includes('cannot_link') ||
      msg.includes('на одном фото') ||
      msg.includes('разделены пользователем') ||
      msg.includes('409')
    );
  };

  P.formatYearSpan = function formatYearSpan(minY, maxY) {
    if (minY && maxY) return minY === maxY ? String(minY) : `${minY}–${maxY}`;
    if (minY) return String(minY);
    if (maxY) return String(maxY);
    return '';
  };

  P.formatTimestamp = function formatTimestamp(ts) {
    return App.fmtDateTime ? App.fmtDateTime(ts, '—') : '—';
  };

  P.personDisplayName = function personDisplayName(p) {
    if (!p) return 'Без имени';
    const nm = String(p.name || '').trim();
    return nm || `Человек #${p.id}`;
  };

  P.phasePillClass = function phasePillClass(phase, running) {
    if (running) return 'pill live';
    if (phase === 'done') return 'pill ok';
    if (phase === 'error') return 'pill err';
    if (phase === 'cancelled') return 'pill wait';
    return 'pill';
  };

  P.runStatusPill = function runStatusPill(status) {
    const label = P.RUN_STATUS_LABELS[status] || status || '—';
    let cls = 'pill';
    if (status === 'completed') cls = 'pill ok';
    else if (status === 'running') cls = 'pill live';
    else if (status === 'partial' || status === 'cancelled') cls = 'pill wait';
    else if (status === 'failed') cls = 'pill err';
    return { cls, label };
  };

  P.parseBirthYear = function parseBirthYear(raw) {
    const str = String(raw == null ? '' : raw).trim();
    if (!str) return { empty: true, value: null };
    const n = Number(str);
    if (!Number.isInteger(n) || n < 1850 || n > 2100) {
      return { empty: false, invalid: true, value: null };
    }
    return { empty: false, invalid: false, value: n };
  };

  P.makeCropImage = function makeCropImage(faceId, altText, cls) {
    if (!faceId) {
      const fb = document.createElement('div');
      fb.className = 'ppl-crop-fallback';
      fb.innerHTML = App.icon('users');
      return fb;
    }
    const img = document.createElement('img');
    img.className = cls || 'ppl-card-crop';
    img.loading = 'lazy';
    img.alt = altText || '';
    img.dataset.pplCrop = '1';
    img.src = `/api/people/faces/${encodeURIComponent(String(faceId))}/crop`;
    return img;
  };

  P.invalidatePlan = function invalidatePlan() {
    s.lastPlan = null;
    s.planDirty = true;
    s.planEdits += 1;
    if (P.renderPlanPreview) P.renderPlanPreview();
    P.paintStepBadges();
    if (P.paintStep4Summary) P.paintStep4Summary();
  };

  P.markStep3Dirty = function markStep3Dirty(key) {
    if (key) s.dirtyFields.add(key);
    P.invalidatePlan();
  };

  // Сохранённое запоминаем сразу. Раньше до следующего опроса форма брала прежние правила и затирала ими новые
  P.saveSettings = async function saveSettings(fields) {
    const res = await App.api.post('/api/people/settings', fields);
    if (res.ok && res.data && res.data.config && s.statusData) s.statusData.config = res.data.config;
    return res;
  };

  P.collectSortOptions = function collectSortOptions() {
    const srcEl = byId('ppl-src');
    const dstEl = byId('ppl-dst');
    return {
      source_dir: srcEl ? srcEl.value.trim() : '',
      target_dir: dstEl ? dstEl.value.trim() : '',
      mode: (byId('ppl-opt-mode') && byId('ppl-opt-mode').value) || 'hardlink',
      tree_layout: (byId('ppl-opt-layout') && byId('ppl-opt-layout').value) || 'people_first',
      include_child_age: !!(byId('ppl-opt-child-age') && byId('ppl-opt-child-age').checked),
      group_policy: (byId('ppl-opt-group') && byId('ppl-opt-group').value) || 'each_person',
      no_faces_policy: (byId('ppl-opt-nofaces') && byId('ppl-opt-nofaces').value) || 'folder',
      unnamed_policy: (byId('ppl-opt-unnamed') && byId('ppl-opt-unnamed').value) || 'folder',
      skip_ignored: !!(byId('ppl-opt-skip-ignored') && byId('ppl-opt-skip-ignored').checked),
      preserve_dates: !!(byId('ppl-opt-preserve-dates') && byId('ppl-opt-preserve-dates').checked),
    };
  };

  P.collectStep1Settings = function collectStep1Settings() {
    return {
      source_dir: (byId('ppl-src') && byId('ppl-src').value.trim()) || '',
      model_pack: (byId('ppl-model-pack') && byId('ppl-model-pack').value) || 'antelopev2',
      prefer_gpu: !!(byId('ppl-prefer-gpu') && byId('ppl-prefer-gpu').checked),
    };
  };

  let paneEnterTimer = null;

  P.setActiveStep = function setActiveStep(step) {
    const prev = s.activeStep;
    const n = Math.max(1, Math.min(4, Number(step) || 1));
    s.activeStep = n;
    clearTimeout(paneEnterTimer);
    paneEnterTimer = null;
    for (let i = 1; i <= 4; i++) {
      const panel = byId(`ppl-panel-${i}`);
      const tab = byId(`ppl-tab-${i}`);
      if (panel) {
        panel.classList.toggle('hidden', i !== n);
        if (panel.classList) panel.classList.remove('pane-enter');
        if (panel.dataset) delete panel.dataset.enter;
      }
      if (tab) {
        tab.classList.toggle('active', i === n);
        tab.setAttribute('aria-selected', i === n ? 'true' : 'false');
      }
    }
    if (prev && prev !== n) {
      const activePanel = byId(`ppl-panel-${n}`);
      if (activePanel && activePanel.classList) {
        if (activePanel.dataset) activePanel.dataset.enter = n > prev ? 'in' : 'back';
        activePanel.classList.add('pane-enter');
        paneEnterTimer = setTimeout(() => {
          paneEnterTimer = null;
          if (activePanel.classList) activePanel.classList.remove('pane-enter');
          if (activePanel.dataset) delete activePanel.dataset.enter;
        }, 320);
      }
    }
    if (n === 2 && P.refreshStudio) {
      P.refreshStudio();
    } else if (n === 4) {
      if (P.paintStep4Summary) P.paintStep4Summary();
      if (P.loadRuns) P.loadRuns();
    }
  };

  P.setStudioSubtab = function setStudioSubtab(tab) {
    if (tab !== 'all' && tab !== 'bridges' && tab !== 'ignored') return;
    s.studioSubtab = tab;
    s.selectedPersonIds.clear();
    P.paintStudioSubtabs();
    if (P.renderStudioContent) P.renderStudioContent();
  };

  P.paintStudioSubtabs = function paintStudioSubtabs() {
    const tabs = ['all', 'bridges', 'ignored'];
    for (const t of tabs) {
      const btn = byId(`ppl-subtab-${t}`);
      if (btn) {
        const active = s.studioSubtab === t;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
      }
    }
    const wallWrap = byId('ppl-wall-wrap');
    const bridgesWrap = byId('ppl-bridges-wrap');
    if (wallWrap) wallWrap.classList.toggle('hidden', s.studioSubtab === 'bridges');
    if (bridgesWrap) bridgesWrap.classList.toggle('hidden', s.studioSubtab !== 'bridges');

    const filterEl = byId('ppl-filter');
    if (filterEl) filterEl.classList.toggle('hidden', s.studioSubtab === 'ignored');
  };

  // ── Опрос /api/people/status ──

  P.refreshPeopleStatus = async function refreshPeopleStatus(force = false) {
    if (!force && App.state.offline) {
      if (P.paintOfflineState) P.paintOfflineState(true);
      return;
    }
    const now = Date.now();
    const minGap = s.statusData && s.statusData.running ? 750 : 5000;
    if (s.statusFetchInFlight) {
      if (force) s.statusPendingForce = true;
      return;
    }
    if (!force && now - s.lastStatusFetchAt < minGap) return;
    s.statusFetchInFlight = true;
    try {
      do {
        s.statusPendingForce = false;
        const res = await App.api.get('/api/people/status');
        if (s.statusPendingForce) continue;
        if (res.ok && res.data) {
          const prevRunning = s.wasRunning;
          const prevTask = s.lastRunningTask;
          s.statusData = res.data;
          s.lastStatusFetchAt = Date.now();
          const nowRunning = !!s.statusData.running;
          if (nowRunning) {
            s.lastRunningTask = s.statusData.task || s.lastRunningTask;
          }
          s.wasRunning = nowRunning;

          if (P.paintStatus) P.paintStatus();
          if (App.state.offline && P.paintOfflineState) P.paintOfflineState(true);

          if (nowRunning && (s.statusData.task === 'sort' || s.statusData.task === 'rollback')) {
            if (Date.now() - s.lastRunsPollAt >= 1800) {
              s.lastRunsPollAt = Date.now();
              if (P.loadRuns) P.loadRuns();
            }
          }

          if (prevRunning && !nowRunning) {
            P.handleTaskCompleted(s.statusData, prevTask);
          }
        } else if (!res.ok && force) {
          App.toast(res.error || 'Не удалось получить статус сортировки по людям', 'err');
        }
      } while (s.statusPendingForce);
    } finally {
      s.statusFetchInFlight = false;
    }
  };

  P.handleTaskCompleted = function handleTaskCompleted(st, finishedTask) {
    const phase = st.phase || 'done';
    if (phase === 'done') {
      if (st.error) {
        App.toast(st.message || st.error || 'Завершено с предупреждениями', 'warn');
      } else {
        App.toast(st.message || 'Операция завершена', 'ok');
      }
    } else if (phase === 'cancelled') {
      App.toast(st.message || 'Операция остановлена', 'warn');
    } else if (phase === 'error') {
      App.toast(st.error || st.message || 'Ошибка выполнения операции', 'err');
    }
    if (finishedTask === 'scan' || finishedTask === 'cluster') {
      P.invalidatePlan();
      if (P.refreshStudio) P.refreshStudio();
    } else if (s.activeStep === 2 && P.refreshStudio) {
      P.refreshStudio();
    }
    if ((finishedTask === 'sort' || finishedTask === 'rollback' || s.activeStep === 4) && P.loadRuns) {
      P.loadRuns();
    }
  };

  // ── Гидратация полей и бейджи шагов ──

  P.hydrateConfigFields = function hydrateConfigFields(cfg) {
    if (!cfg) return;
    s.lastSavedModelPack = cfg.model_pack || 'antelopev2';
    s.lastSavedPreferGpu = cfg.prefer_gpu !== false;

    const setVal = (id, key, val) => {
      const el = byId(id);
      if (!el || document.activeElement === el) return;
      if (s.configHydrated && s.dirtyFields.has(key)) return;
      if (el.type === 'checkbox') {
        el.checked = !!val;
      } else if (val != null) {
        el.value = String(val);
      }
    };

    const srcInput = byId('ppl-src');
    if (srcInput && document.activeElement !== srcInput && !s.dirtyFields.has('source_dir')) {
      const fallbackDl =
        App.state.status && App.state.status.config && App.state.status.config.download_dir;
      const desired = cfg.source_dir || (!s.configHydrated && fallbackDl) || '';
      if (desired && !srcInput.value) srcInput.value = desired;
      else if (cfg.source_dir && !s.configHydrated) srcInput.value = cfg.source_dir;
    }

    setVal('ppl-model-pack', 'model_pack', s.lastSavedModelPack);
    setVal('ppl-prefer-gpu', 'prefer_gpu', s.lastSavedPreferGpu);
    setVal('ppl-dst', 'target_dir', cfg.target_dir || '');
    setVal('ppl-opt-mode', 'mode', cfg.mode || 'hardlink');
    setVal('ppl-opt-layout', 'tree_layout', cfg.tree_layout || 'people_first');
    setVal('ppl-opt-group', 'group_policy', cfg.group_policy || 'each_person');
    setVal('ppl-opt-nofaces', 'no_faces_policy', cfg.no_faces_policy || 'folder');
    setVal('ppl-opt-unnamed', 'unnamed_policy', cfg.unnamed_policy || 'folder');
    setVal('ppl-opt-child-age', 'include_child_age', cfg.include_child_age !== false);
    setVal('ppl-opt-skip-ignored', 'skip_ignored', cfg.skip_ignored !== false);
    setVal('ppl-opt-preserve-dates', 'preserve_dates', cfg.preserve_dates !== false);

    s.configHydrated = true;
  };

  P.paintStepBadges = function paintStepBadges() {
    const stats = (s.statusData && s.statusData.stats) || {};
    const running = !!(s.statusData && s.statusData.running);
    const task = s.statusData && s.statusData.task;

    const b1 = byId('ppl-badge-1');
    if (b1) {
      if (running && (task === 'scan' || task === 'cluster')) {
        App.text(b1, `${Math.round(((s.statusData.progress || {}).percent) || 0)}%`);
      } else if (stats.media_total > 0) {
        App.text(b1, fmt.num(stats.media_total));
      } else {
        App.text(b1, '');
      }
    }

    const bridgeCount = Math.max(
      Number((s.statusData && s.statusData.age_bridge_count) || 0),
      s.ageBridges.length
    );
    const b2 = byId('ppl-badge-2');
    if (b2) {
      if (bridgeCount > 0) {
        b2.className = 'ppl-step-badge warn';
        b2.title = `Возможно, один и тот же человек: ${fmt.num(bridgeCount)} ${fmt.plural(bridgeCount, 'пара', 'пары', 'пар')} на проверку`;
        App.text(b2, `${fmt.num(stats.persons_total || s.persons.length)} · +${fmt.num(bridgeCount)}`);
      } else if ((stats.persons_total || s.persons.length) > 0) {
        b2.className = 'ppl-step-badge';
        b2.title = '';
        App.text(b2, fmt.num(stats.persons_total || s.persons.length));
      } else {
        b2.className = 'ppl-step-badge';
        App.text(b2, '');
      }
    }

    const b3 = byId('ppl-badge-3');
    if (b3) {
      App.text(b3, s.lastPlan && !s.planDirty ? fmt.num(s.lastPlan.total_ops || 0) : '');
    }

    const b4 = byId('ppl-badge-4');
    if (b4) {
      const rc = s.runs.length || Number(stats.sort_runs || 0);
      if (running && (task === 'sort' || task === 'rollback')) {
        App.text(b4, `${Math.round(((s.statusData.progress || {}).percent) || 0)}%`);
      } else {
        App.text(b4, rc > 0 ? fmt.num(rc) : '');
      }
    }
  };

  // ── Клавиатурные сочетания (Y / N на вкладке взросления, Ctrl+Z) ──

  function onGlobalKeydown(ev) {
    if (App.state.route !== 'people' || !ev || ev.repeat) return;

    const lbOpen = byId('ppl-lightbox') && !byId('ppl-lightbox').classList.contains('hidden');
    const inspOpen = byId('ppl-inspector-modal') && !byId('ppl-inspector-modal').classList.contains('hidden');
    const ysOpen = byId('year-summary-root') && !byId('year-summary-root').classList.contains('hidden');
    const gameOpen = byId('ny-game-root') && !byId('ny-game-root').classList.contains('hidden');
    const confirmOpen = !!document.querySelector('#dialog-root .dialog-backdrop');

    if (confirmOpen || lbOpen || ysOpen || gameOpen) return;

    const t = ev.target;
    const inEditable =
      t &&
      (t.tagName === 'INPUT' ||
        t.tagName === 'TEXTAREA' ||
        t.tagName === 'SELECT' ||
        t.isContentEditable);
    if (inEditable) return;

    // Ctrl+Z на шаге 2
    if ((ev.ctrlKey || ev.metaKey) && !ev.shiftKey && !ev.altKey && ev.code === 'KeyZ') {
      if (s.activeStep === 2) {
        ev.preventDefault();
        const undoBtn = byId('ppl-undo-btn');
        if (undoBtn && !undoBtn.disabled && P.performUndo) P.performUndo(undoBtn);
      }
      return;
    }

    // Y / N только на шаге 2 во вкладке «Похожи в разном возрасте» и без открытых модалок
    if (
      s.activeStep === 2 &&
      s.studioSubtab === 'bridges' &&
      !inspOpen &&
      s.ageBridges.length > 0 &&
      !ev.ctrlKey &&
      !ev.metaKey &&
      !ev.altKey
    ) {
      if (ev.code === 'KeyY' && P.submitBridgeDecision) {
        const yesBtn = byId('ppl-bridge-yes-btn');
        if (yesBtn && !yesBtn.disabled) {
          ev.preventDefault();
          P.submitBridgeDecision('merge', yesBtn);
        }
      } else if (ev.code === 'KeyN' && P.submitBridgeDecision) {
        const noBtn = byId('ppl-bridge-no-btn');
        if (noBtn && !noBtn.disabled) {
          ev.preventDefault();
          P.submitBridgeDecision('reject', noBtn);
        }
      }
    }
  }

  // ── Регистрация экрана App.screens.people ──

  App.screens.people = {
    mount(el) {
      el.innerHTML = `<div class="page-head">
          <h1>Сортировка по людям</h1>
          <p>Локальный поиск лиц на фото и видео, объединение детских и взрослых фотографий одного человека и безопасная раскладка по папкам. Оригиналы остаются на месте (по умолчанию используются жёсткие ссылки).</p>
        </div>

        <div class="ppl-steps" role="tablist" aria-label="Шаги сортировки по людям">
          <button type="button" class="ppl-step active" id="ppl-tab-1" role="tab" aria-selected="true" aria-controls="ppl-panel-1" data-action="ppl-step" data-step="1">
            <span class="ppl-step-num">1</span>
            <span class="ppl-step-title">Папка и поиск лиц</span>
            <span class="ppl-step-badge num" id="ppl-badge-1"></span>
          </button>
          <button type="button" class="ppl-step" id="ppl-tab-2" role="tab" aria-selected="false" aria-controls="ppl-panel-2" data-action="ppl-step" data-step="2">
            <span class="ppl-step-num">2</span>
            <span class="ppl-step-title">Кто на фото?</span>
            <span class="ppl-step-badge num" id="ppl-badge-2"></span>
          </button>
          <button type="button" class="ppl-step" id="ppl-tab-3" role="tab" aria-selected="false" aria-controls="ppl-panel-3" data-action="ppl-step" data-step="3">
            <span class="ppl-step-num">3</span>
            <span class="ppl-step-title">Правила и предпросмотр</span>
            <span class="ppl-step-badge num" id="ppl-badge-3"></span>
          </button>
          <button type="button" class="ppl-step" id="ppl-tab-4" role="tab" aria-selected="false" aria-controls="ppl-panel-4" data-action="ppl-step" data-step="4">
            <span class="ppl-step-num">4</span>
            <span class="ppl-step-title">Сортировка и откат</span>
            <span class="ppl-step-badge num" id="ppl-badge-4"></span>
          </button>
        </div>

        <div id="ppl-unavail-banner" class="banner warn hidden" role="status">
          <span class="b-icon">${App.icon('info')}</span>
          <div class="grow">
            <h3>Сортировка по людям недоступна на этой системе</h3>
            <p id="ppl-unavail-text"></p>
          </div>
        </div>

        <div id="ppl-error-banner" class="banner action hidden" role="alert">
          <span class="b-icon">${App.icon('alert')}</span>
          <div class="grow">
            <h3>Ошибка операции</h3>
            <p id="ppl-error-text"></p>
          </div>
        </div>

        ${P.scanMarkup ? P.scanMarkup() : ''}
        ${P.studioMarkup ? P.studioMarkup() : ''}
        ${P.planMarkup ? P.planMarkup() : ''}
        ${P.sortMarkup ? P.sortMarkup() : ''}
        ${P.modalsMarkup ? P.modalsMarkup() : ''}`;

      // Делегированный обработчик ошибок загрузки кропов лиц (вместо слушателя на каждой карточке)
      if (el.addEventListener) {
        el.addEventListener('error', (ev) => {
          const img = ev.target;
          if (img && img.dataset && img.dataset.pplCrop) {
            const fb = document.createElement('div');
            fb.className = 'ppl-crop-fallback';
            fb.innerHTML = App.icon('users');
            img.replaceWith(fb);
          }
        }, true);

        // Делегированный Enter в полях имени/года рождения карточки человека
        el.addEventListener('keydown', (ev) => {
          if (ev.key !== 'Enter') return;
          const target = ev.target;
          if (!target || !target.classList) return;
          if (!target.classList.contains('ppl-name-input') && !target.classList.contains('ppl-birth-input')) return;
          const card = target.closest && target.closest('.ppl-card[data-person-id]');
          if (!card) return;
          ev.preventDefault();
          const pid = Number(card.dataset.personId);
          const saveBtn = card.querySelector('button[data-action="ppl-save-person"]');
          if (pid && P.savePersonCard) P.savePersonCard(pid, saveBtn);
        });
      }

      if (P.bindScan) P.bindScan();
      if (P.bindStudio) P.bindStudio();
      if (P.bindPlan) P.bindPlan();
      if (P.bindSort) P.bindSort();

      if (!s.keyListenerBound && document.addEventListener) {
        s.keyListenerBound = true;
        document.addEventListener('keydown', onGlobalKeydown);
      }
    },

    show() {
      P.refreshPeopleStatus(true);
      if (s.activeStep === 2 && P.refreshStudio) P.refreshStudio();
      if (s.activeStep === 4 && P.loadRuns) P.loadRuns();
    },

    hide() {
      if (P.cancelStudioSearch) P.cancelStudioSearch();
      if (P.closeLightbox) P.closeLightbox();
      if (P.closeInspector) P.closeInspector();
    },

    update() {
      const offline = !!App.state.offline;
      if (!offline) {
        P.paintOfflineState(false);
        if (P.paintStatus) P.paintStatus();
      }
      P.refreshPeopleStatus(false);
      if (offline) P.paintOfflineState(true);
    },
  };

  const PPL_MUT_IDS = [
    'ppl-scan-btn', 'ppl-cluster-btn', 'ppl-pick-src-btn', 'ppl-pick-dst-btn',
    'ppl-use-dl-btn', 'ppl-reset-btn', 'ppl-save-rules-btn', 'ppl-preview-btn',
    'ppl-sort-start-btn', 'ppl-stop-btn', 'ppl-sort-stop-btn', 'ppl-undo-btn',
    'ppl-merge-btn', 'ppl-bridge-yes-btn', 'ppl-bridge-no-btn',
  ];

  P.paintOfflineState = function paintOfflineState(forceOffline) {
    const offline = forceOffline !== undefined ? !!forceOffline : !!App.state.offline;
    for (const id of PPL_MUT_IDS) {
      const btn = byId(id);
      if (!btn) continue;
      if (offline) {
        if (!btn.disabled) {
          btn.disabled = true;
          if (btn.dataset) btn.dataset.offDis = '1';
        }
      } else if (btn.dataset && btn.dataset.offDis === '1') {
        delete btn.dataset.offDis;
        btn.disabled = false;
      }
    }
    for (let i = 1; i <= 4; i++) {
      const panel = byId(`ppl-panel-${i}`);
      if (!panel || typeof panel.querySelectorAll !== 'function') continue;
      const sel = 'button[data-action="ppl-save-person"], button[data-action="ppl-run-resume"], button[data-action="ppl-run-rollback"]';
      for (const btn of panel.querySelectorAll(sel)) {
        if (offline) {
          if (!btn.disabled) {
            btn.disabled = true;
            if (btn.dataset) btn.dataset.offDis = '1';
          }
        } else if (btn.dataset && btn.dataset.offDis === '1') {
          delete btn.dataset.offDis;
          btn.disabled = false;
        }
      }
    }
  };

  App.action('ppl-step', (el) => {
    P.setActiveStep(el.dataset.step);
  });

  App.action('ppl-subtab', (el) => {
    P.setStudioSubtab(el.dataset.subtab);
  });
})();
