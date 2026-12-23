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
      text: 'Сюда программа сложит всё, что скачает. Выберите диск, где хватит места, — подойдёт и внешний.', skip: '' },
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
    if (kind === 'folder') return !!(s.config && s.config.download_dir_set);
    return !!(s.cookies && s.cookies.ok);
  }

  function canSkipStep(st, s) {
    return !!(st && st.skip && (st.kind !== 'cookies' || isDone('token', s)));
  }

  function render() {
    const st = STEPS[step];
    const skipOk = canSkipStep(st, App.state.status);
    byId('setup-step').innerHTML = finished
      ? `<div class="card-head"><span class="icon-box ok">${App.icon('check')}</span><div class="grow"><h2>Всё готово</h2></div></div>
         <p class="lead">Нажмите кнопку — программа начнёт сохранять ваши файлы.
          Можно свернуть браузер, но не закрывайте чёрное окно программы.</p>
         <div class="row"><button type="button" class="primary big" data-action="setup-start">${App.icon('download')}Сохранить мои файлы</button>
           <button type="button" class="ghost big" data-action="create-shortcut">${App.icon('external')}Ярлык на рабочий стол</button></div>`
      : `<h2>Шаг ${step + 1}. ${st.title}</h2><p class="lead">${st.text}</p><div id="setup-access"></div>
         <div class="row step-nav">
           ${step > 0 ? `<button type="button" data-action="setup-back">${App.icon('back')}Назад</button>` : ''}
           <span class="spacer"></span>
           ${skipOk ? `<button type="button" class="link" id="setup-skip-btn" data-action="setup-next">${st.skip}</button>` : ''}
           <button type="button" id="setup-next-btn" data-action="setup-next" data-require="${st.kind}">Дальше${App.icon('arrow')}</button>
         </div>`;
    if (!finished) {
      App.Access.mount(byId('setup-access'), [st.kind], [st.kind], { buttons: false });
      if (App.state.status) App.Access.update(byId('setup-access'), App.state.status);
    }
    paintStepper(App.state.status);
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
          if (step < STEPS.length - 1) { step++; render(); } else { finished = true; render(); }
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
      }
      const box = byId('setup-access');
      if (box) App.Access.update(box, s);
    },
  };

  App.action('setup-next', (btn) => {
    cancelAdvance();
    const need = btn.dataset.require;
    if (need && !isDone(need, App.state.status)) {
      App.toast(need === 'folder' ? 'Сначала сохраните папку' : 'Сначала сохраните, или нажмите «пропустить»', 'err');
      return;
    }
    if (step < STEPS.length - 1) step++;
    else finished = true;
    render();
  });
  App.action('setup-back', () => { cancelAdvance(); if (step > 0) { step--; finished = false; render(); } });
  App.action('setup-goto', (el) => { cancelAdvance(); step = Number(el.dataset.step) || 0; finished = false; render(); });
  App.action('setup-start', async (btn) => {
    const res = await App.run(btn, () => App.api.post('/api/rescue/start'));
    if (res && res.ok) App.go('#/home');
  });
})();
