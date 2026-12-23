/* Настройка за 3 шага: ключ Диска → папка → Безлимит. Каждый шаг — строка «Доступа». */
(function () {
  'use strict';
  const App = window.App;
  const { byId } = App;

  const STEPS = [
    { kind: 'token', title: 'Ключ доступа к Диску',
      text: 'Ключ даёт программе право читать ваш Диск. Он хранится только на этом компьютере.',
      skip: 'У меня только Безлимит — пропустить' },
    { kind: 'folder', title: 'Папка для файлов',
      text: 'Сюда программа сложит всё, что скачает. Выберите диск, где хватит места, — подойдёт и внешний.',
      skip: 'Оставить папку downloads на этом диске — пропустить' },
    { kind: 'cookies', title: 'Безлимит (фото с телефона)',
      text: 'Фото, которые телефон загружал в безлимит, скачиваются по данным входа из браузера. Если безлимита нет — пропустите.',
      skip: 'Пропустить — качать только Диск' },
  ];
  let step = 0;
  let finished = false;
  let advanceTimer = null;

  function cancelAdvance() {
    clearTimeout(advanceTimer);
    advanceTimer = null;
  }

  function isDone(kind, s) {
    if (!s) return false;
    // Ключ переполненного Диска рабочий: настройка идёт дальше, а Главная объяснит, что нужна подписка
    if (kind === 'token') return !!(s.token && (s.token.ok || s.token.unreachable || s.token.overdraft));
    if (kind === 'folder') return !!(s.config && s.config.download_dir_set) || !!(s.settings && s.settings.portable);
    return !!(s.cookies && s.cookies.ok);
  }

  function canSkipStep(st, s) {
    if (!st || !st.skip) return false;
    if (st.kind === 'cookies') return isDone('token', s);
    if (st.kind === 'folder') return !!(s && s.settings && s.settings.portable);
    return true;
  }

  function render() {
    const st = STEPS[step];
    const s = App.state.status;
    const skipOk = canSkipStep(st, s);
    const isPortable = !!(s && s.settings && s.settings.portable);
    byId('setup-step').innerHTML = finished
      ? `<div class="card-head"><span class="icon-box ok">${App.icon('check')}</span><div class="grow"><h2>Всё готово</h2></div></div>
         ${isPortable ? `<div class="banner ok" style="margin-bottom:14px">${App.icon('check')}<span><b>Портативный режим включён</b>: файлы и настройки сохраняются на этом диске.</span></div>` : ''}
         <p class="lead">Нажмите кнопку — программа начнёт сохранять ваши файлы.
          Можно свернуть браузер, но не закрывайте чёрное окно программы.</p>
         <div class="row"><button type="button" class="primary big" data-action="setup-start">${App.icon('download')}Сохранить мои файлы</button>
           <button type="button" class="ghost big" data-action="create-shortcut">${App.icon('external')}Ярлык на рабочий стол</button></div>`
      : `<h2>Шаг ${step + 1}. ${st.title}</h2><p class="lead">${st.text}</p><div id="setup-access"></div>
         ${(st.kind === 'token' || st.kind === 'folder') ? `
           <div class="switch" style="margin-top:16px;border-top:1px solid var(--border);padding-top:14px">
             <div><b>Портативный режим</b>
               <p class="tiny">Хранить файлы, настройки и всё необходимое на этом накопителе (в папке downloads).
               Включите, если программа запущена с внешнего диска или флешки — отдельную папку выбирать не придётся.</p></div>
             <input type="checkbox" data-field="setup-opt-portable" data-action="setup-portable-toggle" aria-label="Портативный режим"${isPortable ? ' checked' : ''}>
           </div>` : ''}
         <div class="row step-nav">
           ${step > 0 ? `<button type="button" data-action="setup-back">${App.icon('back')}Назад</button>` : ''}
           <span class="spacer"></span>
           ${skipOk ? `<button type="button" class="link" id="setup-skip-btn" data-action="setup-next">${st.skip}</button>` : ''}
           <button type="button" id="setup-next-btn" data-action="setup-next" data-require="${st.kind}">Дальше${App.icon('arrow')}</button>
         </div>`;
    if (!finished) {
      App.Access.mount(byId('setup-access'), [st.kind], [st.kind], { buttons: false });
      if (s) App.Access.update(byId('setup-access'), s);
    }
    paintStepper(s);
  }

  let waitingStatus = false;

  function paintStepper(s) {
    const html = STEPS.map((st, i) => {
      const done = isDone(st.kind, s);
      const active = i === step && !finished;
      return `<button type="button" class="s ${active ? 'active' : ''} ${done ? 'done' : ''}" data-action="setup-goto" data-step="${i}"${active ? ' aria-current="step"' : ''}>
        <span class="n">${done ? App.icon('check') : i + 1}</span><b>${st.title}</b></button>`;
    }).join('');
    App.html(byId('setup-stepper'), html);
  }

  App.screens.setup = {
    mount(el) {
      el.innerHTML = `<a class="back" href="#/home">${App.icon('back')}На главную</a>
        <div class="page-head"><h1>Настройка за 3 шага</h1>
          <p>Один раз дайте программе доступ и выберите папку — это 3–5 минут. Всё хранится только на этом компьютере.</p></div>
        <div class="stepper" id="setup-stepper"></div>
        <div class="card" id="setup-step"></div>`;
      el.addEventListener('access-saved', (ev) => {
        cancelAdvance();
        const d = (ev && ev.detail) || {};
        const st = App.state.status || {};
        const hasWarn = !!(
          d.warn ||
          (st.free_space && st.free_space.fat) ||
          (st.rescue && st.rescue.space && st.rescue.space.short) ||
          (typeof el.querySelector === 'function' && el.querySelector('.banner.warn, .banner.action, .safety-note'))
        );
        if (hasWarn) return;
        advanceTimer = setTimeout(() => {
          advanceTimer = null;
          if (App.state.route !== 'setup') return;
          const nextStep = (step === 0 && isDone('folder', App.state.status)) ? 2 : (step + 1);
          if (nextStep < STEPS.length) { step = nextStep; render(); } else { finished = true; render(); }
        }, 900);
      });
    },
    show() {
      cancelAdvance();
      // Открываем первый ещё не сделанный шаг
      const s = App.state.status;
      finished = false;
      waitingStatus = !s;  // открыли сразу по адресу или нажали F5: что уже сделано, скажет первый статус
      const first = STEPS.findIndex((st) => !isDone(st.kind, s));
      step = first === -1 ? 0 : first;
      finished = first === -1 && !!s;
      render();
    },
    update(s) {
      if (waitingStatus) { App.screens.setup.show(); return; }
      paintStepper(s);
      if (!finished) {
        const st = STEPS[step];
        const skipOk = canSkipStep(st, s);
        const existing = byId('setup-skip-btn');
        const nextBtn = byId('setup-next-btn');
        if (existing && !skipOk) existing.remove();
        else if (!existing && skipOk && nextBtn && nextBtn.parentElement && typeof document.createElement === 'function') {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'link';
          btn.id = 'setup-skip-btn';
          btn.dataset.action = 'setup-next';
          btn.textContent = st.skip;
          nextBtn.parentElement.insertBefore(btn, nextBtn);
        }
        if (st.kind === 'token' || st.kind === 'folder') {
          const pInput = byId('setup-step').querySelector('[data-field="setup-opt-portable"]');
          if (pInput && s && s.settings && document.activeElement !== pInput) {
            pInput.checked = !!s.settings.portable;
          }
        }
      }
      const box = byId('setup-access');
      if (box) App.Access.update(box, s);
    },
  };

  App.action('setup-portable-toggle', async (input) => {
    const want = input.checked;
    const res = await App.run(input, () => App.api.post('/api/settings', { portable: want }));
    if (!res || res.ok === false) { input.checked = !want; return; }
    if (res.data && res.data.settings && App.state.status) {
      App.state.status.settings = res.data.settings;
      paintStepper(App.state.status);
      const st = STEPS[step];
      const skipOk = canSkipStep(st, App.state.status);
      const existing = byId('setup-skip-btn');
      const nextBtn = byId('setup-next-btn');
      if (existing && !skipOk) existing.remove();
      else if (!existing && skipOk && nextBtn && nextBtn.parentElement && typeof document.createElement === 'function') {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'link';
        btn.id = 'setup-skip-btn';
        btn.dataset.action = 'setup-next';
        btn.textContent = st.skip;
        nextBtn.parentElement.insertBefore(btn, nextBtn);
      }
    }
    App.toast(want
      ? 'Портативный режим включён: файлы будут в папке downloads на этом накопителе.'
      : 'Портативный режим выключен.', 'ok');
  });

  App.action('setup-next', (btn) => {
    cancelAdvance();
    const need = btn.dataset.require;
    if (need && !isDone(need, App.state.status)) {
      App.toast(need === 'folder' ? 'Сначала сохраните папку' : 'Сначала сохраните, или нажмите «пропустить»', 'err');
      return;
    }
    const nextStep = (step === 0 && isDone('folder', App.state.status)) ? 2 : (step + 1);
    if (nextStep < STEPS.length) step = nextStep;
    else finished = true;
    render();
  });
  App.action('setup-back', () => {
    cancelAdvance();
    const s = App.state.status;
    const prevStep = (step === 2 && isDone('folder', s) && !(s && s.config && s.config.download_dir_set)) ? 0 : (step - 1);
    if (prevStep >= 0) { step = prevStep; finished = false; render(); }
  });
  App.action('setup-goto', (el) => { cancelAdvance(); step = Number(el.dataset.step) || 0; finished = false; render(); });
  App.action('setup-start', async (btn) => {
    const res = await App.run(btn, () => App.api.post('/api/rescue/start'));
    if (res && res.ok) App.go('#/home');
  });
})();
