/* Сортировка по людям — Шаг 3: правила раскладки, предпросмотр (Dry-Run), место на диске и дерево папок. */
(function () {
  'use strict';

  const App = window.App;
  const P = App.People;
  if (!P) return;
  const { esc, fmt, byId } = App;
  const s = P.s;

  P.planMarkup = function planMarkup() {
    return `<!-- ШАГ 3: Правила и предпросмотр -->
        <section id="ppl-panel-3" class="stack hidden" role="tabpanel" aria-labelledby="ppl-tab-3">
          <div class="card">
            <div class="card-head">
              <span class="icon-box">${App.icon('sliders')}</span>
              <div class="grow">
                <h2>Правила сортировки и предпросмотр (Dry-Run)</h2>
                <p class="tiny">Предпросмотр проверяет файловую систему и свободное место без изменения файлов на диске.</p>
              </div>
            </div>

            <label class="field">
              <span>Целевая папка для результата (должна быть отдельной от исходной)</span>
              <div class="row">
                <input type="text" id="ppl-dst" class="grow" placeholder="Например: D:\\Фото\\По_людям" spellcheck="false">
                <button type="button" id="ppl-pick-dst-btn" data-action="ppl-pick-dst">${App.icon('folder')}Выбрать папку…</button>
              </div>
            </label>

            <div class="ppl-rules-grid">
              <label class="field">
                <span>Способ раскладки файлов</span>
                <select id="ppl-opt-mode">
                  <option value="hardlink">Жёсткие ссылки — 0 доп. места, оригиналы остаются на месте</option>
                  <option value="copy">Копирование — оригиналы остаются на месте</option>
                  <option value="move">Перемещение — переносит оригиналы (нужно подтверждение)</option>
                </select>
              </label>

              <label class="field">
                <span>Структура папок</span>
                <select id="ppl-opt-layout">
                  <option value="people_first">По людям (Люди / Имя / Год / Месяц)</option>
                  <option value="dual">Двойная (По людям + По датам)</option>
                </select>
              </label>

              <label class="field">
                <span>Групповые фото (несколько людей в кадре)</span>
                <select id="ppl-opt-group">
                  <option value="each_person">В папку каждого человека</option>
                  <option value="shared_folder">В общую папку «Совместные»</option>
                  <option value="priority">Только главному по приоритету</option>
                </select>
              </label>

              <label class="field">
                <span>Фото и видео без лиц</span>
                <select id="ppl-opt-nofaces">
                  <option value="folder">В папку «Без_лиц»</option>
                  <option value="skip">Пропускать</option>
                </select>
              </label>

              <label class="field">
                <span>Неназванные люди</span>
                <select id="ppl-opt-unnamed">
                  <option value="folder">В папку «Нераспознанные»</option>
                  <option value="skip">Пропускать</option>
                </select>
              </label>
            </div>

            <div class="ppl-checks-row">
              <label class="check-inline">
                <input type="checkbox" class="cbx" id="ppl-opt-child-age" checked>
                <span>Подписывать возраст ребёнка в папках (при указанном годе рождения)</span>
              </label>
              <label class="check-inline">
                <input type="checkbox" class="cbx" id="ppl-opt-skip-ignored" checked>
                <span>Пропускать скрытых (прохожих)</span>
              </label>
              <label class="check-inline">
                <input type="checkbox" class="cbx" id="ppl-opt-preserve-dates" checked>
                <span>Сохранять даты съёмки файлов и папок</span>
              </label>
            </div>

            <div class="row" style="margin-top:16px">
              <button type="button" class="primary" id="ppl-preview-btn" data-action="ppl-preview">${App.icon('list')}Построить предпросмотр (Dry-Run)</button>
              <button type="button" id="ppl-save-rules-btn" data-action="ppl-save-rules">${App.icon('check')}Сохранить правила</button>
            </div>
          </div>

          <div id="ppl-preview-card" class="card hidden">
            <div class="card-head">
              <span class="icon-box ok">${App.icon('folder')}</span>
              <div class="grow">
                <h2>План раскладки</h2>
                <p class="tiny num" id="ppl-plan-summary"></p>
              </div>
              <span class="pill ok" id="ppl-plan-mode-pill"></span>
            </div>

            <div id="ppl-plan-fallback" class="banner safety hidden" style="box-shadow:none">
              <span class="b-icon">${App.icon('alert')}</span>
              <div>
                <h3>Автоматический переход на копирование</h3>
                <p id="ppl-plan-fallback-text"></p>
              </div>
            </div>

            <div id="ppl-plan-warnings" class="ppl-plan-warnings hidden"></div>

            <div class="ppl-disk-gauge" id="ppl-disk-gauge">
              <div class="row">
                <span class="small num grow" id="ppl-disk-text"></span>
                <span class="badge ok plain" id="ppl-disk-badge"></span>
              </div>
              <div class="ppl-disk-bar"><div class="ppl-disk-fill ok" id="ppl-disk-fill"></div></div>
            </div>

            <div class="ppl-cat-pills" id="ppl-plan-cats"></div>

            <div class="section-title" style="margin-top:18px">Виртуальное дерево папок</div>
            <div class="ppl-tree" id="ppl-plan-tree"></div>

            <div class="section-title" style="margin-top:18px" id="ppl-plan-sample-count">Примеры операций</div>
            <div class="table-wrap scroll">
              <table class="list">
                <thead>
                  <tr><th>Откуда</th><th>Куда</th><th>Операция</th><th>Размер</th></tr>
                </thead>
                <tbody id="ppl-plan-sample-tbody"></tbody>
              </table>
            </div>

            <div class="row" style="margin-top:18px">
              <button type="button" class="primary big" id="ppl-goto-step4-btn" data-action="ppl-step" data-step="4">Перейти к сортировке ${App.icon('arrow')}</button>
            </div>
          </div>
        </section>`;
  };

  function buildTreeNodeEl(node, depth) {
    const children = Array.isArray(node.children) ? node.children : [];
    const countTxt = `${fmt.num(node.count || 0)} ${fmt.plural(node.count || 0, 'файл', 'файла', 'файлов')}`;
    const bytesTxt = fmt.bytes(node.bytes || 0);

    if (!children.length) {
      const row = document.createElement('div');
      row.className = 'ppl-tree-row';
      row.style.setProperty('--depth', String(depth));
      const ico = document.createElement('span');
      ico.className = 'ico';
      ico.innerHTML = App.icon('folder');
      const nameSpan = document.createElement('span');
      nameSpan.className = 'grow';
      nameSpan.textContent = node.name || '';
      const metaSpan = document.createElement('span');
      metaSpan.className = 'tiny num';
      metaSpan.textContent = `${countTxt} · ${bytesTxt}`;
      row.append(ico, nameSpan, metaSpan);
      return row;
    }

    const det = document.createElement('details');
    det.className = 'ppl-tree-node';
    if (depth < 2) det.open = true;

    const sum = document.createElement('summary');
    sum.className = 'ppl-tree-row';
    const ico = document.createElement('span');
    ico.className = 'ico';
    ico.innerHTML = App.icon('folder');
    const nameSpan = document.createElement('span');
    nameSpan.className = 'grow';
    nameSpan.textContent = node.name || '';
    const metaSpan = document.createElement('span');
    metaSpan.className = 'tiny num';
    metaSpan.textContent = `${countTxt} · ${bytesTxt}`;
    sum.append(ico, nameSpan, metaSpan);
    det.appendChild(sum);

    const body = document.createElement('div');
    body.className = 'ppl-tree-children';
    for (const ch of children) {
      body.appendChild(buildTreeNodeEl(ch, depth + 1));
    }
    det.appendChild(body);
    return det;
  }

  P.renderPlanPreview = function renderPlanPreview() {
    const card = byId('ppl-preview-card');
    if (!card) return;
    if (!s.lastPlan) {
      card.classList.add('hidden');
      return;
    }
    card.classList.remove('hidden');

    const p = s.lastPlan;
    const totalOps = Number(p.total_ops || 0);
    const uniqueMedia = Number(p.unique_media || 0);
    const effMode = p.effective_mode || p.requested_mode || 'hardlink';
    const effLabel = P.MODE_LABELS[effMode] || effMode;

    const modePill = byId('ppl-plan-mode-pill');
    modePill.className = effMode === 'move' ? 'pill wait' : 'pill ok';
    App.html(modePill, `<span class="pdot"></span>Режим: ${esc(effLabel)}`);

    App.text(
      byId('ppl-plan-summary'),
      `${fmt.num(totalOps)} ${fmt.plural(totalOps, 'операция', 'операции', 'операций')} для ${fmt.num(uniqueMedia)} ${fmt.plural(uniqueMedia, 'файла', 'файлов', 'файлов')}`
    );

    const fb = byId('ppl-plan-fallback');
    if (p.mode_fallback_reason) {
      fb.classList.remove('hidden');
      App.text(byId('ppl-plan-fallback-text'), p.mode_fallback_reason);
    } else {
      fb.classList.add('hidden');
    }

    const warnBox = byId('ppl-plan-warnings');
    const extraWarnings = (Array.isArray(p.warnings) ? p.warnings : []).filter(
      (w) => w && w !== p.mode_fallback_reason
    );
    warnBox.replaceChildren();
    if (extraWarnings.length) {
      warnBox.classList.remove('hidden');
      for (const w of extraWarnings) {
        const div = document.createElement('div');
        div.className = 'tiny';
        div.textContent = `• ${w}`;
        warnBox.appendChild(div);
      }
    } else {
      warnBox.classList.add('hidden');
    }

    const reqBytes = Number(p.required_bytes || 0);
    const freeBytes = p.free_bytes != null ? Number(p.free_bytes) : null;
    const enough = p.enough_space !== false;
    App.text(
      byId('ppl-disk-text'),
      `Требуется: ${fmt.bytes(reqBytes)} · Свободно на диске: ${freeBytes != null ? fmt.bytes(freeBytes) : 'не определено'}`
    );
    const diskBadge = byId('ppl-disk-badge');
    diskBadge.className = enough ? 'badge ok plain' : 'badge err plain';
    App.text(diskBadge, enough ? 'Места достаточно' : 'Недостаточно места');

    const fillEl = byId('ppl-disk-fill');
    let usedPct = 0;
    if (reqBytes === 0) {
      usedPct = 0; // жёсткие ссылки места не занимают
    } else if (freeBytes && freeBytes > 0) {
      usedPct = Math.min(100, Math.max(4, Math.round((reqBytes / freeBytes) * 100)));
    } else {
      usedPct = 100;
    }
    fillEl.style.width = `${usedPct}%`;
    fillEl.className = `ppl-disk-fill ${enough ? 'ok' : 'err'}`;

    const catsEl = byId('ppl-plan-cats');
    catsEl.replaceChildren();
    const byCat = p.summary_by_category || {};
    for (const [key, label] of Object.entries(P.CATEGORY_LABELS)) {
      const val = Number(byCat[key] || 0);
      const pill = document.createElement('span');
      pill.className = `pill${val > 0 ? ' ok' : ''}`;
      pill.textContent = `${label}: ${fmt.num(val)}`;
      catsEl.appendChild(pill);
    }

    const treeEl = byId('ppl-plan-tree');
    treeEl.replaceChildren();
    if (p.tree_preview && p.tree_preview.name) {
      treeEl.appendChild(buildTreeNodeEl(p.tree_preview, 0));
    } else {
      const emptyTree = document.createElement('p');
      emptyTree.className = 'tiny';
      emptyTree.textContent = 'Папок для создания нет.';
      treeEl.appendChild(emptyTree);
    }

    const sampleOps = Array.isArray(p.sample_ops) ? p.sample_ops.slice(0, 80) : [];
    App.text(
      byId('ppl-plan-sample-count'),
      `Примеры операций (показано ${fmt.num(sampleOps.length)} из ${fmt.num(totalOps)})`
    );
    const tbody = byId('ppl-plan-sample-tbody');
    tbody.replaceChildren();
    if (!sampleOps.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 4;
      td.className = 'muted';
      td.textContent = 'Нет запланированных операций.';
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      const frag = document.createDocumentFragment();
      for (const op of sampleOps) {
        const tr = document.createElement('tr');

        const tdSrc = document.createElement('td');
        tdSrc.className = 'name';
        tdSrc.title = op.src_path || '';
        tdSrc.textContent = fmt.shortPath(op.src_path || '', 42);

        const tdDst = document.createElement('td');
        tdDst.className = 'name';
        tdDst.title = op.dst_path || op.rel_dst || '';
        tdDst.textContent = op.rel_dst || '';

        const tdOp = document.createElement('td');
        const opBadge = document.createElement('span');
        opBadge.className = `badge plain${op.op_type === 'move' ? ' wait' : ''}`;
        opBadge.textContent = P.MODE_LABELS[op.op_type] || op.op_type || '';
        tdOp.appendChild(opBadge);

        const tdSize = document.createElement('td');
        tdSize.className = 'num';
        tdSize.textContent = fmt.bytes(op.src_size || 0);

        tr.append(tdSrc, tdDst, tdOp, tdSize);
        frag.appendChild(tr);
      }
      tbody.appendChild(frag);
    }
  };

  P.bindPlan = function bindPlan() {
    const step3Inputs = [
      ['ppl-dst', 'target_dir', 'input'],
      ['ppl-opt-mode', 'mode', 'change'],
      ['ppl-opt-layout', 'tree_layout', 'change'],
      ['ppl-opt-group', 'group_policy', 'change'],
      ['ppl-opt-nofaces', 'no_faces_policy', 'change'],
      ['ppl-opt-unnamed', 'unnamed_policy', 'change'],
      ['ppl-opt-child-age', 'include_child_age', 'change'],
      ['ppl-opt-skip-ignored', 'skip_ignored', 'change'],
      ['ppl-opt-preserve-dates', 'preserve_dates', 'change'],
    ];
    for (const [id, key, evName] of step3Inputs) {
      const node = byId(id);
      if (node) node.addEventListener(evName, () => P.markStep3Dirty(key));
    }
  };

  // ── Действия шага 3 ──

  App.action('ppl-pick-dst', (btn) =>
    App.run(
      btn,
      async () => {
        const res = await App.api.post('/api/people/folder/pick', { field: 'target_dir' });
        if (res.ok && res.data && res.data.picked && res.data.path) {
          byId('ppl-dst').value = res.data.path;
          s.dirtyFields.delete('target_dir');
          P.invalidatePlan();
          await P.refreshPeopleStatus(true);
        }
        return res;
      },
      { okToast: false }
    )
  );

  App.action('ppl-save-rules', (btn) =>
    App.run(
      btn,
      async () => {
        const opts = P.collectSortOptions();
        const res = await P.saveSettings(opts);
        if (res.ok) {
          s.dirtyFields.clear();
          App.toast('Правила сортировки сохранены', 'ok');
        }
        await P.refreshPeopleStatus(true);
        return res;
      },
      { okToast: false }
    )
  );

  App.action('ppl-preview', (btn) =>
    App.run(
      btn,
      async () => {
        const opts = P.collectSortOptions();
        if (!opts.source_dir) return { ok: false, error: 'Укажите исходную папку на шаге 1' };
        if (!opts.target_dir) return { ok: false, error: 'Укажите целевую папку для результата' };

        const edits = s.planEdits;
        const cfgRes = await P.saveSettings(opts);
        if (!cfgRes.ok) return cfgRes;
        s.dirtyFields.clear();
        P.refreshPeopleStatus(true);

        const res = await App.api.post('/api/people/plan/preview', opts);
        if (!res.ok || !res.data) return res;

        // Большую папку сервер считает долго: правила за это время могли поменять, и план уже не про них
        if (s.planEdits !== edits) {
          return { ok: false, error: 'Пока считался план, вы поменяли правила — нажмите «Построить предпросмотр» ещё раз' };
        }
        s.lastPlan = res.data;
        s.planDirty = false;
        P.renderPlanPreview();
        P.paintStepBadges();
        if (P.paintStep4Summary) P.paintStep4Summary();

        const n = Number(s.lastPlan.total_ops || 0);
        App.toast(
          `Предпросмотр готов: ${fmt.num(n)} ${fmt.plural(n, 'операция', 'операции', 'операций')}`,
          'ok'
        );
        return res;
      },
      { okToast: false }
    )
  );
})();
