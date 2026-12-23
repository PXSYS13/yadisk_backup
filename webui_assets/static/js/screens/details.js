/* Подробнее о Диске или Безлимите: счётчики, что не скачалось и почему, последние файлы. */
(function () {
  'use strict';
  const App = window.App;
  const { esc, fmt, byId } = App;

  let source = 'disk';
  let problems = null;
  let problemsSeq = 0;
  let lastDetSnap = null;

  // Списки этого экрана тяжёлые (на 250 000 файлов — до полусекунды каждый): опрос не просит список, пока
  // не пришёл прошлый ответ, и во время скачивания — не чаще раза в every мс. После ошибки спрашивает снова
  const feeds = {};
  const feedOf = (name) => (feeds[name] = feeds[name] || { at: 0, busy: 0, failed: false, stale: false });
  const feed = (name, load) => async (...args) => {
    const f = feedOf(name);
    f.busy += 1;
    f.stale = false;
    try {
      f.failed = (await load(...args)) === false;
    } finally {
      f.busy -= 1;
      f.at = Date.now();
    }
  };
  function pollFeed(name, load, every, changed, active) {
    const f = feedOf(name);
    if (changed) f.stale = true;
    if (f.busy) return;
    const old = Date.now() - f.at > every;
    if ((f.stale && (!active || old)) || ((active || f.failed) && old)) load();
  }

  const loadProblems = feed('problems', async () => {
    const want = source;
    const seq = ++problemsSeq;
    const res = await App.api.get(`/api/${want}/failed?limit=300${App.demo ? `&demo=${encodeURIComponent(App.demo)}` : ''}`);
    if (want !== source || seq !== problemsSeq) return; // пока ждали ответа, открыли другой источник или пошёл новый запрос
    const data = res.ok && res.data ? res.data : null;
    const error = data ? data.error : res.error || 'Не получилось';
    problems = error ? { items: [], reasons: {}, total: 0, failed: 0, error } : data;
    paintProblems();
    return !error;
  });

  function paintProblems() {
    const box = byId('det-problems');
    if (!box) return;
    if (!problems) { App.html(box, '<p class="muted">Загружаю…</p>'); return; }
    // Не «всё скачалось»: список просто не загрузился, программа спросит снова через 20 секунд
    if (problems.error) { App.html(box, `<p class="muted">Не получилось загрузить список: ${esc(problems.error)}</p>`); return; }
    if (!problems.total) {
      App.html(box, `<div class="empty">${App.icon('check')}Всё, что программа уже пробовала, скачалось.</div>`);
      return;
    }
    const reasons = Object.entries(problems.reasons || {}).sort((a, b) => b[1] - a[1])
      .map(([text, n]) => `<li>${esc(text)} — <b>${fmt.files(n)}</b></li>`).join('');
    // Все упавшие, а не только из первых строк: за тысячами отложенных их могло не быть видно
    const failed = problems.failed || 0;
    const gone = problems.gone || 0;
    const rows = problems.items.map((x) => {
      const canForget = x.state === 'failed' || x.state === 'deferred';
      const forgetBtn = canForget
        ? `<button type="button" class="small ghost" data-action="ignore-file" data-source="${source}" ` +
          `data-path="${esc(x.path)}" data-name="${esc(x.name)}" data-state="${esc(x.state)}" ` +
          `title="Перестать скачивать этот файл и убрать из ошибок">${App.icon('x')}Забыть</button>`
        : '';
      return `<tr>
        <td class="name">${esc(x.name)}${x.preview ? ' <span class="badge">есть превью</span>' : ''}</td>
        <td>${fmt.bytes(x.size)}</td>
        <td><span class="badge ${x.state === 'deferred' ? 'wait' : 'err'}">${x.state === 'deferred' ? 'ждёт Яндекса' : 'не скачался'}</span></td>
        <td class="small muted">${esc(x.state === 'deferred' ? 'сервер Яндекса не отвечает' : x.reason)}</td>
        <td class="row-act">${forgetBtn}</td></tr>`;
    }).join('');
    let bulkIgnore = '';
    if (gone > 0) {
      const label = gone === 1 ? 'Забыть удалённый с Диска' : `Забыть удалённые с Диска (${fmt.num(gone)})`;
      bulkIgnore = `<button type="button" data-action="ignore-bulk" data-source="${source}" data-mode="gone" data-count="${gone}">${App.icon('x')}${label}</button>`;
    } else if (failed > 1) {
      bulkIgnore = `<button type="button" data-action="ignore-bulk" data-source="${source}" data-mode="all_failed" data-count="${failed}">${App.icon('x')}Забыть все не скачавшиеся (${fmt.num(failed)})</button>`;
    }
    App.html(box, `<ul class="reasons">${reasons}</ul>
      ${failed ? `<div class="row" style="margin-bottom:14px"><button type="button" class="primary" data-action="retry-failed" data-source="${source}">${App.icon('refresh')}Повторить не скачавшиеся</button>
        ${bulkIgnore}
        <span class="tiny">Файлы, которые ждут Яндекса, программа повторяет сама, пока идёт скачивание.</span></div>` : ''}
      <div class="scroll"><table class="list"><thead><tr><th>Файл</th><th>Размер</th><th>Состояние</th><th>Почему</th><th class="row-act" aria-label="Действие"></th></tr></thead>
      <tbody>${rows}</tbody></table></div>
      ${problems.total > problems.items.length ? `<p class="tiny" style="margin-top:8px">Показаны первые ${problems.items.length} из ${fmt.num(problems.total)}.</p>` : ''}`);
  }

  // ── «Папки»: какие папки Диска уже скачаны целиком — их можно переносить на другой диск ──
  let fpPath = 'disk:/';
  let folders = null;
  let foldersSeq = 0;

  const loadFolders = feed('folders', async (path) => {
    if (path !== undefined) fpPath = path;
    const want = fpPath;
    const seq = ++foldersSeq;
    const res = await App.api.get(`/api/disk/folder_progress?path=${encodeURIComponent(want)}${App.demo ? '&demo=1' : ''}`);
    if (want !== fpPath || seq !== foldersSeq) return; // пока ждали ответа, открыли другую папку
    folders = res.ok ? res.data : { error: res.error || 'Не получилось загрузить папки' };
    paintFolders();
    return res.ok;
  });

  function crumbs(path) {
    const parts = path.replace(/^disk:\/*/, '').split('/').filter(Boolean);
    if (!parts.length) return '<nav class="crumbs" aria-label="Папка"><b>Весь Диск</b></nav>';
    let acc = 'disk:';
    const items = parts.map((p, i) => {
      acc += `/${p}`;
      return i === parts.length - 1 ? `<b>${esc(p)}</b>`
        : `<button type="button" class="link" data-action="fp-open" data-path="${esc(acc)}">${esc(p)}</button>`;
    });
    return `<nav class="crumbs" aria-label="Папка"><button type="button" class="link" data-action="fp-open" data-path="disk:/">Весь Диск</button>` +
      items.map((x) => `<span aria-hidden="true">›</span>${x}`).join('') + '</nav>';
  }

  // Все проблемы папки, а не только главная: раньше «не скачались» прятало «ждут Яндекса»,
  // и сумма по папкам не сходилась с Главной
  function folderBadges(f) {
    if (!f.files) return [['', 'не выбрана']];
    if (f.complete) return [['ok', 'скачана целиком']];
    const out = [];
    if (f.failed) out.push(['err', `не скачались: ${fmt.num(f.failed)}`]);
    if (f.deferred) out.push(['wait', `ждут Яндекса: ${fmt.num(f.deferred)}`]);
    if (!out.length) out.push(['', `в очереди: ${fmt.num(f.waiting)}`]);
    return out;
  }

  function folderRow(f, title) {
    const badges = folderBadges(f).map(([cls, text]) => `<span class="badge ${cls}">${esc(text)}</span>`).join('');
    const seg = (c, n) => `<span class="${c}" style="width:${fmt.pct(n, f.files).toFixed(2)}%"></span>`;
    const bar = f.files ? `<div class="bar thin" role="img" aria-label="Скачано ${f.done} из ${f.files}">${
      seg('done', f.done)}${seg('work', f.waiting)}${seg('wait', f.deferred)}${seg('fail', f.failed)}</div>` : '';
    const label = `${App.icon(title ? 'file' : 'folder')}<span class="fp-label">${esc(title || f.name)}</span>`;
    const name = f.has_sub
      ? `<button type="button" class="link fp-name" data-action="fp-open" data-path="${esc(f.path)}" title="Показать папки внутри">${label}${App.icon('chevron')}</button>`
      : `<span class="fp-name">${label}</span>`;
    const meta = f.files ? `${fmt.num(f.done)} из ${fmt.filesOf(f.files)} · ${fmt.bytes(f.bytes_done)} из ${fmt.bytes(f.bytes)}`
      : `${fmt.files(f.excluded)} — ${fmt.plural(f.excluded, 'не выбран или забыт', 'не выбраны или забыты', 'не выбраны или забыты')}`;
    let tail = '';
    if (f.complete && f.on_disk) {
      tail = `<button type="button" class="small ghost" data-action="open-disk-folder" data-path="${esc(f.path)}">${App.icon('folder')}Открыть папку</button>`;
    } else if (f.complete && f.on_disk === false) {
      tail = '<span class="tiny">в папке скачивания её уже нет</span>';
    }
    if (f.path && (f.files || f.excluded)) {
      tail = `<span class="row" style="gap:6px"><button type="button" class="small ghost" data-action="fp-files" data-path="${esc(f.path)}">${App.icon('list')}Файлы</button>${tail}</span>`;
    }
    return `<li class="fp-row"><div class="fp-top">${name}<span class="fp-badges">${badges}</span></div>${bar}
      <div class="fp-meta"><span>${meta}</span>${tail}</div></li>`;
  }

  function paintFolders() {
    const box = byId('det-folders');
    if (!box) return;
    if (!folders) { App.html(box, '<p class="muted">Загружаю…</p>'); return; }
    if (folders.error) { App.html(box, `${crumbs(fpPath)}<p class="muted">${esc(folders.error)}</p>`); return; }
    const root = (folders.path || fpPath) === 'disk:/';
    const head = crumbs(folders.path || fpPath);
    if (folders.empty) {
      App.html(box, `${head}<div class="empty">${App.icon('hourglass')}${root
        ? 'Список файлов Диска ещё не собран — папки появятся после запуска.' : 'В этой папке нет файлов из списка.'}</div>`);
      return;
    }
    const sum = !folders.total ? '' : folders.complete === folders.total
      ? `<p class="fp-sum ok">${App.icon('check')}<span>Все папки здесь скачаны целиком</span></p>`
      : `<p class="fp-sum"><span>Скачаны целиком: <b>${fmt.num(folders.complete)}</b> из ${fmt.num(folders.total)} ${
        fmt.plural(folders.total, 'папки', 'папок', 'папок')}</span></p>`;
    const rows = (folders.folders || []).map((f) => folderRow(f)).join('') +
      (folders.here ? folderRow(folders.here, root ? 'Файлы в корне Диска' : 'Файлы прямо в этой папке') : '');
    const more = folders.more ? `<p class="tiny">И ещё ${fmt.num(folders.more)} — показаны первые ${fmt.num((folders.folders || []).length)} по алфавиту.</p>` : '';
    App.html(box, `${head}${sum}<ul class="fp-list">${rows}</ul>${more}`);
  }

  // ── «Проверка скачанных файлов»: на месте ли они и совпадают ли с Яндексом ──
  // Проверка — задача в слоте своего источника (main.py verify, unlim_download.py --verify);
  // ход и итог — строки «verify_progress | {json}» и «verify_summary | {json}» в её журнале
  const VERIFY = { disk: { slot: 'disk', kind: 'disk_verify' }, unlim: { slot: 'unlim_collect', kind: 'unlim_verify' } };
  const VERIFY_KINDS = [
    ['missing', 'Нет в папке', 'нет в папке'],
    ['size', 'Размер не совпадает с Яндексом', 'другой размер'],
    ['md5', 'Содержимое не совпадает с Яндексом (MD5)', 'другое содержимое'],
    ['unreadable', 'Не удалось прочитать', 'не прочитать'],
  ];
  // Источник → что из итога проверки (закончилась в at) уже вернули в очередь:
  // { at, count, moved, left: { missing | damaged: сколько этой кнопке ещё осталось вернуть } }
  const requeued = {};
  const filesGen = (n) => `${fmt.num(n)} ${fmt.plural(n, 'файла', 'файлов', 'файлов')}`;
  const shownPath = (p) => String(p || '').replace(/^disk:/, '').replace(/^\/?photounlim[:/]\/?/, '');

  function lastJson(lines, marker) {
    for (let i = lines.length - 1; i >= 0; i--) {
      const at = lines[i].indexOf(marker);
      if (at < 0) continue;
      try { return JSON.parse(lines[i].slice(at + marker.length)); } catch (e) { return null; }
    }
    return null;
  }

  function verifyRunning(p) {
    let text = 'Готовлюсь к проверке…';
    let pct = 0;
    const tail = [];
    if (p && p.stage === 'size') {
      text = `Смотрю, все ли файлы на месте: ${fmt.num(p.done)} из ${fmt.filesOf(p.total)}`;
      pct = fmt.pct(p.done, p.total);
    } else if (p && p.stage === 'md5') {
      text = `Сверяю содержимое с Яндексом (MD5): ${fmt.bytes(p.bytes_done)} из ${fmt.bytes(p.bytes_total)}`;
      pct = fmt.pct(p.bytes_done, p.bytes_total);
      tail.push(fmt.pctText(p.bytes_done, p.bytes_total));
      if (p.eta_sec) tail.push(`осталось ≈ ${fmt.duration(p.eta_sec)}`);
    }
    if (p) tail.push(p.found ? `уже нашлось проблем: ${fmt.num(p.found)}` : 'пока всё в порядке');
    return `<div class="activity live">${App.icon('activity')}<span>${esc(text)}</span></div>
      <div class="bar verify-bar" role="img" aria-label="${esc(text)}"><span class="done" style="width:${pct.toFixed(2)}%"></span></div>
      ${tail.length ? `<p class="tiny">${esc(tail.join(' · '))}</p>` : ''}
      <p class="tiny">На большой папке это долго: программа читает каждый файл целиком. Скачивание в это время не идёт.</p>`;
  }

  function verifyResult(sum, task, f = {}) {
    const when = task.finished_at ? `Проверка закончилась в ${fmt.hhmm(task.finished_at)}, заняла ${fmt.duration(sum.seconds)}.` : '';
    // Старые версии в режиме ZIP не записывали, куда сохранили файл, — такие проверить нечем
    const unchecked = sum.unchecked ? ` У ${filesGen(sum.unchecked)} программа старой версии не записала, куда их сохранила, — их проверить нельзя.` : '';
    if (!sum.checked) {
      return `<div class="empty">${App.icon('hourglass')}${esc(unchecked.trim() || 'Скачанных файлов пока нет — проверять нечего.')}</div>`;
    }
    const bad = (sum.size || 0) + (sum.md5 || 0);
    const noMd5 = sum.no_md5 ? ` У ${filesGen(sum.no_md5)} Яндекс не сообщил контрольную сумму — у них проверены только наличие и размер.` : '';
    if (!sum.missing && !bad && !sum.unreadable) {
      // Проверка смотрит только на скачанное, а человек решает по ней, можно ли чистить Корзину Яндекса
      const rest = (f.pending || 0) + (f.in_progress || 0) + (f.deferred || 0) + (f.failed || 0) + (f.excluded || 0);
      const left = rest ? `<p class="safety-note">${App.icon('alert')}<span>Проверено только скачанное. Ещё не скачано: ` +
        `${esc(fmt.files(rest))} — не удаляйте их с Яндекса и не очищайте Корзину.</span></p>` : '';
      const whisper = App.quietWhisper && !rest
        ? App.quietWhisper('Все файлы проверены и совпадают с Яндексом.')
        : '';
      return `<p class="verify-head ok">${App.icon('check')}<span>Проверено ${fmt.files(sum.checked)} — ${
        rest ? 'скачанное в порядке' : 'всё в порядке'}</span></p>${left}
        <p class="small muted">${rest ? 'Скачанные файлы' : 'Все файлы'} на месте, размер и содержимое совпадают с Яндексом.${esc(noMd5 + unchecked)}</p>
        ${when ? `<p class="tiny verify-when">${esc(when)}</p>` : ''}${whisper}`;
    }
    const parts = [sum.missing ? `не хватает ${filesGen(sum.missing)}` : '', bad ? `повреждено ${fmt.num(bad)}` : '',
      sum.unreadable ? `не удалось прочитать ${fmt.num(sum.unreadable)}` : ''].filter(Boolean).join(', ');
    const items = VERIFY_KINDS.filter(([k]) => sum[k]).map(([k, title]) => `<li>${esc(title)} — <b>${fmt.files(sum[k])}</b></li>`).join('');
    const notes = [];
    if (sum.all_missing) {
      notes.push('Программа не нашла на месте ни одного скачанного файла. Скорее всего, диск с папкой отключён или папку перенесли: подключите диск и проверьте ещё раз. Если вы перенесли файлы сами, качать их заново не нужно.');
    } else if (sum.missing) {
      notes.push('Файлов нет там, куда программа их скачала. Если вы сами перенесли, удалили или разложили их «Сортировкой» — всё в порядке, качать их заново не нужно.');
    }
    if (bad) notes.push('Повреждённые файлы отличаются от тех, что на Диске. Их лучше скачать заново; старые копии программа не удалит, а переложит в папку «_заменённые».');
    if (sum.unreadable) notes.push('Файлы, которые не удалось прочитать, могут быть открыты в другой программе. Закройте её и проверьте ещё раз.');
    return `<p class="verify-head err">${App.icon('alert')}<span>Проверено ${fmt.files(sum.checked)}. ${esc(parts.charAt(0).toUpperCase() + parts.slice(1))}</span></p>
      <ul class="reasons">${items}</ul>
      <p class="safety-note">${App.icon('alert')}<span>${esc(notes.join(' '))}</span></p>
      ${noMd5 || unchecked ? `<p class="tiny">${esc((noMd5 + unchecked).trim())}</p>` : ''}
      ${when ? `<p class="tiny verify-when">${esc(when)}</p>` : ''}`;
  }

  function verifyList(sum) {
    const ex = sum.examples || {};
    const rows = VERIFY_KINDS.flatMap(([k, , short]) => (ex[k] || []).map((x) => {
      // taken: безлимит положил на место удалённого фото другое с тем же именем (verify._not_owners)
      const detail = k === 'size' ? `на диске ${fmt.bytes(x.local_size)}, у Яндекса ${fmt.bytes(x.size)}`
        : k === 'unreadable' ? (x.error || '') : x.taken ? 'на его месте другой файл с тем же именем' : '';
      return `<tr><td class="name">${esc(shownPath(x.path))}</td>
        <td><span class="badge ${k === 'unreadable' ? 'wait' : 'err'}">${esc(short)}</span>${
          detail ? `<div class="tiny">${esc(detail)}</div>` : ''}</td></tr>`;
    }));
    if (!rows.length) return '';
    const cut = VERIFY_KINDS.some(([k]) => (sum[k] || 0) > (ex[k] || []).length);
    return `<details class="verify-list"><summary>Какие это файлы${cut ? ' — первые 50 каждого вида' : ''}</summary><div class="body">
      <div class="scroll"><table class="list"><thead><tr><th>Файл</th><th>Что не так</th></tr></thead>
      <tbody>${rows.join('')}</tbody></table></div></div></details>`;
  }

  function paintVerify(s) {
    const box = byId('det-verify');
    if (!box) return;
    const name = source;
    const t = (s.tasks || {})[VERIFY[name].slot];
    const task = t && t.kind === VERIFY[name].kind ? t : null;
    const lines = (task && task.log_tail) || [];
    // Проверять и возвращать в очередь можно, только пока программа не качает этот источник
    const why = s.pipeline && s.pipeline.running ? 'Можно, когда скачивание остановлено или закончено'
      : t && !task && t.running ? 'Сейчас собирается список файлов — проверить можно после' : '';
    const off = why ? ' disabled' : '';
    const button = (action, cls, icon, label, extra = '') =>
      `<button type="button"${cls ? ` class="${cls}"` : ''} data-action="${action}" data-source="${name}"${extra}${off}>${App.icon(icon)}${label}</button>`;
    const srcFiles = ((((s.rescue || {}).sources || {})[name] || {}).files) || {};
    const done = srcFiles.done || 0;
    const sum = task && !task.running ? lastJson(lines, 'verify_summary | ') : null;
    let main;
    let actions = '';
    let list = '';
    if (task && task.running) {
      main = verifyRunning(lastJson(lines, 'verify_progress | '));
      actions = `<button type="button" data-action="verify-stop" data-source="${name}">${App.icon('stop')}Остановить проверку</button>`;
    } else if (sum) {
      main = verifyResult(sum, task, srcFiles);
      list = verifyList(sum);
      const at = String(task.finished_at);
      const back = requeued[name] && requeued[name].at === at ? requeued[name] : null;
      // Ни одного файла на месте — диск отключён или файлы разложены «Сортировкой»: качать всё заново не предлагаем
      const left = { missing: sum.all_missing ? 0 : sum.missing || 0, damaged: (sum.size || 0) + (sum.md5 || 0),
        ...(back ? back.left : {}) };
      const fix = (what, cls, icon, label) => {
        const cnt = Number(left[what]) || 0;
        const bytes = back && what in back.left ? 0 : (Number(sum[`${what}_bytes`]) || 0);
        return button('verify-requeue', cls, icon, `${label} (${fmt.num(cnt)})`,
          ` data-what="${esc(what)}" data-count="${esc(cnt)}" data-bytes="${esc(bytes)}" data-at="${esc(at)}"`);
      };
      const fixes = (left.damaged ? fix('damaged', back ? '' : 'primary', 'refresh', 'Заменить повреждённые') : '') +
        (left.missing ? fix('missing', back || left.damaged ? '' : 'primary', 'download', 'Скачать недостающие') : '');
      if (back) {
        // Кнопка здесь же: после «Готово» на Главной нет «Продолжить», там «Проверить новые файлы»
        const running = !!(s.pipeline && s.pipeline.running);
        const them = back.count === 1 ? 'его' : 'их';
        main += `<p class="verify-head ok">${App.icon('check')}<span>${esc(fmt.files(back.count))} снова в очереди. ${running
          ? 'Скачивание уже идёт — программа скачает ' + them + ' вместе с остальными.'
          : 'Нажмите «Скачать сейчас», и программа скачает ' + them + ' заново.'}${back.moved
          ? ' Старые копии повреждённых файлов лежат в папке «_заменённые» внутри папки скачивания.' : ''}</span></p>`;
        actions = (running ? '' : `<button type="button" class="primary" data-action="rescue-start">${App.icon('download')}Скачать сейчас</button>`) +
          fixes + `<a class="btn" href="#/home">${App.icon('home')}На главную</a>`;
      } else {
        actions = fixes + (sum.checked ? button('verify-start', '', 'shield-check', 'Проверить ещё раз') : '');
      }
    } else if (task) {
      const code = typeof task.exit_code === 'number' ? ` (код ${task.exit_code})` : '';
      main = task.was_stopped
        ? `<div class="empty">${App.icon('stop')}Проверка остановлена, итог не сохранён. Её можно запустить заново, когда будет время.</div>`
        : `<p class="safety-note">${App.icon('alert')}<span>Проверка прервалась${code}. Запустите её снова; если это повторится, ` +
          'скачайте отчёт для поддержки ниже.</span></p>';
      actions = button('verify-start', 'primary', 'shield-check', 'Проверить скачанные файлы');
    } else if (!done) {
      main = `<div class="empty">${App.icon('hourglass')}Пока проверять нечего: скачанных файлов нет.</div>`;
    } else {
      main = `<p class="small muted">Программа сверит каждый скачанный файл с Яндексом: на месте ли он, совпадают ли
        размер и контрольная сумма (MD5). На большой папке это долго — программа читает каждый файл целиком,
        и сотни гигабайт проверяются час и больше.</p>`;
      actions = button('verify-start', 'primary', 'shield-check', 'Проверить скачанные файлы');
    }
    if (why && actions.includes(' disabled>')) actions += `<span class="tiny">${esc(why)}</span>`;
    App.html(box, main);
    App.html(byId('det-verify-actions'), actions);
    App.html(byId('det-verify-list'), list);
  }

  // ── «Список файлов»: скачанные и нескачанные, поиск, пагинация, выгрузка CSV/TXT ──
  const NOT_DONE_SUBS = ['not_downloaded', 'queued', 'deferred', 'failed'];
  const files = { status: 'not_downloaded', q: '', folder: '', sort: 'default', page: 1, limit: 100, data: null, shown: '', seq: 0 };
  // Чистка Безлимита: отмеченные файлы (path из списка) живут, пока открыт этот экран, и не
  // сбрасываются при листании; clean — счётчики /api/unlim/clean и почему кнопки сейчас выключены
  const picked = new Set();
  const clean = { data: null, why: '', seen: null, seq: 0 };
  const canPick = () => source === 'unlim' && files.status === 'downloaded';
  // Скачанное Безлимита по умолчанию плитками: человек смотрит фото, прежде чем убрать их в Корзину
  const VIEW_KEY = 'yadisk-clean-view';
  let view = (App.storage ? App.storage.get(VIEW_KEY, 'grid') : (() => {
    try { return localStorage.getItem(VIEW_KEY); } catch (e) { return 'grid'; }
  })()) === 'list' ? 'list' : 'grid';
  let viewerAt = -1;
  let viewerPath = null;
  let viewerTrap = null;
  const VIDEO_RE = /\.(mp4|mov|m4v|avi|mkv|3gp|webm|mts|m2ts|wmv)$/i;
  const thumbUrl = (x, size) =>
    `/api/unlim/thumb?id=${encodeURIComponent(x.path)}${size ? `&size=${size}` : ''}${App.demo ? `&demo=${encodeURIComponent(App.demo)}` : ''}`;
  let cancelSearch = () => {};

  function filesParams(extra = {}) {
    const p = new URLSearchParams();
    p.set('status', extra.status || files.status);
    if (files.q) p.set('q', files.q);
    if (source === 'disk' && files.folder) p.set('folder', files.folder);
    if (extra.format) p.set('format', extra.format);
    else {
      p.set('sort', files.sort);
      p.set('page', String(files.page));
      p.set('limit', String(files.limit));
    }
    if (App.demo) p.set('demo', App.demo);
    return p.toString();
  }

  function syncExportLinks() {
    if (App.FileTable) {
      App.FileTable.syncExports({
        csvEl: byId('det-export-csv'),
        txtEl: byId('det-export-txt'),
        baseUrl: `/api/${source}/files/export`,
        buildParams: filesParams,
      });
      return;
    }
    const csv = byId('det-export-csv');
    const txt = byId('det-export-txt');
    if (csv) csv.href = `/api/${source}/files/export?${filesParams({ format: 'csv' })}`;
    if (txt) txt.href = `/api/${source}/files/export?${filesParams({ format: 'txt' })}`;
  }

  const loadFiles = feed('files', async () => {
    const want = source;
    const seq = ++files.seq;
    syncExportLinks();
    const res = await App.api.get(`/api/${want}/files?${filesParams()}`);
    if (want !== source || seq !== files.seq) return;
    const data = res.ok && res.data ? res.data : null;
    const error = data ? data.error : res.error || 'Не получилось загрузить список';
    if (!error && data && data.page) files.page = data.page;
    files.data = error ? { error, items: [], counts: {}, total: 0, page: 1, pages: 1 } : data;
    files.shown = files.status;
    paintFiles();
    return !error;
  });

  function paintFiles() {
    const d = files.data;
    const tabsBox = byId('det-files-tabs');
    const subBox = byId('det-files-subtabs');
    const foldBox = byId('det-files-folder');
    const bodyBox = byId('det-files-body');
    const pagerBox = byId('det-files-pager');
    if (!bodyBox) return;
    syncExportLinks();

    const FT = App.FileTable;
    const cnt = (d && d.counts) || {};
    const mainActive = NOT_DONE_SUBS.includes(files.status) ? 'not_downloaded' : files.status;
    const mainTabs = [
      ['not_downloaded', 'Не скачанные', cnt.not_downloaded],
      ['downloaded', 'Скачанные', cnt.downloaded],
      ['all', 'Все', cnt.all],
    ];
    if (cnt.excluded || files.status === 'excluded') mainTabs.push(['excluded', 'Не выбраны', cnt.excluded]);
    App.html(tabsBox, FT.tabsHtml(mainTabs, mainActive, 'files-filter'));

    if (mainActive === 'not_downloaded') {
      const subs = [
        ['not_downloaded', 'Все нескачанные', cnt.not_downloaded],
        ['queued', 'В очереди', cnt.queued],
        ['deferred', 'Ждут Яндекса', cnt.deferred],
        ['failed', 'Не скачались', cnt.failed],
      ];
      App.html(subBox, FT.subtabsHtml(subs, files.status, 'files-filter'));
      if (subBox && subBox.classList) subBox.classList.remove('hidden');
    } else {
      App.html(subBox, '');
      if (subBox && subBox.classList) subBox.classList.add('hidden');
    }

    if (source === 'disk' && files.folder) {
      App.html(foldBox, `<span class="folder-chip"><span class="name">Папка: ${esc(shownPath(files.folder))}</span>` +
        `<button type="button" data-action="files-clear-folder" title="Показать весь Диск" aria-label="Сбросить папку">${App.icon('x')}</button></span>`);
      if (foldBox && foldBox.classList) foldBox.classList.remove('hidden');
    } else {
      App.html(foldBox, '');
      if (foldBox && foldBox.classList) foldBox.classList.add('hidden');
    }

    // Ответ на новый фильтр ещё в пути: под «Скачанные» не должны стоять нескачанные файлы с галочками для Корзины
    if (!d || (!d.error && files.shown !== files.status)) {
      App.html(bodyBox, '<p class="muted">Загружаю…</p>');
      App.html(pagerBox, '');
      paintCleanBar();
      return;
    }
    if (d.error) { App.html(bodyBox, `<p class="muted">Не получилось загрузить список: ${esc(d.error)}</p>`); App.html(pagerBox, ''); return; }
    const items = d.items || [];
    if (!items.length) {
      const emptyText = files.q ? `По запросу «${files.q}» ничего не нашлось.`
        : files.status === 'not_downloaded' ? 'Нескачанных файлов нет.'
          : files.status === 'downloaded' ? 'Скачанных файлов пока нет.'
            : 'Список файлов пуст.';
      App.html(bodyBox, `<div class="empty">${App.icon(files.status === 'not_downloaded' && !files.q ? 'check' : 'info')}${esc(emptyText)}</div>`);
      App.html(pagerBox, '');
      return;
    }

    const pick = canPick();
    const free = items.filter((x) => !x.trashed);
    if (pick && view === 'grid') {
      App.html(bodyBox, `<div class="gallery">${items.map((x, i) => {
        const pic = VIDEO_RE.test(x.name) ? `<span class="tile-ph">${App.icon('video')}</span>`
          : `<img loading="lazy" decoding="async" alt="" src="${thumbUrl(x)}" data-thumb="1">`;
        const box = x.trashed ? '<span class="tile-tag">в Корзине</span>' : `<input type="checkbox" data-action="clean-pick" ` +
          `data-path="${esc(x.path)}" aria-label="Выбрать ${esc(x.name)}"${picked.has(x.path) ? ' checked' : ''}>`;
        return `<div class="tile${picked.has(x.path) ? ' on' : ''}${x.trashed ? ' gone' : ''}">` +
          `<button type="button" class="tile-img" data-action="gallery-open" data-index="${i}" aria-label="Открыть ${esc(x.name)}">${pic}</button>` +
          `${box}<div class="tile-cap"><span class="name" title="${esc(x.name)}">${esc(x.name)}</span>` +
          `<span class="tiny">${x.size ? fmt.bytes(x.size) : ''}</span></div></div>`;
      }).join('')}</div>`);
    } else {
      const hasRowAct = items.some((x) => x.state === 'failed' || x.state === 'deferred' || x.ignored);
      const rows = items.map((x) => {
        const pickHtml = !pick ? '' : `<td class="pick">${x.trashed ? '' : `<input type="checkbox" data-action="clean-pick" ` +
          `data-path="${esc(x.path)}" aria-label="Выбрать ${esc(x.name)}"${picked.has(x.path) ? ' checked' : ''}>`}</td>`;
        let actionHtml = '';
        if (hasRowAct) {
          if (x.state === 'failed' || x.state === 'deferred') {
            actionHtml = `<td class="row-act"><button type="button" class="small ghost" data-action="ignore-file" ` +
              `data-source="${source}" data-path="${esc(x.path)}" data-name="${esc(x.name)}" data-state="${esc(x.state)}" ` +
              `title="Перестать скачивать этот файл">${App.icon('x')}Забыть</button></td>`;
          } else if (x.ignored) {
            actionHtml = `<td class="row-act"><button type="button" class="small ghost" data-action="unignore-file" ` +
              `data-source="${source}" data-path="${esc(x.path)}" data-name="${esc(x.name)}" ` +
              `title="Вернуть этот файл в очередь скачивания">${App.icon('refresh')}Вернуть</button></td>`;
          } else {
            actionHtml = '<td class="row-act"></td>';
          }
        }
        return FT.rowHtml(x, { pickHtml, actionHtml });
      }).join('');
      const pageBox = !pick ? '' : `<th class="pick">${free.length ? `<input type="checkbox" data-action="clean-pick-page" ` +
        `aria-label="Выбрать все на этой странице"${free.every((x) => picked.has(x.path)) ? ' checked' : ''}>` : ''}</th>`;
      const actHead = hasRowAct ? '<th class="row-act" aria-label="Действие"></th>' : '';
      FT.renderTable(bodyBox, {
        headHtml: `${pageBox}<th>Файл</th><th>Размер</th><th>Состояние</th><th>Подробности</th>${actHead}`,
        rowsHtml: rows,
      });
    }

    App.html(pagerBox, FT.pagerHtml(d, items.length, 'files-page'));
    paintCleanBar();
    if (viewerAt >= 0 && viewerPath) {
      const idx = items.findIndex((it) => it.path === viewerPath);
      if (idx >= 0) {
        viewerAt = idx;
        paintViewer();
      } else {
        closeViewer();
      }
    }
  }

  // ── Чистка Безлимита: скачанное — в Корзину Яндекса (unlim_clean.py в слоте unlim_collect) ──
  const CLEAN_SKIPPED = [
    ['missing', 'нет на компьютере'],
    ['size', 'на компьютере другой размер, чем у Яндекса'],
    ['md5', 'копия на компьютере не совпала с оригиналом'],
    ['unreadable', 'копию не удалось прочитать: она открыта в другой программе'],
    ['changed', 'на Яндексе уже другая версия, она скачается заново'],
    ['not_listed', 'их нет в списке Безлимита этого аккаунта'],
    ['problem', 'проверка нашла проблему, или на их месте лежит другой файл'],
    ['not_downloaded', 'ещё не скачаны'],
    ['trashed', 'уже в Корзине'],
    ['unknown', 'их больше нет в списке Безлимита'],
    ['gone', 'их уже не было на Безлимите — отмечены как убранные'],
  ];

  const loadClean = feed('clean', async () => {
    if (source !== 'unlim') return true;
    const want = source;
    const seq = ++clean.seq;
    const res = await App.api.get(`/api/unlim/clean${App.demo ? `?demo=${encodeURIComponent(App.demo)}` : ''}`);
    if (App.state.route !== 'details' || want !== source || seq !== clean.seq) return true;
    clean.data = res && res.ok && res.data && res.data.ok !== false ? res.data : null;
    if (App.state.status) paintClean(App.state.status);
    return !!clean.data;
  });

  function paintCleanBar() {
    const box = byId('det-clean-bar');
    if (!box) return;
    box.classList.toggle('hidden', !canPick());
    if (!canPick()) return;
    const off = clean.why ? ' disabled' : '';
    const free = files.shown !== files.status ? [] : ((files.data || {}).items || []).filter((x) => !x.trashed);
    const allHere = free.length && free.every((x) => picked.has(x.path));
    const views = `<span class="seg-tabs view-switch">` +
      `<button type="button" class="seg-tab${view === 'grid' ? ' active' : ''}" aria-pressed="${view === 'grid' ? 'true' : 'false'}" data-action="files-view" data-view="grid">${App.icon('grid')}Плитки</button>` +
      `<button type="button" class="seg-tab${view === 'list' ? ' active' : ''}" aria-pressed="${view === 'list' ? 'true' : 'false'}" data-action="files-view" data-view="list">${App.icon('list')}Список</button></span>` +
      (free.length ? `<button type="button" class="small ghost" data-action="clean-pick-shown">${allHere ? 'Снять отметки на странице' : 'Отметить все на странице'}</button>` : '');
    App.html(box, views + (picked.size
      ? `<span class="small"><b>Выбрано: ${fmt.files(picked.size)}</b></span>
        <button type="button" class="danger" data-action="clean-start" data-mode="picked"${off}>${App.icon('trash')}Убрать выбранные в Корзину</button>
        <button type="button" class="small ghost" data-action="clean-pick-none">Снять выбор</button>${clean.why ? `<span class="tiny">${esc(clean.why)}</span>` : ''}`
      : '<span class="tiny">Отметьте файлы, оригиналы которых больше не нужны на Безлимите, — их можно убрать в Корзину Яндекса.</span>'));
  }

  function cleanResult(sum, task) {
    const head = sum.trashed ? `В Корзине Яндекса: ${fmt.files(sum.trashed)} (${fmt.bytes(sum.trashed_bytes)})` : 'Ничего не убрано в Корзину';
    const parts = [`<p class="verify-head ${sum.failed ? 'err' : 'ok'}">${App.icon(sum.failed ? 'alert' : 'check')}<span>${esc(head)}</span></p>`];
    const skipped = CLEAN_SKIPPED.filter(([k]) => (sum.skipped || {})[k])
      .map(([k, why]) => `<li>${esc(fmt.files(sum.skipped[k]))} — ${esc(why)}</li>`).join('');
    if (skipped) parts.push(`<p class="small muted">Не тронуты, потому что:</p><ul class="reasons">${skipped}</ul>`);
    // Копии, не совпавшие с оригиналом: чистка их не тронула, а здесь их можно скачать заново
    const at = `clean-${task.finished_at}`;
    const back = requeued.unlim && requeued.unlim.at === at ? requeued.unlim : null;
    const bad = back ? back.left.damaged || 0 : (sum.skipped || {}).md5 || 0;
    if (back) parts.push(`<p class="small">${esc(fmt.files(back.count))} снова в очереди. Нажмите «Скачать сейчас», и программа скачает их заново.</p>`);
    if (back || bad) {
      parts.push('<div class="row">' + (back ? `<button type="button" class="primary" data-action="rescue-start">${App.icon('download')}Скачать сейчас</button>` : '') +
        (bad ? `<button type="button" data-action="verify-requeue" data-source="unlim" data-what="damaged" data-count="${esc(bad)}" data-at="${esc(at)}"` +
          `${clean.why ? ' disabled' : ''}>${App.icon('refresh')}Заменить повреждённые (${fmt.num(bad)})</button>` : '') + '</div>');
    }
    if (sum.failed) {
      const ex = (sum.failed_examples || []).map((x) => `<tr><td class="name">${esc(x.name)}</td><td class="small muted">${esc(x.error)}</td></tr>`).join('');
      parts.push(`<p class="safety-note">${App.icon('alert')}<span>Яндекс не убрал ${esc(fmt.files(sum.failed))} — они остались на Безлимите. Попробуйте ещё раз позже.</span></p>` +
        (ex ? `<details class="verify-list"><summary>Какие это файлы</summary><div class="body"><div class="scroll"><table class="list"><tbody>${ex}</tbody></table></div></div></details>` : ''));
    }
    if (task.finished_at) parts.push(`<p class="tiny verify-when">Чистка закончилась в ${esc(fmt.hhmm(task.finished_at))}.</p>`);
    if (!sum.failed && sum.trashed > 0 && App.quietWhisper) {
      parts.push(App.quietWhisper(`Чистка завершена: освобождено ${fmt.bytes(sum.trashed_bytes || 0)}, копии на месте.`));
    }
    return parts.join('');
  }

  function paintClean(s) {
    const card = byId('det-clean-card');
    if (!card) return;
    card.classList.toggle('hidden', source !== 'unlim');
    if (source !== 'unlim') return;
    const t = (s.tasks || {}).unlim_collect;
    const task = t && t.kind === 'unlim_clean' ? t : null;
    const lines = (task && task.log_tail) || [];
    clean.why = s.pipeline && s.pipeline.running ? 'Можно, когда скачивание остановлено или закончено'
      : t && !task && t.running ? (t.kind === 'unlim_verify' ? 'Сейчас идёт проверка скачанных файлов' : 'Сейчас собирается список файлов — можно после')
        : task && task.running ? 'Чистка уже идёт' : '';
    // Чистка закончилась — обновить счётчики и отметки «в Корзине» в списке
    // Первый опрос после открытия — точка отсчёта (show() сам загрузил списки); чистка, что шла
    // в этот момент, тоже должна обновить их, когда закончится
    const seen = task && !task.running ? String(task.finished_at) : '';
    if (clean.seen === null) clean.seen = seen;
    else if (seen && seen !== clean.seen) {
      clean.seen = seen;
      loadClean();
      loadFiles();
    }
    const d = clean.data || {};
    const off = clean.why ? ' disabled' : '';
    let main = '';
    let actions = '';
    if (task && task.running) {
      const p = lastJson(lines, 'clean_progress | ');
      const text = !p ? 'Проверяю, что файлы лежат на компьютере…'
        : p.stage === 'list' ? `Сначала читаю свежий список Безлимита: ${fmt.files(p.found || 0)}`
          : `Убираю в Корзину: ${fmt.num(p.done)} из ${fmt.filesOf(p.total)}`;
      const pct = p ? fmt.pct(p.done, p.total) : 0;
      main = `<div class="activity live">${App.icon('activity')}<span>${esc(text)}</span></div>
        <div class="bar verify-bar" role="img" aria-label="${esc(text)}"><span class="done" style="width:${pct.toFixed(2)}%"></span></div>`;
      actions = `<button type="button" data-action="clean-stop">${App.icon('stop')}Остановить</button>`;
    } else {
      const sum = task ? lastJson(lines, 'clean_summary | ') : null;
      // Код 1 — часть файлов Яндекс не убрал, это скажет итог; остальное — чистка прервалась
      const code = task && !task.was_stopped ? task.exit_code : 0;
      const warn = !code || (code === 1 && sum) ? ''
        : code === 2 ? 'Нужен новый вход в Безлимит: обновите доступ в «Настройках» и запустите чистку снова.'
          : code === 3 ? 'Яндекс не ответил или отказал. Уже убранное отмечено в списке, остальное можно убрать позже.'
            : `Чистка прервалась (код ${code}). Уже убранное отмечено в списке, остальное можно убрать позже.`;
      if (warn) main = `<p class="safety-note">${App.icon('alert')}<span>${esc(warn)}</span></p>`;
      if (sum && (!warn || sum.trashed || sum.failed)) main += cleanResult(sum, task);
      main += `<p class="small muted">Программа уберёт в Корзину Яндекса оригиналы файлов, которые уже скачаны на компьютер, и
        освободит место на Безлимите. Копии на компьютере останутся. Нескачанные файлы программа не трогает. Перед этим она
        заново прочитает список Безлимита и сверит каждую копию с оригиналом, поэтому чистка сотен гигабайт
        идёт час и больше. Из Корзины файлы можно вернуть
        в веб-версии Диска, пока Корзина не очищена.</p>`;
      if (d.trashed) {
        main += `<p class="tiny">Уже в Корзине: ${esc(fmt.files(d.trashed))} (${fmt.bytes(d.trashed_bytes)}). Вернуть их можно
          в <a href="https://disk.yandex.ru/client/trash" target="_blank" rel="noopener">Корзине Диска</a>.</p>`;
      }
      actions = (d.ready ? `<button type="button" class="danger" data-action="clean-start" data-mode="all" data-count="${d.ready}" data-bytes="${d.ready_bytes}"${off}>` +
        `${App.icon('trash')}Убрать в Корзину всё скачанное (${fmt.num(d.ready)} · ${fmt.bytes(d.ready_bytes)})</button>` : '') +
        `<button type="button" data-action="clean-choose">${App.icon('list')}Выбрать файлы</button>`;
      if (clean.why && d.ready) actions += `<span class="tiny">${esc(clean.why)}</span>`;
    }
    App.html(byId('det-clean'), main);
    App.html(byId('det-clean-actions'), actions);
    paintCleanBar();
  }

  function scrollToFiles() {
    const card = byId('det-files-card');
    if (card && card.scrollIntoView) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  function taskLog(s) {
    const tasks = s.tasks || {};
    const keys = source === 'disk' ? ['disk'] : Object.keys(tasks).filter((k) => k.startsWith('unlim')).sort();
    const lines = [];
    for (const k of keys) {
      const t = tasks[k];
      if (t && t.log_tail && t.log_tail.length) lines.push(`── ${k} ──`, ...t.log_tail.slice(-40));
    }
    return lines.join('\n') || 'Пока пусто — журнал появится, когда начнётся скачивание.';
  }

  App.screens.details = {
    mount(el) {
      const head = (ic, cls, title, sub) => `<div class="card-head"><span class="icon-box ${cls}">${App.icon(ic)}</span>
        <div class="grow"><h2>${title}</h2>${sub ? `<span class="tiny">${sub}</span>` : ''}</div></div>`;
      el.innerHTML = `<a class="back" href="#/home">${App.icon('back')}На главную</a>
        <div class="page-head"><h1 id="det-title">Подробнее</h1><p id="det-sub"></p></div>
        <div class="stack">
          <div class="card"><div id="det-steps"></div><div class="counters" id="det-counters" style="margin-top:18px"></div>
            <p class="small muted" id="det-hosts" style="margin-top:14px"></p></div>
          <div class="card" id="det-folders-card">${head('folder', 'ok', 'Папки',
            'Скачанную целиком папку можно перенести на другой диск — программа помнит, что уже скачала, и не будет качать её заново')}
            <div id="det-folders"></div></div>
          <div class="card" id="det-files-card">${head('list', 'info', 'Список файлов',
            'Скачанные и ещё не скачанные файлы — с поиском и выгрузкой в Excel (CSV) или TXT')}
            <div class="seg-tabs" id="det-files-tabs"></div>
            <div class="sub-tabs hidden" id="det-files-subtabs"></div>
            <div class="folder-filter-bar hidden" id="det-files-folder"></div>
            <div class="files-toolbar">
              <div class="search-wrap">${App.icon('search')}<input type="search" id="det-files-q" aria-label="Поиск по имени или пути" placeholder="Поиск по имени или пути…" autocomplete="off" spellcheck="false"></div>
              <select id="det-files-sort" aria-label="Сортировка">
                <option value="default">По умолчанию</option>
                <option value="name">По имени</option>
                <option value="size_desc">Сначала большие</option>
                <option value="size_asc">Сначала маленькие</option>
                <option value="date_desc">Сначала свежие</option>
              </select>
              <a class="btn small" id="det-export-csv" href="#">${App.icon('download')}Скачать CSV</a>
              <a class="btn small ghost" id="det-export-txt" href="#">${App.icon('file')}TXT</a>
            </div>
            <div class="row clean-bar hidden" id="det-clean-bar"></div>
            <div id="det-files-body"></div>
            <div class="pager" id="det-files-pager"></div></div>
          <div class="viewer hidden" id="det-viewer" role="dialog" aria-modal="true" aria-label="Просмотр фото">
            <div class="viewer-top"><span class="viewer-cap" id="det-viewer-cap"></span>
              <button type="button" class="small" data-action="gallery-close" aria-label="Закрыть">${App.icon('x')}Закрыть</button></div>
            <div class="viewer-stage"><button type="button" class="viewer-nav" data-action="gallery-step" data-step="-1" aria-label="Предыдущее">‹</button>
              <div class="viewer-pic" id="det-viewer-pic"></div>
              <button type="button" class="viewer-nav" data-action="gallery-step" data-step="1" aria-label="Следующее">›</button></div>
            <div class="viewer-bottom" id="det-viewer-actions"></div></div>
          <div class="card hidden" id="det-clean-card">${head('trash', 'err', 'Чистка Безлимита',
            'Скачанные файлы — в Корзину Яндекса: выбранные или все сразу')}
            <div id="det-clean"></div><div class="row verify-actions" id="det-clean-actions"></div></div>
          <div class="card">${head('alert', 'wait', 'Что не скачалось и почему', 'Файлы, которые ждут Яндекса, программа повторяет сама, пока идёт скачивание')}<div id="det-problems"></div></div>
          <div class="card">${head('check', 'ok', 'Последние скачанные', 'Эти файлы уже лежат в вашей папке')}<div id="det-recent"></div></div>
          <div class="card" id="det-verify-card">${head('shield-check', 'info', 'Проверка скачанных файлов',
            'Все ли файлы на месте и совпадают ли они с теми, что на Яндексе')}
            <div id="det-verify"></div><div class="row verify-actions" id="det-verify-actions"></div><div id="det-verify-list"></div></div>
          <div class="card"><details id="det-log-box"><summary>Для опытных: журнал и пересбор списка</summary><div class="body">
            <div class="row" style="margin-bottom:12px">
              <button type="button" data-action="details-relist" id="det-relist">${App.icon('refresh')}Собрать список файлов заново</button>
              <a class="btn" href="/api/logs/bundle">${App.icon('download')}Скачать отчёт для поддержки</a></div>
            <div class="console" id="det-log"></div></div></details></div>
        </div>`;
      // Миниатюру не сделать (видео, HEIC без Pillow, битый файл) — плитка показывает значок
      if (el.addEventListener) {
        el.addEventListener('error', (ev) => {
          const img = ev.target;
          if (img && img.dataset && img.dataset.thumb) {
            const ph = document.createElement('span');
            ph.className = 'tile-ph';
            ph.innerHTML = App.icon('image');
            img.replaceWith(ph);
          }
        }, true);
      }
      if (document.addEventListener) {
        document.addEventListener('keydown', (ev) => {
          // Ушли с экрана с открытым просмотром — стрелки и Esc больше не его
          if (viewerAt < 0 || App.state.route !== 'details') return;
          if (typeof document.querySelector === 'function' && document.querySelector('#dialog-root .dialog-backdrop')) return;
          if (ev.key === 'Escape' && !viewerTrap) closeViewer();
          else if (ev.key === 'ArrowLeft') stepViewer(-1);
          else if (ev.key === 'ArrowRight') stepViewer(1);
        });
      }
      const logBoxEl = byId('det-log-box');
      if (logBoxEl && logBoxEl.addEventListener) {
        logBoxEl.addEventListener('toggle', () => {
          if (logBoxEl.open && App.state.status) App.text(byId('det-log'), taskLog(App.state.status));
        });
      }
      const bound = App.FileTable.bindSearch(byId('det-files-q'), (q) => {
        files.q = q;
        files.page = 1;
        loadFiles();
      });
      cancelSearch = bound.cancel;
      const sortEl = byId('det-files-sort');
      if (sortEl && sortEl.addEventListener) {
        sortEl.addEventListener('change', () => {
          files.sort = sortEl.value || 'default';
          files.page = 1;
          loadFiles();
        });
      }
    },
    show(params) {
      cancelSearch();
      source = params.source === 'unlim' ? 'unlim' : 'disk';
      lastDetSnap = null;
      problems = null;
      closeViewer();
      picked.clear();
      clean.data = null;
      clean.seen = null;
      ++clean.seq;
      files.status = 'not_downloaded';
      files.folder = '';
      files.q = '';
      files.sort = 'default';
      files.page = 1;
      files.data = null;
      const qEl = byId('det-files-q');
      if (qEl) qEl.value = '';
      const sortEl = byId('det-files-sort');
      if (sortEl) sortEl.value = 'default';
      App.text(byId('det-title'), App.SOURCE_NAMES[source]);
      paintProblems();
      loadProblems();
      paintFiles();
      loadFiles();
      loadClean();
      // У Безлимита папок нет: все фото лежат в одной папке «_unlim»
      byId('det-folders-card').classList.toggle('hidden', source !== 'disk');
      if (source === 'disk') {
        folders = null;
        paintFolders();
        loadFolders('disk:/');
      }
    },
    hide() {
      cancelSearch();
      closeViewer();
    },
    update(s) {
      const r = s.rescue || {};
      const src = (r.sources || {})[source] || {};
      const f = src.files || {};
      App.text(byId('det-sub'), source === 'disk' ? 'Ваши папки и файлы с Диска — по ключу доступа.'
        : 'Фото и видео, которые телефон загружал в безлимит, — по доступу к Безлимиту.');
      App.html(byId('det-steps'), r.started_at ? App.steps(src) : '');
      const c = (cls, v, l, st) => (st
        ? `<button type="button" class="counter clickable ${cls}" data-action="files-filter" data-status="${st}" data-scroll="1"><div class="v">${fmt.num(v)}</div><div class="l">${l}</div></button>`
        : `<div class="counter ${cls}"><div class="v">${fmt.num(v)}</div><div class="l">${l}</div></div>`);
      // «Выбрано» открывает «Все», только когда это одно и то же: отдельного списка выбранных нет
      App.html(byId('det-counters'), c('', f.selected, 'выбрано', f.excluded ? '' : 'all') + c('ok', f.done, 'скачано', 'downloaded') +
        c('', (f.pending || 0) + (f.in_progress || 0), 'в очереди', 'queued') + c(f.deferred ? 'wait' : '', f.deferred, 'ждут Яндекса', 'deferred') +
        c(f.failed ? 'err' : '', f.failed, 'не скачались', 'failed') + c('', f.excluded, 'не выбраны', 'excluded') + c('', f.preview_only, 'есть превью'));
      const hosts = src.storage_hosts_down || 0;
      App.text(byId('det-hosts'), hosts
        ? `Файлы, которые ждут Яндекса, лежат на ${fmt.num(hosts)} ${fmt.plural(hosts, 'сервере', 'серверах', 'серверах')} ` +
          `хранения, ${fmt.plural(hosts, 'который сейчас не отвечает', 'которые сейчас не отвечают', 'которые сейчас не отвечают')}. ` +
          (r.running ? 'Программа повторяет их сама.' : 'Программа повторит их, когда вы продолжите скачивание.')
        : '');
      const db = (s[source] || {}).db || {};
      const recent = (db.recent || []).filter((x) => x.status === 'downloaded');
      App.html(byId('det-recent'), recent.length
        ? `<table class="list"><tbody>${recent.map((x) => `<tr><td class="name">${esc(String(x.path).split('/').pop())}</td>
            <td>${fmt.bytes(x.size)}</td><td class="tiny">${x.at ? fmt.hhmm(x.at) : ''}</td></tr>`).join('')}</tbody></table>`
        : `<div class="empty">${App.icon('hourglass')}Пока ничего.</div>`);
      const offline = !!App.state.offline;
      const root = byId('screen-details');
      const mutSel = '[data-action="verify-start"],[data-action="verify-stop"],[data-action="verify-requeue"],' +
        '[data-action="clean-start"],[data-action="clean-stop"],[data-action="details-relist"],' +
        '[data-action="retry-failed"],[data-action="rescue-start"],' +
        '[data-action="ignore-file"],[data-action="ignore-bulk"],[data-action="unignore-file"]';
      if (!offline && root && typeof root.querySelectorAll === 'function') {
        for (const b of root.querySelectorAll(mutSel)) {
          if (b.dataset && b.dataset.offDis === '1') {
            delete b.dataset.offDis;
            b.disabled = false;
          }
        }
      }
      const slot = (s.tasks || {})[VERIFY[source].slot];
      byId('det-relist').disabled = !!(slot && slot.running && slot.kind === VERIFY[source].kind);
      paintVerify(s);
      paintClean(s);
      const logBox = byId('det-log-box');
      // Журнал выделяют, чтобы скопировать: новая строка сбрасывала бы выделение
      const sel = typeof window.getSelection === 'function' ? window.getSelection() : null;
      const copying = !!(sel && !sel.isCollapsed && byId('det-log').contains && byId('det-log').contains(sel.anchorNode));
      if ((!logBox || logBox.open) && !copying) App.text(byId('det-log'), taskLog(s));
      if (offline && root && typeof root.querySelectorAll === 'function') {
        for (const b of root.querySelectorAll(mutSel)) {
          if (!b.disabled) {
            b.disabled = true;
            if (b.dataset) b.dataset.offDis = '1';
          }
        }
      }
      if (offline) return;
      const detSnap = [
        source,
        src.state || '',
        f.done || 0,
        f.failed || 0,
        f.deferred || 0,
        f.selected || 0,
        f.total || 0,
        slot ? (slot.running ? '1' : String(slot.finished_at || '')) : '',
        r.running ? '1' : '0',
      ].join('|');
      const changed = lastDetSnap !== null && detSnap !== lastDetSnap;
      lastDetSnap = detSnap;
      const active = src.state === 'downloading' || src.state === 'listing' || src.state === 'checking' || !!(slot && slot.running);
      pollFeed('problems', loadProblems, 20000, changed, active);
      // Пока открыт просмотр фото, список не обновляем: иначе снимок пропадал из-под рук
      if (viewerAt < 0) pollFeed('files', loadFiles, 30000, changed, active);
      if (source === 'unlim') pollFeed('clean', loadClean, 30000, changed, active);
      if (source === 'disk') pollFeed('folders', loadFolders, 30000, changed, active);
    },
  };

  App.action('files-filter', (btn) => {
    files.status = btn.dataset.status || 'not_downloaded';
    files.page = 1;
    paintFiles();
    loadFiles();
    if (btn.dataset.scroll) scrollToFiles();
  });
  App.action('files-clear-folder', () => {
    files.folder = '';
    files.page = 1;
    paintFiles();
    loadFiles();
  });
  App.action('files-page', (btn) => {
    const p = Number(btn.dataset.page) || 1;
    if (p < 1) return;
    files.page = p;
    loadFiles();
  });
  App.action('fp-files', (btn) => {
    files.folder = btn.dataset.path || '';
    files.page = 1;
    paintFiles();
    loadFiles();
    scrollToFiles();
  });

  App.action('fp-open', (btn) => {
    folders = null;
    fpPath = btn.dataset.path || 'disk:/';
    const byKeyboard = document.activeElement === btn;
    paintFolders();
    loadFolders().then(() => {
      const next = byKeyboard && document.activeElement === document.body && document.querySelector('#det-folders button');
      if (next) next.focus();
    });
  });
  App.action('open-disk-folder', (btn) => App.run(btn, () =>
    App.api.post('/api/open_folder', { which: 'disk_folder', path: btn.dataset.path })));

  App.action('verify-start', (btn) => App.run(btn, () =>
    App.api.post('/api/verify/start', { source: btn.dataset.source })));

  App.action('verify-stop', async (btn) => {
    const yes = await App.confirm({ title: 'Остановить проверку?', ok: 'Остановить',
      text: 'Итог проверки не сохранится — её можно будет запустить заново. Скачанные файлы это не затронет.' });
    if (yes) App.run(btn, () => App.api.post('/api/verify/stop', { source: btn.dataset.source }));
  });

  App.action('verify-requeue', async (btn) => {
    const { source: name, at, what } = btn.dataset;
    const count = Number(btn.dataset.count) || 0;
    const bytes = Number(btn.dataset.bytes) || 0;
    const size = bytes ? ` (${fmt.bytes(bytes)})` : '';
    const yes = await App.confirm(what === 'damaged'
      ? { title: `Заменить повреждённые: ${fmt.files(count)}?`, ok: 'Заменить',
        text: `Программа скачает их с Яндекса заново${size}. Старые копии она не удалит, а переложит в папку ` +
          '«_заменённые» внутри папки скачивания — вдруг вы сами их меняли (повернули фото, поправили документ). ' +
          'Когда убедитесь, что новые копии в порядке, эту папку можно удалить.' }
      : { title: `Скачать недостающие: ${fmt.files(count)}?`, ok: 'Вернуть в очередь',
        text: `Они вернутся в очередь${size}, и их можно будет сразу скачать. Если какие-то из них вы сами ` +
          'перенесли, удалили или разложили «Сортировкой», они скачаются ещё раз.' });
    if (!yes) return;
    const res = await App.run(btn, () => App.api.post('/api/verify/requeue', { source: name, what }));
    const data = (res && res.data) || {};
    if (res && res.ok) {
      const back = requeued[name] && requeued[name].at === at ? requeued[name] : { at, count: 0, moved: 0, left: {} };
      back.count += data.count || 0;
      back.moved += data.moved || 0;
      // Не переложенные копии (открыты в другой программе) остались в итоге — кнопку можно нажать ещё раз
      back.left[what] = data.kept || 0;
      requeued[name] = back;
      App.render();
    }
  });

  App.action('clean-pick', (box) => {
    if (box.checked) picked.add(box.dataset.path); else picked.delete(box.dataset.path);
    // В плитках не перерисовываем сетку: картинки не мигают
    const tile = box.closest ? box.closest('.tile') : null;
    if (tile) { tile.classList.toggle('on', box.checked); paintCleanBar(); return; }
    paintFiles();
    refocus('clean-pick', box.dataset.path);  // таблица перерисована — клавиатура не теряет строку
  });
  function refocus(action, path) {
    for (const el of document.querySelectorAll(`[data-action="${action}"]`)) {
      if (path === undefined || el.dataset.path === path) { el.focus(); return; }
    }
  }
  function syncGridPicked() {
    const bodyBox = byId('det-files-body');
    if (bodyBox && typeof bodyBox.querySelectorAll === 'function') {
      for (const box of bodyBox.querySelectorAll('input[data-action="clean-pick"]')) {
        const on = picked.has(box.dataset.path);
        box.checked = on;
        const tile = box.closest ? box.closest('.tile') : null;
        if (tile && tile.classList) tile.classList.toggle('on', on);
      }
      const pageBox = bodyBox.querySelector('input[data-action="clean-pick-page"]');
      if (pageBox) {
        const free = ((files.data || {}).items || []).filter((x) => !x.trashed);
        pageBox.checked = !!(free.length && free.every((x) => picked.has(x.path)));
      }
    }
    paintCleanBar();
  }

  App.action('clean-pick-shown', () => {
    const free = ((files.data || {}).items || []).filter((x) => !x.trashed);
    const all = free.every((x) => picked.has(x.path));
    for (const x of free) { if (all) picked.delete(x.path); else picked.add(x.path); }
    syncGridPicked();
  });
  App.action('files-view', (btn) => {
    view = btn.dataset.view === 'list' ? 'list' : 'grid';
    if (App.storage) App.storage.set(VIEW_KEY, view);
    else { try { localStorage.setItem(VIEW_KEY, view); } catch (e) { /* не запомнится — не страшно */ } }
    paintFiles();
  });

  // ── Просмотр фото крупно: стрелки листают страницу, отметка — та же, что на плитке ──
  function paintViewer() {
    const items = (files.data || {}).items || [];
    const x = items[viewerAt];
    const box = byId('det-viewer');
    if (!box) return;
    if (!x) { closeViewer(); return; }
    viewerPath = x.path || null;
    const wasHidden = box.classList && box.classList.contains ? box.classList.contains('hidden') : !viewerTrap;
    box.classList.remove('hidden');
    App.text(byId('det-viewer-cap'), [x.name, x.size ? fmt.bytes(x.size) : '', `${viewerAt + 1} из ${items.length}`]
      .filter(Boolean).join(' · '));
    App.html(byId('det-viewer-pic'), VIDEO_RE.test(x.name)
      ? `<div class="empty">${App.icon('video')}Видео можно посмотреть в папке скачивания, в «_unlim».</div>`
      : `<img alt="${esc(x.name)}" src="${thumbUrl(x, 'big')}" data-thumb="1">`);
    App.html(byId('det-viewer-actions'), x.trashed
      ? '<span class="small">Оригинал уже в Корзине Яндекса</span>'
      : `<button type="button" class="${picked.has(x.path) ? 'primary' : ''}" data-action="gallery-pick">${App.icon('trash')}${
        picked.has(x.path) ? 'Отмечено для Корзины' : 'Отметить для Корзины'}</button>`);
    if (wasHidden && !viewerTrap && App.trapFocus) {
      viewerTrap = App.trapFocus(box, closeViewer);
    }
  }
  function closeViewer() {
    viewerAt = -1;
    viewerPath = null;
    if (viewerTrap) {
      const release = viewerTrap;
      viewerTrap = null;
      release();
    }
    const box = byId('det-viewer');
    if (box) box.classList.add('hidden');
  }
  function stepViewer(step) {
    const n = ((files.data || {}).items || []).length;
    if (!n) return;
    viewerAt = (viewerAt + step + n) % n;
    paintViewer();
  }
  App.action('gallery-open', (btn) => { viewerAt = Number(btn.dataset.index) || 0; paintViewer(); });
  App.action('gallery-close', () => closeViewer());
  App.action('gallery-step', (btn) => stepViewer(Number(btn.dataset.step) || 1));
  App.action('gallery-pick', () => {
    const x = ((files.data || {}).items || [])[viewerAt];
    if (!x || x.trashed) return;
    if (picked.has(x.path)) picked.delete(x.path); else picked.add(x.path);
    syncGridPicked();
    paintViewer();
    const box = byId('det-viewer-actions');
    const pickBtn = box && typeof box.querySelector === 'function'
      ? box.querySelector('[data-action="gallery-pick"]')
      : null;
    if (pickBtn && typeof pickBtn.focus === 'function') pickBtn.focus();
  });
  App.action('clean-pick-page', (box) => {
    const free = ((files.data || {}).items || []).filter((x) => !x.trashed);
    for (const x of free) { if (box.checked) picked.add(x.path); else picked.delete(x.path); }
    paintFiles();
    refocus('clean-pick-page');
  });
  App.action('clean-pick-none', () => { picked.clear(); syncGridPicked(); });
  App.action('clean-choose', () => {
    files.status = 'downloaded';
    files.page = 1;
    paintFiles();
    loadFiles();
    scrollToFiles();
  });
  App.action('clean-start', async (btn) => {
    const all = btn.dataset.mode === 'all';
    const count = all ? Number(btn.dataset.count) || 0 : picked.size;
    const size = all && Number(btn.dataset.bytes) ? ` (${fmt.bytes(Number(btn.dataset.bytes))})` : '';
    const yes = await App.confirm({ danger: true, ok: 'Убрать в Корзину',
      title: all ? `Убрать в Корзину всё скачанное: ${fmt.files(count)}?` : `Убрать в Корзину: ${fmt.files(count)}?`,
      text: `Оригиналы${size} уйдут с Безлимита в Корзину Яндекса, копии на компьютере останутся. Программа тронет только ` +
        'файлы, которые лежат в папке скачивания целыми; остальные, и всё нескачанное, останутся на Безлимите. ' +
        'Вернуть файлы можно в Корзине веб-версии Диска, пока она не очищена.' });
    if (!yes) return;
    const res = await App.run(btn, () => App.api.post('/api/unlim/clean/start', all ? { all: true } : { ids: [...picked] }));
    if (res && res.ok) { picked.clear(); paintFiles(); }
  });
  App.action('clean-stop', async (btn) => {
    const yes = await App.confirm({ title: 'Остановить чистку?', ok: 'Остановить',
      text: 'Уже убранные файлы останутся в Корзине Яндекса и отмечены в списке. Остальные останутся на Безлимите.' });
    if (yes) App.run(btn, () => App.api.post('/api/unlim/clean/stop', {}));
  });

  function reloadDetailsLists(src) {
    loadProblems();
    loadFiles();
    if (src === 'disk') loadFolders();
  }

  App.action('ignore-file', async (btn) => {
    const src = btn.dataset.source || source;
    const filePath = btn.dataset.path || '';
    const name = btn.dataset.name || 'этот файл';
    const st = btn.dataset.state || 'failed';
    if (!filePath) return;
    const yes = await App.confirm(st === 'deferred'
      ? {
        title: `Забыть «${name}»?`,
        ok: 'Забыть файл',
        text: 'Этот файл сейчас ждёт ответа сервера Яндекса и может докачаться сам. Если забыть его, ' +
          'программа перестанет пытаться его скачать и не будет учитывать в процентах. Если передумаете, ' +
          'файл можно вернуть в очередь во вкладке «Не выбраны».',
      }
      : {
        title: `Забыть «${name}»?`,
        ok: 'Забыть файл',
        text: 'Программа перестанет пытаться скачать этот файл и уберёт его из ошибок — прогресс дойдёт до 100%, ' +
          'если других проблем нет. Если передумаете, его всегда можно вернуть в очередь во вкладке «Не выбраны».',
      });
    if (!yes) return;
    const res = await App.run(btn, () => App.api.post(`/api/${src}/ignore`, { mode: 'paths', paths: [filePath] }));
    if (res && res.ok) reloadDetailsLists(src);
  });

  App.action('ignore-bulk', async (btn) => {
    const src = btn.dataset.source || source;
    const mode = btn.dataset.mode === 'gone' ? 'gone' : 'all_failed';
    const count = Number(btn.dataset.count) || 0;
    const yes = await App.confirm(mode === 'gone'
      ? {
        title: `Забыть удалённые с Диска (${fmt.files(count)})?`,
        ok: 'Забыть файлы',
        text: 'Программа перестанет пытаться скачать файлы, которых больше нет на Диске, и уберёт их из ошибок. ' +
          'Если какой-то файл восстановите из Корзины Диска, его можно вернуть в очередь во вкладке «Не выбраны».',
      }
      : {
        title: `Забыть все не скачавшиеся (${fmt.files(count)})?`,
        ok: 'Забыть все',
        text: 'Программа перестанет пытаться скачать эти файлы и уберёт их из ошибок. ' +
          'Если передумаете, вернуть их в очередь можно во вкладке «Не выбраны».',
      });
    if (!yes) return;
    const res = await App.run(btn, () => App.api.post(`/api/${src}/ignore`, { mode }));
    if (res && res.ok) reloadDetailsLists(src);
  });

  App.action('unignore-file', async (btn) => {
    const src = btn.dataset.source || source;
    const filePath = btn.dataset.path || '';
    if (!filePath) return;
    const res = await App.run(btn, () => App.api.post(`/api/${src}/unignore`, { paths: [filePath] }));
    if (res && res.ok) reloadDetailsLists(src);
  });

  // Тот же путь, что «Обновить список» на Главной: с выбранными папками, и ход сбора виден на Главной
  App.action('details-relist', async (btn) => {
    const src = source;
    const yes = await App.confirm({ title: 'Собрать список файлов заново?', ok: 'Собрать',
      text: 'Программа заново спросит у Яндекса, какие файлы есть, и скачает новые. Скачанное не пропадёт и второй раз качаться не будет.' });
    if (yes) App.run(btn, () => App.api.post('/api/rescue/relist', { source: src }));
  });
})();
