/* Сортировка по людям — Шаг 2: стена лиц, очередь взросления детей (Age-Bridge),
   модальное окно инспектора кластера и Lightbox полного кадра. */
(function () {
  'use strict';

  const App = window.App;
  const P = App.People;
  if (!P) return;
  const { fmt, byId } = App;
  const s = P.s;

  let inspectorTrap = null;
  let lightboxTrap = null;

  P.studioMarkup = function studioMarkup() {
    return `<!-- ШАГ 2: Кто на фото? + Взросление детей -->
        <section id="ppl-panel-2" class="stack hidden" role="tabpanel" aria-labelledby="ppl-tab-2">
          <div class="card">
            <div class="ppl-studio-bar">
              <div class="seg-tabs ppl-subtabs">
                <button type="button" class="seg-tab active" id="ppl-subtab-all" aria-pressed="true" data-action="ppl-subtab" data-subtab="all">
                  Все люди <span class="cnt" id="ppl-subtab-all-cnt">0</span>
                </button>
                <button type="button" class="seg-tab" id="ppl-subtab-bridges" aria-pressed="false" data-action="ppl-subtab" data-subtab="bridges">
                  Похожи в разном возрасте <span class="cnt" id="ppl-subtab-bridges-cnt">0</span>
                </button>
                <button type="button" class="seg-tab" id="ppl-subtab-ignored" aria-pressed="false" data-action="ppl-subtab" data-subtab="ignored">
                  Прохожие / скрытые <span class="cnt" id="ppl-subtab-ignored-cnt">0</span>
                </button>
              </div>
              <div class="row">
                <span class="tiny" id="ppl-undo-hint"></span>
                <button type="button" class="small" id="ppl-undo-btn" data-action="ppl-undo" disabled>${App.icon('back')}Отменить (Ctrl+Z)</button>
                <button type="button" class="small" id="ppl-studio-refresh-btn" data-action="ppl-studio-refresh">${App.icon('refresh')}Обновить</button>
              </div>
            </div>

            <!-- Стена лиц -->
            <div id="ppl-wall-wrap">
              <div class="ppl-toolbar">
                <div class="search-wrap">
                  ${App.icon('search')}
                  <input type="text" id="ppl-search" aria-label="Поиск по имени или номеру" placeholder="Поиск по имени или номеру…" spellcheck="false">
                </div>
                <select id="ppl-filter" aria-label="Фильтр профилей">
                  <option value="all">Все</option>
                  <option value="named">Названные</option>
                  <option value="unnamed">Без имени</option>
                </select>
                <button type="button" class="primary small" id="ppl-goto-step3-btn" data-action="ppl-step" data-step="3">Правила и предпросмотр ${App.icon('arrow')}</button>
              </div>

              <div id="ppl-merge-bar" class="ppl-merge-bar hidden">
                <b id="ppl-merge-count">Выбрано профилей: 0</b>
                <span class="spacer"></span>
                <button type="button" class="primary small" id="ppl-merge-btn" data-action="ppl-merge-selected">${App.icon('users')}Объединить выбранных</button>
                <button type="button" class="small" id="ppl-clear-sel-btn" data-action="ppl-clear-selection">Снять выбор</button>
              </div>

              <div id="ppl-wall-empty" class="empty-box hidden">
                <span class="icon-box">${App.icon('users')}</span>
                <p id="ppl-wall-empty-text">Профилей пока нет.</p>
              </div>
              <div id="ppl-wall-grid" class="ppl-wall"></div>
            </div>

            <!-- Очередь взросления детей (Age-Bridge) -->
            <div id="ppl-bridges-wrap" class="hidden">
              <div class="ppl-bridge-bar">
                <b id="ppl-bridge-counter">Кандидатов нет</b>
                <span class="tiny">Клавиши: <code>Y</code> — один человек, <code>N</code> — разные люди</span>
              </div>

              <div id="ppl-bridge-empty" class="empty-box">
                <span class="icon-box ok">${App.icon('check')}</span>
                <p>Все возрастные пары проверены! Можно переходить к правилам сортировки.</p>
              </div>

              <div id="ppl-bridge-card" class="ppl-bridge-grid hidden">
                <div class="ppl-bridge-side">
                  <div class="ppl-bridge-side-head">
                    <div class="grow">
                      <h3 id="ppl-bridge-a-title">Профиль A</h3>
                      <span class="tiny num" id="ppl-bridge-a-years"></span>
                    </div>
                    <button type="button" class="small ghost" id="ppl-bridge-a-insp" data-action="ppl-open-inspector">Все лица</button>
                  </div>
                  <div class="ppl-bridge-crops" id="ppl-bridge-a-crops"></div>
                </div>

                <div class="ppl-bridge-center">
                  <span class="ppl-bridge-score num" id="ppl-bridge-score"></span>
                  <p class="ppl-bridge-reason" id="ppl-bridge-reason"></p>
                  <div class="ppl-bridge-family hidden" id="ppl-bridge-family"></div>
                  <div class="ppl-bridge-inputs">
                    <input type="text" id="ppl-bridge-name" aria-label="Общее имя" placeholder="Общее имя (необязательно)">
                    <input type="number" id="ppl-bridge-birth" aria-label="Год рождения" min="1850" max="2100" placeholder="Год рождения (для возраста)">
                  </div>
                  <div class="ppl-bridge-actions">
                    <button type="button" class="primary" id="ppl-bridge-yes-btn" data-action="ppl-bridge-yes">${App.icon('check')}Да, это один человек</button>
                    <button type="button" class="danger" id="ppl-bridge-no-btn" data-action="ppl-bridge-no">${App.icon('x')}Нет, разные люди</button>
                    <button type="button" class="ghost small" id="ppl-bridge-skip-btn" data-action="ppl-bridge-skip">Пропустить ${App.icon('arrow')}</button>
                  </div>
                </div>

                <div class="ppl-bridge-side">
                  <div class="ppl-bridge-side-head">
                    <div class="grow">
                      <h3 id="ppl-bridge-b-title">Профиль B</h3>
                      <span class="tiny num" id="ppl-bridge-b-years"></span>
                    </div>
                    <button type="button" class="small ghost" id="ppl-bridge-b-insp" data-action="ppl-open-inspector">Все лица</button>
                  </div>
                  <div class="ppl-bridge-crops" id="ppl-bridge-b-crops"></div>
                </div>
              </div>
            </div>
          </div>
        </section>`;
  };

  P.modalsMarkup = function modalsMarkup() {
    return `<!-- Модальное окно Инспектора кластера (Outlier-First) -->
        <div id="ppl-inspector-modal" class="ppl-modal hidden" role="dialog" aria-modal="true" aria-labelledby="ppl-insp-title">
          <div class="ppl-modal-backdrop" data-action="ppl-close-inspector"></div>
          <div class="ppl-modal-box">
            <div class="ppl-modal-head">
              <div class="grow">
                <h2 id="ppl-insp-title">Профиль</h2>
                <p class="tiny" id="ppl-insp-sub"></p>
                <div class="ppl-proto-pills" id="ppl-insp-protos"></div>
              </div>
              <button type="button" class="small" data-action="ppl-close-inspector" aria-label="Закрыть">${App.icon('x')}</button>
            </div>
            <div class="ppl-insp-toolbar">
              <span class="tiny" id="ppl-insp-sel-count">Выберите лица для выноса</span>
              <span class="spacer"></span>
              <input type="text" id="ppl-insp-split-name" class="ppl-split-input" aria-label="Новое имя профиля" placeholder="Новое имя (опционально)">
              <button type="button" class="primary small" id="ppl-insp-split-btn" data-action="ppl-insp-split" disabled>Вынести в нового человека</button>
              <button type="button" class="small" id="ppl-insp-clear-btn" data-action="ppl-insp-clear" disabled>Снять выбор</button>
            </div>
            <div class="ppl-modal-body">
              <p class="tiny" style="margin-bottom:12px">Сначала показаны лица с наименьшим сходством — так быстрее заметить и вынести чужие лица. Нажмите на фото, чтобы открыть полный кадр.</p>
              <div id="ppl-insp-grid" class="ppl-face-grid"></div>
            </div>
          </div>
        </div>

        <!-- Lightbox полного кадра -->
        <div id="ppl-lightbox" class="ppl-lightbox hidden" role="dialog" aria-modal="true" aria-label="Просмотр фото">
          <div class="ppl-modal-backdrop" data-action="ppl-close-lightbox"></div>
          <div class="ppl-lightbox-box">
            <img id="ppl-lightbox-img" class="ppl-lightbox-img" alt="">
            <div class="row" style="justify-content:space-between;width:100%">
              <span class="tiny" id="ppl-lightbox-caption"></span>
              <button type="button" class="small" data-action="ppl-close-lightbox">${App.icon('x')}Закрыть</button>
            </div>
          </div>
        </div>`;
  };

  // ── Загрузка людей и Age-Bridge ──

  // Пару узнаём по номерам профилей: после обновления списка её место в очереди может быть другим
  const pairKey = (c) => (c ? `${Number(c.person_a_id)}:${Number(c.person_b_id)}` : '');

  P.refreshStudio = App.coalesce(async () => {
    const [pRes, bRes] = await Promise.all([
      App.api.get('/api/people/persons?include_ignored=true'),
      App.api.get('/api/people/age-bridges?top_k=25'),
    ]);
    s.personsError = pRes.ok ? '' : pRes.error || 'ошибка';
    if (!pRes.ok) {
      App.toast(pRes.error || 'Не удалось загрузить список людей', 'err');
    } else if (pRes.data) {
      s.persons = Array.isArray(pRes.data.items) ? pRes.data.items : [];
      const validIds = new Set(s.persons.map((p) => Number(p.id)));
      for (const pid of [...s.cardDrafts.keys()]) if (!validIds.has(pid)) s.cardDrafts.delete(pid);
      for (const sid of Array.from(s.selectedPersonIds)) {
        if (!validIds.has(sid)) s.selectedPersonIds.delete(sid);
      }
    }
    if (!bRes.ok) {
      App.toast(bRes.error || 'Не удалось загрузить очередь возрастных совпадений', 'err');
    } else if (bRes.data) {
      const current = pairKey(s.ageBridges[s.bridgeIndex]);
      s.ageBridges = Array.isArray(bRes.data.items) ? bRes.data.items : [];
      // Список обновился сам — на экране остаётся та же пара, а не та, что встала на её место
      const keys = s.ageBridges.map(pairKey);
      if (keys.includes(current)) s.bridgeIndex = keys.indexOf(current);
      else if (s.bridgeIndex >= keys.length) s.bridgeIndex = 0;
      for (const key of [...s.bridgeDrafts.keys()]) if (!keys.includes(key)) s.bridgeDrafts.delete(key);
    }
    P.paintStudioCounts();
    P.renderStudioContent();
    P.paintStepBadges();
  });

  P.paintStudioCounts = function paintStudioCounts() {
    const activePersons = s.persons.filter((p) => !p.is_ignored);
    const ignoredPersons = s.persons.filter((p) => !!p.is_ignored);
    const bridgeCount = Math.max(
      Number((s.statusData && s.statusData.age_bridge_count) || 0),
      s.ageBridges.length
    );
    const cAll = byId('ppl-subtab-all-cnt');
    const cBr = byId('ppl-subtab-bridges-cnt');
    const cIgn = byId('ppl-subtab-ignored-cnt');
    if (cAll) App.text(cAll, fmt.num(activePersons.length));
    if (cBr) App.text(cBr, fmt.num(bridgeCount));
    if (cIgn) App.text(cIgn, fmt.num(ignoredPersons.length));
  };

  // ── Стена лиц (Face Wall) ──

  P.updateMergeBar = function updateMergeBar() {
    const bar = byId('ppl-merge-bar');
    const cnt = byId('ppl-merge-count');
    if (!bar || !cnt) return;
    const n = s.selectedPersonIds.size;
    bar.classList.toggle('hidden', n < 2);
    App.text(cnt, `Выбрано профилей: ${fmt.num(n)}`);
  };

  P.filteredPersons = function filteredPersons() {
    const q = s.studioSearch.trim().toLowerCase();
    return s.persons.filter((p) => {
      if (s.studioSubtab === 'ignored') {
        if (!p.is_ignored) return false;
      } else {
        if (p.is_ignored) return false;
        if (s.studioFilter === 'named' && !p.is_named) return false;
        if (s.studioFilter === 'unnamed' && p.is_named) return false;
      }
      if (q) {
        const hay = `${p.name || ''} #${p.id} ${p.birth_year || ''}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  };

  const WALL_PAGE = 200;
  s.wallLimit = WALL_PAGE;
  App.action('ppl-wall-more', () => { s.wallLimit += WALL_PAGE; P.renderFaceWall(); });

  P.renderFaceWall = function renderFaceWall() {
    const grid = byId('ppl-wall-grid');
    const emptyEl = byId('ppl-wall-empty');
    if (!grid || !emptyEl) return;

    const list = P.filteredPersons();
    // Стена рисуется заново после каждого действия: курсор возвращаем туда, где он был
    const was = document.activeElement;
    const wasCard = was && grid.contains(was) ? was.closest('.ppl-card') : null;
    const focusKey = wasCard ? { pid: wasCard.dataset.personId, cls: was.classList[0], action: was.dataset.action } : null;
    grid.replaceChildren();
    P.updateMergeBar();

    if (!list.length) {
      emptyEl.classList.remove('hidden');
      const msg =
        s.studioSubtab === 'ignored'
          ? 'Скрытых профилей (прохожих) пока нет.'
          : s.persons.length === 0 && s.personsError
            ? `Не получилось загрузить список людей: ${s.personsError}. Нажмите «Обновить».`
          : s.persons.length === 0
            ? 'Профилей пока нет — запустите поиск лиц на шаге 1.'
            : 'По текущему фильтру никого не найдено.';
      App.text(byId('ppl-wall-empty-text'), msg);
      return;
    }
    emptyEl.classList.add('hidden');

    const frag = document.createDocumentFragment();
    // Тысячи карточек рисуются секундами при каждом действии — показываем частями
    const shown = list.slice(0, s.wallLimit);
    for (const p of shown) {
      const pid = Number(p.id);
      const isSelected = s.selectedPersonIds.has(pid);

      const card = document.createElement('article');
      card.className = `ppl-card${isSelected ? ' selected' : ''}${p.is_ignored ? ' ignored' : ''}`;
      card.dataset.personId = String(pid);

      const media = document.createElement('div');
      media.className = 'ppl-card-media';
      media.appendChild(P.makeCropImage(p.cover_face_id, P.personDisplayName(p), 'ppl-card-crop'));

      const check = document.createElement('input');
      check.type = 'checkbox';
      check.className = 'cbx ppl-card-check';
      check.checked = isSelected;
      check.dataset.action = 'ppl-toggle-select';
      check.dataset.personId = String(pid);
      check.title = 'Выбрать для объединения';
      check.setAttribute('aria-label', `Выбрать ${P.personDisplayName(p)}`);
      media.appendChild(check);

      const spanTxt = P.formatYearSpan(p.min_year, p.max_year);
      if (spanTxt) {
        const yr = document.createElement('span');
        yr.className = 'ppl-year-badge num';
        yr.textContent = spanTxt;
        media.appendChild(yr);
      }
      card.appendChild(media);

      const body = document.createElement('div');
      body.className = 'ppl-card-body';

      const meta = document.createElement('div');
      meta.className = 'ppl-card-meta';
      const mc = Number(p.media_count || 0);
      const fc = Number(p.face_count || 0);
      const metaText = document.createElement('span');
      metaText.className = 'tiny num';
      metaText.textContent = `${fmt.num(mc)} ${fmt.plural(mc, 'фото', 'фото', 'фото')} · ${fmt.num(fc)} ${fmt.plural(fc, 'лицо', 'лица', 'лиц')}`;
      meta.appendChild(metaText);

      if (p.is_ignored) {
        const badge = document.createElement('span');
        badge.className = 'badge plain';
        badge.textContent = 'Скрыт';
        meta.appendChild(badge);
      } else if (p.is_named) {
        const badge = document.createElement('span');
        badge.className = 'badge ok plain';
        badge.textContent = 'Назван';
        meta.appendChild(badge);
      }
      body.appendChild(meta);

      const form = document.createElement('div');
      form.className = 'ppl-card-form';

      const nameInput = document.createElement('input');
      nameInput.type = 'text';
      nameInput.className = 'ppl-name-input';
      nameInput.placeholder = 'Имя, напр. Маша';
      const draft = s.cardDrafts.get(pid) || {};
      nameInput.value = draft.name != null ? draft.name : p.name || '';
      nameInput.setAttribute('aria-label', 'Имя человека');

      const birthInput = document.createElement('input');
      birthInput.type = 'number';
      birthInput.className = 'ppl-birth-input';
      birthInput.placeholder = 'Год р.';
      birthInput.min = '1850';
      birthInput.max = '2100';
      birthInput.value = draft.birth != null ? draft.birth : p.birth_year != null ? String(p.birth_year) : '';
      birthInput.title = 'Год рождения (для папок с возрастом ребёнка)';
      birthInput.setAttribute('aria-label', 'Год рождения');

      const saveBtn = document.createElement('button');
      saveBtn.type = 'button';
      saveBtn.className = 'small primary';
      saveBtn.dataset.action = 'ppl-save-person';
      saveBtn.dataset.personId = String(pid);
      saveBtn.title = 'Сохранить имя и год рождения';
      saveBtn.setAttribute('aria-label', 'Сохранить имя и год рождения');
      saveBtn.innerHTML = App.icon('check');

      form.append(nameInput, birthInput, saveBtn);
      body.appendChild(form);

      const actions = document.createElement('div');
      actions.className = 'ppl-card-actions';

      const inspBtn = document.createElement('button');
      inspBtn.type = 'button';
      inspBtn.className = 'small';
      inspBtn.dataset.action = 'ppl-open-inspector';
      inspBtn.dataset.personId = String(pid);
      inspBtn.innerHTML = `${App.icon('search')}Все лица`;

      const ignBtn = document.createElement('button');
      ignBtn.type = 'button';
      ignBtn.className = 'small ghost';
      ignBtn.dataset.action = 'ppl-toggle-ignore';
      ignBtn.dataset.personId = String(pid);
      ignBtn.dataset.ignored = p.is_ignored ? '1' : '0';
      ignBtn.textContent = p.is_ignored ? 'Вернуть' : 'Скрыть';

      actions.append(inspBtn, ignBtn);
      body.appendChild(actions);

      card.appendChild(body);
      frag.appendChild(card);
    }

    if (list.length > shown.length) {
      const more = document.createElement('button');
      more.type = 'button';
      more.className = 'ghost';
      more.dataset.action = 'ppl-wall-more';
      more.textContent = `Показать ещё ${fmt.num(Math.min(WALL_PAGE, list.length - shown.length))} из ${fmt.num(list.length - shown.length)}`;
      frag.appendChild(more);
    }
    grid.appendChild(frag);
    if (focusKey) {
      const card = grid.querySelector(`.ppl-card[data-person-id="${focusKey.pid}"]`);
      const el = card && card.querySelector(focusKey.action ? `[data-action="${focusKey.action}"]` : `.${focusKey.cls}`);
      if (el) el.focus();
    }
  };

  // ── Очередь взросления детей (Age-Bridge) ──

  P.renderAgeBridges = function renderAgeBridges() {
    const emptyEl = byId('ppl-bridge-empty');
    const cardEl = byId('ppl-bridge-card');
    const counterEl = byId('ppl-bridge-counter');
    if (!emptyEl || !cardEl || !counterEl) return;

    if (!s.ageBridges.length) {
      emptyEl.classList.remove('hidden');
      cardEl.classList.add('hidden');
      App.text(counterEl, 'Кандидатов нет');
      return;
    }

    if (s.bridgeIndex >= s.ageBridges.length || s.bridgeIndex < 0) s.bridgeIndex = 0;
    const cand = s.ageBridges[s.bridgeIndex];
    emptyEl.classList.add('hidden');
    cardEl.classList.remove('hidden');
    App.text(counterEl, `Пара ${s.bridgeIndex + 1} из ${s.ageBridges.length}`);

    const personMap = new Map(s.persons.map((p) => [Number(p.id), p]));
    const pA = personMap.get(Number(cand.person_a_id));
    const pB = personMap.get(Number(cand.person_b_id));

    const fillSide = (prefix, pid, rawName, yearSpan, sampleFaces) => {
      const titleEl = byId(`ppl-bridge-${prefix}-title`);
      const yearsEl = byId(`ppl-bridge-${prefix}-years`);
      const inspBtn = byId(`ppl-bridge-${prefix}-insp`);
      const cropsEl = byId(`ppl-bridge-${prefix}-crops`);
      const cleanName = String(rawName || '').trim() || `Профиль #${pid}`;
      if (titleEl) App.text(titleEl, cleanName);
      const yTxt = Array.isArray(yearSpan) ? P.formatYearSpan(yearSpan[0], yearSpan[1]) : '';
      if (yearsEl) App.text(yearsEl, yTxt || 'Годы не указаны');
      if (inspBtn) inspBtn.dataset.personId = String(pid);

      if (cropsEl) {
        cropsEl.replaceChildren();
        const faces = Array.isArray(sampleFaces) ? sampleFaces.slice(0, 4) : [];
        if (!faces.length && (prefix === 'a' ? pA : pB) && (prefix === 'a' ? pA : pB).cover_face_id) {
          faces.push((prefix === 'a' ? pA : pB).cover_face_id);
        }
        for (const fid of faces) {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'ppl-bridge-crop-btn';
          btn.dataset.action = 'ppl-open-inspector';
          btn.dataset.personId = String(pid);
          btn.title = `Открыть все лица: ${cleanName}`;
          btn.appendChild(P.makeCropImage(fid, cleanName, 'ppl-card-crop'));
          cropsEl.appendChild(btn);
        }
        if (!faces.length) {
          const emptyCrop = document.createElement('div');
          emptyCrop.className = 'ppl-crop-fallback';
          emptyCrop.innerHTML = App.icon('users');
          cropsEl.appendChild(emptyCrop);
        }
      }
    };

    fillSide('a', cand.person_a_id, cand.name_a, cand.year_span_a, cand.sample_faces_a);
    fillSide('b', cand.person_b_id, cand.name_b, cand.year_span_b, cand.sample_faces_b);

    const scorePct = Math.round(Number(cand.score || 0) * 100);
    const bndPct = Math.round(Number(cand.boundary_sim || 0) * 100);
    App.text(byId('ppl-bridge-score'), `Сходство ${scorePct}% (погранично ${bndPct}%)`);
    App.text(byId('ppl-bridge-reason'), cand.reason_ru || 'Похожие черты лица в соседние годы.');

    const famBox = byId('ppl-bridge-family');
    famBox.replaceChildren();
    const sharedNames = Array.isArray(cand.shared_family_names) ? cand.shared_family_names : [];
    if (sharedNames.length) {
      famBox.classList.remove('hidden');
      const lbl = document.createElement('span');
      lbl.className = 'tiny';
      lbl.textContent = 'На общих фото с:';
      famBox.appendChild(lbl);
      for (const fn of sharedNames) {
        const pill = document.createElement('span');
        pill.className = 'badge plain violet';
        pill.textContent = String(fn);
        famBox.appendChild(pill);
      }
    } else {
      famBox.classList.add('hidden');
    }

    const suggestedName =
      String(cand.name_a || '').trim() ||
      String(cand.name_b || '').trim() ||
      (pA && pA.name) ||
      (pB && pB.name) ||
      '';
    const suggestedBirth =
      (pA && pA.birth_year != null ? pA.birth_year : null) ??
      (pB && pB.birth_year != null ? pB.birth_year : null);

    const nameInput = byId('ppl-bridge-name');
    const birthInput = byId('ppl-bridge-birth');
    const draft = s.bridgeDrafts.get(pairKey(cand)) || {};
    if (nameInput) nameInput.value = draft.name != null ? draft.name : suggestedName;
    if (birthInput) birthInput.value = draft.birth != null ? draft.birth : suggestedBirth != null ? String(suggestedBirth) : '';

    const skipBtn = byId('ppl-bridge-skip-btn');
    if (skipBtn) skipBtn.classList.toggle('hidden', s.ageBridges.length <= 1);
  };

  P.renderStudioContent = function renderStudioContent() {
    if (s.studioSubtab === 'bridges') {
      P.renderAgeBridges();
    } else {
      P.renderFaceWall();
    }
  };

  // ── Модальное окно Инспектора кластера (Outlier-First) и Lightbox ──

  P.openInspector = async function openInspector(personId, keep = false) {
    const pid = Number(personId);
    if (!pid) return;
    s.inspectorPersonId = pid;
    if (!keep) s.inspectorSelectedFaceIds.clear();
    const reqId = ++s.inspectorReqId;

    const modal = byId('ppl-inspector-modal');
    const wasHidden = modal.classList.contains('hidden');
    modal.classList.remove('hidden');
    App.text(byId('ppl-insp-title'), `Профиль #${pid}`);
    App.text(byId('ppl-insp-sub'), 'Загрузка лиц…');
    byId('ppl-insp-protos').replaceChildren();
    byId('ppl-insp-grid').replaceChildren();
    const splitNameInput = byId('ppl-insp-split-name');
    if (splitNameInput && !keep) splitNameInput.value = '';
    P.updateInspectorSelectionUI();

    if (wasHidden && !inspectorTrap && App.trapFocus) {
      inspectorTrap = App.trapFocus(modal, P.closeInspector);
    }

    const res = await App.api.get(`/api/people/persons/${encodeURIComponent(String(pid))}/faces`);
    if (reqId !== s.inspectorReqId) return;

    if (!res.ok || !res.data) {
      App.toast((res && res.error) || 'Не удалось загрузить лица профиля', 'err');
      P.closeInspector();
      return;
    }

    const person = res.data.person || { id: pid };
    s.inspectorFaces = Array.isArray(res.data.items) ? res.data.items : [];

    const titleText = P.personDisplayName(person);
    App.text(byId('ppl-insp-title'), titleText);
    const subParts = [];
    if (person.birth_year) subParts.push(`год рождения ${person.birth_year}`);
    subParts.push(
      `${fmt.num(s.inspectorFaces.length)} ${fmt.plural(s.inspectorFaces.length, 'лицо', 'лица', 'лиц')}`
    );
    const ySpan = P.formatYearSpan(person.min_year, person.max_year);
    if (ySpan) subParts.push(ySpan);
    App.text(byId('ppl-insp-sub'), subParts.join(' · '));

    const protosBox = byId('ppl-insp-protos');
    protosBox.replaceChildren();
    const protos = Array.isArray(person.prototypes) ? person.prototypes : [];
    if (protos.length) {
      for (const pr of protos) {
        const pill = document.createElement('span');
        pill.className = 'ppl-proto-pill num';
        const yb = Number(pr.year_bucket || 0);
        const fc = Number(pr.face_count || 0);
        pill.textContent = yb > 0 ? `${yb} (${fc})` : `Без даты (${fc})`;
        if (pr.mean_est_age != null && Number.isFinite(Number(pr.mean_est_age))) {
          pill.title = `Оценочный возраст: ~${Math.round(Number(pr.mean_est_age))} лет`;
        }
        protosBox.appendChild(pill);
      }
    }

    P.renderInspectorGrid();
  };

  P.renderInspectorGrid = function renderInspectorGrid() {
    const grid = byId('ppl-insp-grid');
    if (!grid) return;
    grid.replaceChildren();
    P.updateInspectorSelectionUI();

    if (!s.inspectorFaces.length) {
      const p = document.createElement('p');
      p.className = 'muted';
      p.textContent = 'В этом профиле нет активных лиц.';
      grid.appendChild(p);
      return;
    }

    const frag = document.createDocumentFragment();
    for (const f of s.inspectorFaces) {
      const fid = Number(f.id);
      const mid = Number(f.media_id);
      const isSel = s.inspectorSelectedFaceIds.has(fid);

      const tile = document.createElement('div');
      tile.className = `ppl-face-tile${isSel ? ' selected' : ''}`;
      tile.dataset.faceId = String(fid);

      const media = document.createElement('div');
      media.className = 'ppl-face-media';

      const thumbBtn = document.createElement('button');
      thumbBtn.type = 'button';
      thumbBtn.className = 'ppl-face-thumb-btn';
      thumbBtn.dataset.action = 'ppl-open-lightbox';
      thumbBtn.dataset.mediaId = String(mid);
      const caption = `${f.rel_path || `Медиа #${mid}`}${f.year ? ` (${f.year})` : ''}`;
      thumbBtn.dataset.caption = caption;
      thumbBtn.title = 'Открыть фото целиком';
      thumbBtn.appendChild(P.makeCropImage(fid, caption, 'ppl-card-crop'));
      media.appendChild(thumbBtn);

      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = 'cbx ppl-card-check';
      cb.checked = isSel;
      cb.dataset.action = 'ppl-insp-toggle-face';
      cb.dataset.faceId = String(fid);
      cb.title = 'Выбрать лицо для выноса';
      cb.setAttribute('aria-label', 'Выбрать лицо для выноса');
      media.appendChild(cb);

      const sim = Number(f.proto_similarity);
      if (Number.isFinite(sim)) {
        const simBadge = document.createElement('span');
        const simCls = sim < 0.35 ? 'err' : sim < 0.5 ? 'warn' : 'ok';
        simBadge.className = `ppl-sim-badge ${simCls} num`;
        simBadge.textContent = `${Math.round(sim * 100)}%`;
        simBadge.title = 'Сходство с возрастным прототипом профиля';
        media.appendChild(simBadge);
      }

      tile.appendChild(media);

      const foot = document.createElement('div');
      foot.className = 'ppl-face-foot';

      const info = document.createElement('span');
      info.className = 'tiny num';
      const kindLbl = f.media_kind === 'video' ? 'Видео' : 'Фото';
      info.textContent = `${f.year || '—'} · ${kindLbl}`;

      const rejBtn = document.createElement('button');
      rejBtn.type = 'button';
      rejBtn.className = 'ppl-reject-btn';
      rejBtn.dataset.action = 'ppl-reject-face';
      rejBtn.dataset.faceId = String(fid);
      rejBtn.textContent = 'Не лицо';
      rejBtn.title = 'Пометить как ложное срабатывание';

      foot.append(info, rejBtn);
      tile.appendChild(foot);
      frag.appendChild(tile);
    }

    grid.appendChild(frag);
  };

  P.updateInspectorSelectionUI = function updateInspectorSelectionUI() {
    const n = s.inspectorSelectedFaceIds.size;
    const cnt = byId('ppl-insp-sel-count');
    const splitBtn = byId('ppl-insp-split-btn');
    const clearBtn = byId('ppl-insp-clear-btn');
    if (cnt) App.text(cnt, n > 0 ? `Выбрано: ${fmt.num(n)}` : 'Выберите лица для выноса');
    if (splitBtn) splitBtn.disabled = n === 0;
    if (clearBtn) clearBtn.disabled = n === 0;
  };

  P.closeInspector = function closeInspector() {
    P.closeLightbox();
    s.inspectorReqId += 1;
    s.inspectorPersonId = null;
    s.inspectorFaces = [];
    s.inspectorSelectedFaceIds.clear();
    if (inspectorTrap) {
      const release = inspectorTrap;
      inspectorTrap = null;
      release();
    }
    const modal = byId('ppl-inspector-modal');
    if (modal) modal.classList.add('hidden');
  };

  P.openLightbox = function openLightbox(mediaId, caption) {
    const mid = Number(mediaId);
    if (!mid) return;
    const lb = byId('ppl-lightbox');
    const img = byId('ppl-lightbox-img');
    const cap = byId('ppl-lightbox-caption');
    if (!lb || !img) return;
    const wasHidden = lb.classList.contains('hidden');
    img.src = `/api/people/media/${encodeURIComponent(String(mid))}/thumb`;
    img.alt = caption || '';
    if (cap) App.text(cap, caption || `Медиа #${mid}`);
    lb.classList.remove('hidden');
    if (wasHidden && !lightboxTrap && App.trapFocus) {
      lightboxTrap = App.trapFocus(lb, P.closeLightbox);
    }
  };

  P.closeLightbox = function closeLightbox() {
    if (lightboxTrap) {
      const release = lightboxTrap;
      lightboxTrap = null;
      release();
    }
    const lb = byId('ppl-lightbox');
    const img = byId('ppl-lightbox-img');
    if (lb) lb.classList.add('hidden');
    if (img) img.removeAttribute('src');
  };

  // ── Операции API шага 2 ──

  P.savePersonCard = async function savePersonCard(pid, btn) {
    const card = byId('ppl-wall-grid') && byId('ppl-wall-grid').querySelector(`.ppl-card[data-person-id="${pid}"]`);
    if (!card) return;
    const nameEl = card.querySelector('.ppl-name-input');
    const birthEl = card.querySelector('.ppl-birth-input');
    const nameVal = nameEl ? nameEl.value.trim() : '';
    const parsedBirth = P.parseBirthYear(birthEl ? birthEl.value : '');
    if (parsedBirth.invalid) {
      App.toast('Укажите корректный год рождения (1850–2100) или оставьте пустым', 'err');
      return;
    }

    if (btn) btn.disabled = true;
    try {
      const payload = { name: nameVal, birth_year: parsedBirth.value };
      const res = await App.api.patch(`/api/people/persons/${encodeURIComponent(String(pid))}`, payload);
      if (!res.ok) {
        App.toast(res.error || 'Не удалось сохранить профиль', 'err');
        return;
      }
      if (res.data && res.data.merged_into) {
        App.toast(`Профиль объединён с «${nameVal || `#${res.data.merged_into}`}»`, 'ok');
      } else {
        App.toast('Профиль сохранён', 'ok');
      }
      const draft = s.cardDrafts.get(Number(pid));
      if (draft && (draft.name == null || draft.name.trim() === nameVal)) s.cardDrafts.delete(Number(pid));
      P.invalidatePlan();
      await Promise.all([P.refreshStudio(), P.refreshPeopleStatus(true)]);
    } finally {
      if (btn) btn.disabled = false;
      if (P.paintStatus) P.paintStatus();
    }
  };

  P.submitBridgeDecision = async function submitBridgeDecision(decision, btn) {
    if (!s.ageBridges.length) return;
    if (s.bridgeIndex >= s.ageBridges.length) s.bridgeIndex = 0;
    const cand = s.ageBridges[s.bridgeIndex];
    if (!cand) return;

    const nameVal = (byId('ppl-bridge-name') && byId('ppl-bridge-name').value.trim()) || '';
    const parsedBirth = P.parseBirthYear(byId('ppl-bridge-birth') ? byId('ppl-bridge-birth').value : '');
    if (decision === 'merge' && parsedBirth.invalid) {
      App.toast('Укажите корректный год рождения (1850–2100) или оставьте пустым', 'err');
      return;
    }

    const payload = {
      person_a_id: Number(cand.person_a_id),
      person_b_id: Number(cand.person_b_id),
      decision,
    };
    if (decision === 'merge') {
      payload.merged_name = nameVal || null;
      if (!parsedBirth.empty) {
        payload.birth_year = parsedBirth.value;
      }
    }

    const yesBtn = byId('ppl-bridge-yes-btn');
    const noBtn = byId('ppl-bridge-no-btn');
    if (yesBtn) yesBtn.disabled = true;
    if (noBtn) noBtn.disabled = true;
    if (btn) btn.disabled = true;

    try {
      const res = await App.api.post('/api/people/age-bridges/decision', payload);
      if (!res.ok) {
        if (decision === 'merge' && P.isCannotLinkError(res)) {
          const forceYes = await App.confirm({
            title: 'Объединить профили принудительно?',
            text: 'Эти профили встречались на одном кадре или были ранее разделены вручную. Объединить их всё равно?',
            ok: 'Да, объединить',
            danger: true,
          });
          if (forceYes) {
            const mRes = await App.api.post('/api/people/persons/merge', {
              target_person_id: Number(cand.person_a_id),
              source_person_id: Number(cand.person_b_id),
              force: true,
            });
            if (!mRes.ok) {
              App.toast(mRes.error || 'Не удалось объединить профили', 'err');
              return;
            }
            if (nameVal || !parsedBirth.empty) {
              const patchBody = {};
              if (nameVal) patchBody.name = nameVal;
              if (!parsedBirth.empty) patchBody.birth_year = parsedBirth.value;
              const pRes = await App.api.patch(
                `/api/people/persons/${encodeURIComponent(String(cand.person_a_id))}`,
                patchBody
              );
              if (!pRes.ok) {
                App.toast(
                  `Профили объединены, но имя/год рождения не сохранены: ${pRes.error || 'ошибка'}`,
                  'warn'
                );
              } else {
                App.toast('Профили объединены принудительно', 'ok');
              }
            } else {
              App.toast('Профили объединены принудительно', 'ok');
            }
          } else {
            return;
          }
        } else {
          App.toast(res.error || 'Не удалось применить решение', 'err');
          return;
        }
      } else {
        App.toast(decision === 'merge' ? 'Профили объединены' : 'Помечены как разные люди', 'ok');
      }
      P.invalidatePlan();
    } finally {
      try {
        await Promise.all([P.refreshStudio(), P.refreshPeopleStatus(true)]);
      } finally {
        if (yesBtn) yesBtn.disabled = false;
        if (noBtn) noBtn.disabled = false;
        if (btn) btn.disabled = false;
      }
    }
  };

  P.performUndo = async function performUndo(btn) {
    if (btn) btn.disabled = true;
    try {
      const res = await App.api.post('/api/people/studio/undo', {});
      if (!res.ok) {
        App.toast(res.error || 'Не удалось отменить действие', 'err');
        return;
      }
      const undone = res.data && res.data.undone;
      if (undone) {
        App.toast(`Отменено: ${undone.description || 'последнее действие'}`, 'ok');
      } else {
        App.toast('Нет действий для отмены', 'info');
      }
      P.invalidatePlan();
      await Promise.all([P.refreshStudio(), P.refreshPeopleStatus(true)]);
      if (s.inspectorPersonId != null) {
        const stillExists = s.persons.some((p) => Number(p.id) === Number(s.inspectorPersonId));
        if (stillExists) {
          P.openInspector(s.inspectorPersonId);
        } else {
          P.closeInspector();
        }
      }
    } finally {
      if (btn) btn.disabled = false;
      if (P.paintStatus) P.paintStatus();
    }
  };

  s.cardDrafts = new Map();
  s.bridgeDrafts = new Map();
  let studioSearchTimer = null;
  P.cancelStudioSearch = function cancelStudioSearch() {
    clearTimeout(studioSearchTimer);
    studioSearchTimer = null;
  };

  P.bindStudio = function bindStudio() {
    const searchEl = byId('ppl-search');
    if (searchEl) {
      searchEl.addEventListener('input', (ev) => {
        const val = ev.target.value || '';
        clearTimeout(studioSearchTimer);
        studioSearchTimer = setTimeout(() => {
          studioSearchTimer = null;
          s.studioSearch = val;
          P.renderFaceWall();
        }, 180);
      });
      searchEl.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') {
          P.cancelStudioSearch();
          s.studioSearch = ev.target.value || '';
          P.renderFaceWall();
        }
      });
    }
    const wall = byId('ppl-wall-grid');
    if (wall) {
      // Набранное, но ещё не сохранённое: живёт, пока имя не сохранили или профиль не исчез
      wall.addEventListener('input', (ev) => {
        const card = ev.target.closest('.ppl-card');
        const field = ev.target.classList.contains('ppl-name-input') ? 'name'
          : ev.target.classList.contains('ppl-birth-input') ? 'birth' : '';
        if (!card || !field) return;
        const pid = Number(card.dataset.personId);
        s.cardDrafts.set(pid, { ...s.cardDrafts.get(pid), [field]: ev.target.value });
      });
    }
    // То же для пары «один человек?»: набранное живёт, пока пара в очереди
    for (const [id, field] of [['ppl-bridge-name', 'name'], ['ppl-bridge-birth', 'birth']]) {
      const input = byId(id);
      if (input) {
        input.addEventListener('input', () => {
          const key = pairKey(s.ageBridges[s.bridgeIndex]);
          if (key) s.bridgeDrafts.set(key, { ...s.bridgeDrafts.get(key), [field]: input.value });
        });
      }
    }
    const filterEl = byId('ppl-filter');
    if (filterEl) {
      filterEl.addEventListener('change', (ev) => {
        s.studioFilter = ev.target.value || 'all';
        P.renderFaceWall();
      });
    }
  };

  // ── Действия шага 2 ──

  App.action('ppl-undo', (btn) => P.performUndo(btn));

  App.action('ppl-studio-refresh', async () => {
    await Promise.all([P.refreshStudio(), P.refreshPeopleStatus(true)]);
  });

  App.action('ppl-toggle-select', (el) => {
    const pid = Number(el.dataset.personId);
    if (!pid) return;
    if (el.checked) s.selectedPersonIds.add(pid);
    else s.selectedPersonIds.delete(pid);
    const card = el.closest('.ppl-card');
    if (card) card.classList.toggle('selected', el.checked);
    P.updateMergeBar();
  });

  App.action('ppl-clear-selection', () => {
    s.selectedPersonIds.clear();
    P.renderFaceWall();
  });

  App.action('ppl-merge-selected', async (btn) => {
    const ids = Array.from(s.selectedPersonIds);
    if (ids.length < 2) {
      App.toast('Выберите хотя бы два профиля для объединения', 'warn');
      return;
    }

    const byIdMap = new Map(s.persons.map((p) => [Number(p.id), p]));
    const picked = ids
      .map((id) => byIdMap.get(id))
      .filter(Boolean)
      .sort((a, b) => {
        if (Boolean(b.is_named) !== Boolean(a.is_named)) return b.is_named ? 1 : -1;
        return Number(b.face_count || 0) - Number(a.face_count || 0);
      });
    if (picked.length < 2) return;

    const target = picked[0];
    const sources = picked.slice(1);

    if (btn) btn.disabled = true;
    let mergedCount = 0;
    const failed = [];
    let reason = '';
    try {
      for (const src of sources) {
        let res = await App.api.post('/api/people/persons/merge', {
          target_person_id: Number(target.id),
          source_person_id: Number(src.id),
          force: false,
        });
        if (!res.ok && P.isCannotLinkError(res)) {
          const forceYes = await App.confirm({
            title: 'Объединить принудительно?',
            text: `Профили «${P.personDisplayName(target)}» и «${P.personDisplayName(src)}» встречались на одном кадре или ранее разделялись вручную. Объединить их всё равно?`,
            ok: 'Да, объединить',
            danger: true,
          });
          if (!forceYes) continue;
          res = await App.api.post('/api/people/persons/merge', {
            target_person_id: Number(target.id),
            source_person_id: Number(src.id),
            force: true,
          });
        }
        if (!res.ok) {
          failed.push(Number(src.id));
          reason = reason || res.error || 'программа не ответила';
        } else {
          mergedCount += 1;
        }
      }
      // Один итог на всё: отдельное сообщение об ошибке тут же закрывалось бы строкой «Объединено»
      const done = mergedCount > 0
        ? `Объединено профилей: ${fmt.num(mergedCount + 1)} в «${P.personDisplayName(target)}»` : '';
      if (failed.length) {
        App.toast(`${done ? `${done}. ` : ''}Не удалось объединить: ${fmt.num(failed.length)}. ${reason}`, 'err', 9000);
      } else if (done) {
        App.toast(done, 'ok');
      }
    } finally {
      if (btn) btn.disabled = false;
      // Неудавшиеся остаются выбранными вместе с главным профилем — можно сразу повторить
      s.selectedPersonIds = new Set(failed.length ? [Number(target.id), ...failed] : []);
      P.invalidatePlan();
      await Promise.all([P.refreshStudio(), P.refreshPeopleStatus(true)]);
    }
  });

  App.action('ppl-save-person', (btn) => {
    const pid = Number(btn.dataset.personId);
    if (pid) P.savePersonCard(pid, btn);
  });

  App.action('ppl-toggle-ignore', async (btn) => {
    const pid = Number(btn.dataset.personId);
    if (!pid) return;
    const currentlyIgnored = btn.dataset.ignored === '1';
    btn.disabled = true;
    try {
      const res = await App.api.patch(`/api/people/persons/${encodeURIComponent(String(pid))}`, {
        is_ignored: !currentlyIgnored,
      });
      if (!res.ok) {
        App.toast(res.error || 'Не удалось изменить статус профиля', 'err');
        return;
      }
      App.toast(currentlyIgnored ? 'Профиль возвращён в общий список' : 'Профиль скрыт (прохожий)', 'ok');
      s.selectedPersonIds.delete(pid);
      P.invalidatePlan();
      await Promise.all([P.refreshStudio(), P.refreshPeopleStatus(true)]);
    } finally {
      btn.disabled = false;
      if (P.updateInspectorSelectionUI) P.updateInspectorSelectionUI();
    }
  });

  App.action('ppl-open-inspector', (el) => {
    const pid = Number(el.dataset.personId);
    if (pid) P.openInspector(pid);
  });

  App.action('ppl-close-inspector', () => P.closeInspector());

  App.action('ppl-open-lightbox', (el) => {
    P.openLightbox(el.dataset.mediaId, el.dataset.caption || '');
  });

  App.action('ppl-close-lightbox', () => P.closeLightbox());

  App.action('ppl-insp-toggle-face', (el) => {
    const fid = Number(el.dataset.faceId);
    if (!fid) return;
    if (el.checked) s.inspectorSelectedFaceIds.add(fid);
    else s.inspectorSelectedFaceIds.delete(fid);
    const tile = el.closest('.ppl-face-tile');
    if (tile) tile.classList.toggle('selected', el.checked);
    P.updateInspectorSelectionUI();
  });

  App.action('ppl-insp-clear', () => {
    s.inspectorSelectedFaceIds.clear();
    P.renderInspectorGrid();
  });

  App.action('ppl-insp-split', async (btn) => {
    const faceIds = Array.from(s.inspectorSelectedFaceIds);
    if (!faceIds.length) return;
    const newName = (byId('ppl-insp-split-name') && byId('ppl-insp-split-name').value.trim()) || '';
    btn.disabled = true;
    try {
      const res = await App.api.post('/api/people/persons/split', {
        face_ids: faceIds,
        new_name: newName,
      });
      if (!res.ok) {
        App.toast(res.error || 'Не удалось вынести лица в новый профиль', 'err');
        return;
      }
      App.toast(`Вынесено лиц: ${fmt.num(faceIds.length)}`, 'ok');
      P.invalidatePlan();
      const pid = s.inspectorPersonId;
      await Promise.all([P.refreshStudio(), P.refreshPeopleStatus(true)]);
      if (pid != null) {
        const stillExists = s.persons.some((p) => Number(p.id) === Number(pid) && Number(p.face_count || 0) > 0);
        if (stillExists) {
          await P.openInspector(pid);
        } else {
          P.closeInspector();
        }
      }
    } finally {
      btn.disabled = false;
      if (P.updateInspectorSelectionUI) P.updateInspectorSelectionUI();
    }
  });

  App.action('ppl-reject-face', async (btn) => {
    const fid = Number(btn.dataset.faceId);
    if (!fid) return;
    btn.disabled = true;
    try {
      const res = await App.api.post(`/api/people/faces/${encodeURIComponent(String(fid))}/reject`, {
        rejected: true,
      });
      if (!res.ok) {
        App.toast(res.error || 'Не удалось отклонить лицо', 'err');
        return;
      }
      s.inspectorSelectedFaceIds.delete(fid);
      App.toast('Помечено как не лицо', 'ok');
      P.invalidatePlan();
      const pid = s.inspectorPersonId;
      await Promise.all([P.refreshStudio(), P.refreshPeopleStatus(true)]);
      if (pid != null) {
        const stillExists = s.persons.some((p) => Number(p.id) === Number(pid) && Number(p.face_count || 0) > 0);
        if (stillExists) {
          await P.openInspector(pid, true);
        } else {
          P.closeInspector();
        }
      }
    } finally {
      btn.disabled = false;
      if (P.updateInspectorSelectionUI) P.updateInspectorSelectionUI();
    }
  });

  App.action('ppl-bridge-yes', (btn) => P.submitBridgeDecision('merge', btn));
  App.action('ppl-bridge-no', (btn) => P.submitBridgeDecision('reject', btn));
  App.action('ppl-bridge-skip', () => {
    if (s.ageBridges.length > 1) {
      s.bridgeIndex = (s.bridgeIndex + 1) % s.ageBridges.length;
      P.renderAgeBridges();
    }
  });
})();
