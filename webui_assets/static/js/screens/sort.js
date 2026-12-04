/* Сортировка: сначала «Посмотреть, что получится» (сколько папок исчезнет, примеры переносов),
   потом «Разложить файлы» с подтверждением. Тексты честно говорят: папки, как на Диске, пропадут. */
(function () {
  'use strict';
  const App = window.App;
  const { esc, fmt, byId } = App;

  const SORT_PATH_KEY = 'yadisk-sort-path';
  let reportFor = null;     // путь, для которого есть отчёт
  let lastSummary = null;
  let lastResult = null;
  let clickedAt = 0;        // когда нажали кнопку — журнал более старой задачи не читаем
  let prevTaskStart = 0;    // started_at задачи, которая уже была до нажатия кнопки
  let userEditedPath = false;
  let lastStatus = null;
  let lastProgress = '';
  let pendingMove = false;
  let moveAborted = false;

  function normPath(p) {
    const raw = String(p || '').trim();
    if (!raw) return '';
    if (/^[a-zA-Z]:(?:[\\/]|$)/.test(raw) || raw.startsWith('\\\\')) {
      let s = raw.replace(/\//g, '\\').replace(/\\+$/, '');
      if (/^[a-zA-Z]:$/.test(s)) s += '\\';
      return s.toLowerCase();
    }
    const s = raw.replace(/\/+$/, '');
    return s || (raw.startsWith('/') ? '/' : '');
  }

  function samePath(a, b) {
    const na = normPath(a);
    return !!na && na === normPath(b);
  }

  function readSavedPath() {
    try { return typeof sessionStorage !== 'undefined' ? (sessionStorage.getItem(SORT_PATH_KEY) || '') : ''; }
    catch (e) { return ''; }
  }

  function savePath(p) {
    try { if (typeof sessionStorage !== 'undefined') sessionStorage.setItem(SORT_PATH_KEY, p || ''); }
    catch (e) { /* игнор в приватном режиме */ }
  }

  function parseSummaryLine(line, out) {
    if (!line || typeof line !== 'string') return;
    const s = line.indexOf('organize_summary | ');
    if (s !== -1) {
      try { out.summary = JSON.parse(line.slice(s + 19)); } catch (e) { /* пропускаем */ }
    }
  }

  function parseTask(task) {
    const out = { summary: null, result: null, progress: '' };
    if (!task) return out;
    parseSummaryLine(task.last_summary, out);
    for (const line of task.log_tail || []) {
      parseSummaryLine(line, out);
      const r = line.indexOf('organize_result | ');
      if (r !== -1) { try { out.result = JSON.parse(line.slice(r + 18)); } catch (e) { /* пропускаем */ } }
      const m = /progress:\s*(\d+)\/(\d+)/.exec(line);
      if (m) out.progress = `${m[1]} из ${m[2]}`;
      if (/Сканирую/.test(line)) out.progress = out.progress || 'смотрю файлы…';
    }
    return out;
  }

  // «Исчезнут 37 папок»
  const foldersText = (n) =>
    `${fmt.plural(n, 'Исчезнет', 'Исчезнут', 'Исчезнут')} ${fmt.num(n)} ${fmt.plural(n, 'папка', 'папки', 'папок')}`;

  function summaryHtml(sum) {
    const shelves = Object.entries(sum.shelves || {}).map(([name, v]) =>
      `<tr><td>${esc(name)}</td><td>${fmt.files(v.count)}</td><td>${fmt.bytes(v.bytes)}</td></tr>`).join('');
    const examples = (sum.examples || []).map((e) =>
      `<tr><td class="name">${esc(e.from)}</td><td class="name">${esc(e.to)}</td></tr>`).join('');
    const n = sum.folders || 0;
    return `<p>В папке <b>${fmt.files(sum.total)}</b> (${fmt.bytes(sum.total_bytes)}).
      Дубликатов: <b>${fmt.files(sum.duplicates)}</b>${sum.duplicates ? ` (${fmt.bytes(sum.duplicates_bytes)}) — они уедут в папку «_duplicates», а не удалятся` : ''}.</p>
      ${n ? `<p style="margin-top:8px"><b>${foldersText(n)}</b> — файлы из них переедут в папки по типам, а опустевшие папки программа удалит.</p>` : ''}
      ${examples ? `<div class="section-title" style="margin-top:18px">Например</div>
      <div class="table-wrap"><table class="list"><thead><tr><th>Сейчас</th><th>После сортировки</th></tr></thead><tbody>${examples}</tbody></table></div>` : ''}
      <div class="section-title" style="margin-top:18px">Куда что ляжет</div>
      <div class="table-wrap"><table class="list"><thead><tr><th>Папка</th><th>Файлов</th><th>Размер</th></tr></thead><tbody>${shelves}</tbody></table></div>`;
  }

  function syncControls() {
    const input = byId('sort-path');
    if (!input) return;
    const s = lastStatus || {};
    const task = (s.tasks || {}).organize;
    const busy = !!(task && task.running);
    const rescueOn = !!(s.pipeline && s.pipeline.running);
    const offline = !!App.state.offline;
    const curPath = (input.value || '').trim();
    const reportPath = (lastSummary && lastSummary.root) || reportFor;
    const pathMatches = !!(lastSummary && samePath(reportPath, curPath));
    byId('sort-report-btn').disabled = busy || offline;
    byId('sort-apply-btn').disabled = busy || offline || rescueOn || !lastSummary || !!lastResult || !pathMatches;
    byId('sort-stop-btn').classList.toggle('hidden', !busy);
    byId('sort-stop-btn').disabled = offline;
    const finished = task && task.finished_at ? ` (в ${fmt.hhmm(task.finished_at)})` : '';
    App.text(byId('sort-note'), busy ? `Идёт… ${lastProgress}`
      : rescueOn ? 'Разложить файлы можно после окончания скачивания — иначе программа скачает их заново.'
        : lastResult ? ''
          : lastSummary && !pathMatches ? 'Папка изменилась — нажмите «Посмотреть, что получится» ещё раз, чтобы проверить новую папку.'
            : lastSummary ? `Отчёт готов${finished} — можно нажимать «Разложить файлы» в любой момент.`
              : moveAborted ? 'Предыдущий перенос остановился или не завершился — нажмите «Посмотреть, что получится», чтобы обновить список.'
                : 'Сначала посмотрите, что получится, — так ничего не переместится случайно.');
  }

  App.screens.sort = {
    mount(el) {
      reportFor = null;
      lastSummary = null;
      lastResult = null;
      clickedAt = 0;
      prevTaskStart = 0;
      userEditedPath = false;
      lastStatus = null;
      lastProgress = '';
      pendingMove = false;
      moveAborted = false;
      el.innerHTML = `<div class="page-head"><h1>Сортировка</h1>
          <p>Файлы Диска уже лежат в тех же папках, что на Яндекс.Диске, — для этого ничего делать не нужно.
          Сортировка нужна, только если вы хотите собрать все файлы в общие папки по типам. Сначала программа
          покажет, что получится.</p></div>
        <div class="stack">
        <div class="card"><div class="card-head"><span class="icon-box">${App.icon('grid')}</span>
          <div class="grow"><h2>Разложить файлы по типам</h2></div></div>
          <p class="lead">Программа соберёт файлы из всех папок в общие папки «Фото», «Видео», «Документы», «Архивы»
          и другие — фото и видео ещё и по годам и месяцам. Одинаковые файлы уедут в папку «_duplicates».
          Папки «_превью», «_ссылки», «_заменённые» и служебные не трогаются.</p>
          <div class="banner safety" style="margin:14px 0 18px;box-shadow:none"><span class="b-icon">${App.icon('alert')}</span><div>
            <h3>Папки, как на Диске, исчезнут</h3>
            <p>Сейчас файлы лежат так же, как на Яндекс.Диске. После сортировки, например, «Отчёт.docx» из папки
            «Загрузки → Проект» окажется просто в папке «Документы», а картинка из той же папки — в папке «Фото».
            Опустевшие папки программа удалит. Сами файлы не удаляются, но вернуть всё как было автоматически нельзя.</p>
          </div></div>
          <label class="field"><span>Какую папку разложить</span>
            <input type="text" id="sort-path" spellcheck="false"></label>
          <div class="row" style="margin-top:6px">
            <button type="button" class="primary" data-action="sort-report" id="sort-report-btn">${App.icon('list')}Посмотреть, что получится</button>
            <button type="button" data-action="sort-apply" id="sort-apply-btn" disabled>${App.icon('grid')}Разложить файлы</button>
            <button type="button" class="hidden" data-action="sort-stop" id="sort-stop-btn">${App.icon('stop')}Остановить</button>
          </div>
          <p class="tiny" id="sort-note" style="margin-top:10px"></p></div>
        <div class="card hidden" id="sort-out-card"><h2 id="sort-out-title">Что получится</h2><div id="sort-out"></div></div>
      </div>`;
      const pathInp = byId('sort-path');
      const saved = readSavedPath();
      if (pathInp && saved) pathInp.value = saved;
      if (pathInp && typeof pathInp.addEventListener === 'function') {
        pathInp.addEventListener('input', () => {
          userEditedPath = true;
          syncControls();
        });
      }
    },
    update(s) {
      lastStatus = s;
      const input = byId('sort-path');
      const task = (s.tasks || {}).organize;
      const busy = !!(task && task.running);
      const taskStart = task && typeof task.started_at === 'number' ? task.started_at : 0;
      const startedMs = taskStart ? taskStart * 1000 : (task ? Date.now() - (task.elapsed || 0) * 1000 : 0);
      const fresh = task && !task.was_stopped && (taskStart && prevTaskStart ? taskStart > prevTaskStart
        : (!clickedAt || startedMs >= clickedAt - 3000));
      const parsed = fresh ? parseTask(task) : { summary: null, result: null, progress: '' };
      const stoppedParsed = task && task.was_stopped ? parseTask(task) : null;
      lastProgress = parsed.progress || '';
      if (parsed.result) {
        lastResult = parsed.result;
        pendingMove = false;
        moveAborted = false;
      } else if (!busy && (pendingMove || (stoppedParsed && stoppedParsed.summary && stoppedParsed.summary.action === 'move')
        || (parsed.summary && parsed.summary.action === 'move'))) {
        lastSummary = null;
        reportFor = null;
        pendingMove = false;
        moveAborted = true;
      }
      if (parsed.summary && parsed.summary.action !== 'move' && !parsed.result) {
        lastSummary = parsed.summary;
        moveAborted = false;
        if (parsed.summary.root) {
          reportFor = parsed.summary.root;
          if (!userEditedPath && document.activeElement !== input) input.value = parsed.summary.root;
        }
      }
      if (!input.value && document.activeElement !== input) {
        input.value = readSavedPath() || (s.config || {}).download_dir || '';
      }
      syncControls();
      const card = byId('sort-out-card');
      if (lastResult && !busy) {
        card.classList.remove('hidden');
        App.text(byId('sort-out-title'), 'Готово');
        const whisper = App.quietWhisper ? App.quietWhisper('Файлы разложены по папкам и датам.') : '';
        const cfgDir = (s.config || {}).download_dir || '';
        const sortedRoot = lastResult.root || reportFor || input.value.trim();
        const isDownloadDir = !sortedRoot || samePath(sortedRoot, cfgDir);
        const folderBtn = isDownloadDir
          ? `<button type="button" data-action="open-folder" data-which="download">${App.icon('folder')}Открыть папку</button>`
          : `<button type="button" data-action="copy-path" data-path="${esc(sortedRoot)}">${App.icon('copy')}Скопировать путь</button>`;
        App.html(byId('sort-out'), `<p>Перемещено: <b>${fmt.files(lastResult.moved)}</b>. Ошибок: ${fmt.num(lastResult.errors)}.
          Удалено пустых папок: ${fmt.num(lastResult.cleaned)}.</p>
          <div class="row" style="margin-top:10px">
            ${folderBtn}
          </div>${whisper}`);
      } else if (lastSummary) {
        card.classList.remove('hidden');
        App.text(byId('sort-out-title'), 'Что получится');
        App.html(byId('sort-out'), summaryHtml(lastSummary));
      } else {
        card.classList.add('hidden');
      }
    },
  };

  const currentOrgStart = () => {
    const t = App.state.status && App.state.status.tasks && App.state.status.tasks.organize;
    return (t && typeof t.started_at === 'number') ? t.started_at : 0;
  };

  App.action('sort-report', async (btn) => {
    const path = byId('sort-path').value.trim();
    if (!path) { App.toast('Укажите папку', 'err'); return; }
    lastSummary = null; lastResult = null; userEditedPath = false; pendingMove = false; moveAborted = false;
    savePath(path);
    reportFor = path;
    prevTaskStart = currentOrgStart();
    clickedAt = Date.now();
    await App.run(btn, () => App.api.post('/api/organize', { input: path, action: 'report-only' }), { okToast: false });
    syncControls();
  });

  App.action('sort-apply', async (btn) => {
    const path = byId('sort-path').value.trim();
    const n = (lastSummary && lastSummary.folders) || 0;
    const yes = await App.confirm({ title: 'Разложить файлы по типам?', ok: 'Разложить файлы', danger: true,
      text: `Файлы из «${path}» переедут в общие папки «Фото», «Видео», «Документы» и другие — папок, как на Яндекс.Диске, больше не будет.` +
        (n ? ` ${foldersText(n)}: программа удалит их, когда они опустеют.` : '') +
        ' Сами файлы не удаляются, одинаковые уедут в «_duplicates». Вернуть всё как было автоматически нельзя.' });
    if (!yes) return;
    lastResult = null;
    moveAborted = false;
    prevTaskStart = currentOrgStart();
    clickedAt = Date.now();
    const res = await App.run(btn, () => App.api.post('/api/organize', { input: path, action: 'move' }), { okToast: false });
    if (res && res.ok) pendingMove = true;
    syncControls();
  });

  App.action('sort-stop', (btn) => App.run(btn, () => App.api.post('/api/organize/stop')));
})();
