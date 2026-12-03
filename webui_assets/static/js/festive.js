/* Новогодняя графика «Зимний вечер»: снег на canvas позади карточек, опушка с ёлками и снеговиком,
   ёлка с игрушками поддержавших на экране «Поддержать». Всё локально, без картинок-файлов.
   Сезон, приветствие и выключатель живут в core.js (App.festive); здесь только рисование.
   Движение описано в app.css и включается только при data-festive="on". */
(function () {
  'use strict';
  const App = window.App;
  if (!App || !App.festive) return;
  const { esc, fmt, byId } = App;

  // ── Снег: один canvas под содержимым (z-index:-1), виден в промежутках между карточками ──
  const motionQuery = window.matchMedia ? matchMedia('(prefers-reduced-motion: reduce)') : null;
  const festiveOn = () => document.documentElement.getAttribute('data-festive') === 'on';
  // «Меньше движения» в системе: снежинки нарисованы, но стоят на месте
  const still = () => !!(motionQuery && motionQuery.matches);

  let ctx = null;
  let raf = 0;
  let flakes = [];
  let w = 0;
  let h = 0;
  let last = 0;

  function resize(canvas) {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    w = window.innerWidth;
    h = window.innerHeight;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const count = Math.max(40, Math.min(110, Math.round((w * h) / 14000)));
    flakes = Array.from({ length: count }, () => {
      const depth = Math.random();  // 0 — далёкая мелкая снежинка, 1 — близкая крупная
      return {
        x: Math.random() * w, y: Math.random() * h, r: 1 + depth * 2.4,
        vy: 14 + depth * 26, sway: 6 + depth * 14, phase: Math.random() * 6.28, alpha: 0.35 + depth * 0.45,
      };
    });
  }

  function draw(dt) {
    ctx.clearRect(0, 0, w, h);
    // На светлом фоне белый снег не виден — там он серо-голубой
    ctx.fillStyle = App.theme.get() === 'dark' ? '#ffffff' : '#8a9ecc';
    for (const f of flakes) {
      f.phase += dt;
      f.y += f.vy * dt;
      f.x += Math.sin(f.phase) * f.sway * dt;
      if (f.y > h + 4) { f.y = -4; f.x = Math.random() * w; }
      ctx.globalAlpha = f.alpha;
      ctx.beginPath();
      ctx.arc(f.x, f.y, f.r, 0, 6.2832);
      ctx.fill();
    }
    ctx.globalAlpha = 1;
  }

  function frame(ts) {
    raf = 0;
    if (!festiveOn() || still() || document.hidden) return;
    draw(last ? Math.min(0.05, (ts - last) / 1000) : 0.016);
    last = ts;
    raf = requestAnimationFrame(frame);
  }

  function syncCanvas() {
    const canvas = byId('festive-canvas');
    if (!canvas || typeof canvas.getContext !== 'function' || typeof requestAnimationFrame !== 'function') return;
    ctx = ctx || canvas.getContext('2d');
    if (!ctx) return;
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
    if (!festiveOn()) { ctx.clearRect(0, 0, w, h); return; }
    // Окно могли растянуть, пока снег был выключен
    if (!flakes.length || w !== window.innerWidth || h !== window.innerHeight) resize(canvas);
    draw(0);
    if (!still() && !document.hidden) { last = 0; raf = requestAnimationFrame(frame); }
  }

  // ── Графика ──
  const STAR = 'M0-8 2-2.75 7.6-2.5 3.2 1 4.7 6.5 0 3.4-4.7 6.5-3.2 1-7.6-2.5-2-2.75Z';
  // Огонёк: ореол и лампочка; цвет и сдвиг мерцания задаёт класс fx-c0…fx-c3
  const light = (x, y, i) =>
    `<g class="fx-l fx-c${i % 4}" transform="translate(${x} ${y})"><circle r="6.5" opacity=".22"/><circle r="2.8"/></g>`;
  const FIR_LIGHTS = [[-13, -70], [9, -73], [-21, -43], [1, -47], [20, -42], [-29, -14], [-9, -19], [13, -15], [31, -13]];

  // Ёлка высотой около 110 единиц, основание ствола в точке (x, y). lit — с огоньками и звездой
  function fir(x, y, scale, lit) {
    const top = lit
      ? `<g transform="translate(0 -104)"><path class="fx-star" d="${STAR}"/></g>${FIR_LIGHTS.map(([lx, ly], i) => light(lx, ly, i)).join('')}`
      : '<path class="fx-snowcap" d="M0-102 9-88Q4-91 0-87Q-4-91-9-88Z"/>';
    return `<g${lit ? '' : ' class="fx-far"'} transform="translate(${x} ${y}) scale(${scale})">
      <rect class="fx-trunk" x="-4" y="-10" width="8" height="12" rx="2"/>
      <path class="fx-fir fx-fir-3" d="M0-56 42-8H-42Z"/>
      <path class="fx-fir fx-fir-2" d="M0-80 32-38H-32Z"/>
      <path class="fx-fir fx-fir-1" d="M0-100 22-66H-22Z"/>${top}</g>`;
  }

  function snowman(x, y) {
    return `<g transform="translate(${x} ${y})">
      <circle class="fx-sm-body" cy="-20" r="21"/>
      <circle class="fx-sm-body" cy="-51" r="15"/>
      <path class="fx-sm-arm" d="M-18-30-36-42M-30-38-35-32"/>
      <g class="fx-sm-wave"><path class="fx-sm-arm" d="M18-30 36-46M30-41 37-38M32-43 33-50"/></g>
      <path class="fx-scarf" d="M-13-41Q0-34 13-41L12-35Q0-28-12-35ZM6-36 12-22 6-21 2-34Z"/>
      <rect class="fx-hat" x="-13" y="-67" width="26" height="4" rx="2"/>
      <rect class="fx-hat" x="-9" y="-83" width="18" height="17" rx="2"/>
      <rect class="fx-hat-band" x="-9" y="-71" width="18" height="4"/>
      <circle class="fx-coal" cx="-5" cy="-55" r="1.6"/><circle class="fx-coal" cx="5" cy="-55" r="1.6"/>
      <path class="fx-nose" d="M0-52 11-49.5 0-47Z"/>
      <circle class="fx-coal" cy="-27" r="1.8"/><circle class="fx-coal" cy="-17" r="1.8"/>
    </g>`;
  }

  // Опушка внизу экрана. На узком экране видна только середина (slice): ёлка, подарки и снеговик
  function sceneSvg() {
    return `<svg class="fx-scene" viewBox="0 0 1200 150" preserveAspectRatio="xMidYMax slice" aria-hidden="true" focusable="false">
      <path class="fx-hill-back" d="M0 104C180 70 380 96 600 84S1010 58 1200 96V150H0Z"/>
      ${fir(92, 94, 0.5)}${fir(300, 89, 0.42)}${fir(930, 75, 0.46)}${fir(1130, 88, 0.55)}
      <path class="fx-hill" d="M0 128C240 100 460 134 700 118S1040 104 1200 124V151H0Z"/>
      ${fir(170, 121, 0.9, true)}${fir(470, 126, 1, true)}${fir(770, 117, 0.62, true)}${fir(1020, 112, 0.9, true)}
      <g transform="translate(510 110)"><rect class="fx-gift-a" width="18" height="14" rx="2"/><rect class="fx-ribbon" x="7.5" width="3" height="14"/></g>
      <g transform="translate(533 114)"><rect class="fx-gift-b" width="13" height="10" rx="2"/><rect class="fx-ribbon" x="5" width="3" height="10"/></g>
      ${snowman(640, 124)}
    </svg>`;
  }

  function miniTreeSvg() {
    return `<svg class="fx-mini-tree" viewBox="0 0 36 36" aria-hidden="true" focusable="false">
      <rect class="fx-trunk" x="16" y="27" width="4" height="5" rx="1"/>
      <path class="fx-fir fx-fir-3" d="M18 17 28 28H8Z"/>
      <path class="fx-fir fx-fir-2" d="M18 11 25 21H11Z"/>
      <path class="fx-fir fx-fir-1" d="M18 6 23 14H13Z"/>
      <g transform="translate(18 5) scale(.5)"><path class="fx-star" d="${STAR}"/></g>
      <circle class="fx-l fx-c0" cx="15.5" cy="17.5" r="1.5"/><circle class="fx-l fx-c1" cx="21" cy="19" r="1.5"/>
      <circle class="fx-l fx-c2" cx="13.5" cy="24.5" r="1.5"/><circle class="fx-l fx-c3" cx="19" cy="24" r="1.5"/>
      <circle class="fx-l fx-c1" cx="23.5" cy="25" r="1.5"/>
    </svg>`;
  }

  // ── Ёлка с игрушками поддержавших (экран «Поддержать») ──
  // Ярусы большой ёлки в viewBox 280×300: [вершина y, основание y, полуширина основания, игрушек в ряду]
  const TREE_W = 280;
  const TREE_H = 300;
  const TIERS = [[44, 108, 46, 2], [84, 160, 66, 3], [130, 214, 86, 3], [176, 266, 104, 4]];
  // Места считаются по ширине яруса, поэтому игрушки всегда висят на ветках
  const SLOTS = TIERS.flatMap(([apex, base, half, n]) => {
    const y = base - 16;
    const reach = (half * (y - apex)) / (base - apex) - 14;
    return Array.from({ length: n }, (_, k) => ({
      left: (((TREE_W / 2 - reach + (2 * reach * k) / (n - 1)) / TREE_W) * 100).toFixed(1),
      top: (((y + (k % 2 ? 5 : -3)) / TREE_H) * 100).toFixed(1),
    }));
  });

  let treeItems = [];

  function communityTreeHtml(seasonItems, totalSeason) {
    treeItems = (seasonItems || []).slice(0, SLOTS.length);
    const shown = treeItems.length;
    const total = Math.max(shown, Number(totalSeason) || 0);
    const hung = SLOTS.map((slot, i) => {
      const pos = `style="left:${slot.left}%;top:${slot.top}%"`;
      const item = treeItems[i];
      if (item) {
        const tip = esc(`${item.name}${item.amount != null ? ` · ${App.money(item.amount, item.currency)}` : ''}`);
        return `<button type="button" class="tree-ornament fx-c${i % 4}" ${pos} data-action="tree-ornament" data-idx="${i}" title="${tip}" aria-label="${tip}">${esc(App.initials(item.name))}</button>`;
      }
      if (i === shown) {
        return `<button type="button" class="tree-ornament empty" ${pos} data-action="tree-ornament" data-idx="-1" title="Ваше место на ёлке" aria-label="Ваше место на ёлке">+</button>`;
      }
      return `<span class="tree-light fx-l fx-c${i % 4}" ${pos}></span>`;
    }).join('');
    const toys = (n) => `${fmt.num(n)} ${fmt.plural(n, 'игрушка', 'игрушки', 'игрушек')}`;
    let caption = 'Ёлка ждёт первую игрушку. Нажмите «+», чтобы узнать, как повесить свою';
    if (total > shown) caption = `В этом сезоне проект поддержали ${fmt.num(total)} раз, на ёлке поместилось ${toys(shown)}. Нажмите на любую`;
    else if (shown) caption = `На ёлке уже ${toys(shown)} от тех, кто поддержал проект. Нажмите на любую`;
    return `<div class="season-tree-card">
      <div class="season-tree-stage">
        <svg class="season-tree-svg" viewBox="0 0 ${TREE_W} ${TREE_H}" aria-hidden="true" focusable="false">
          <path class="fx-hill" d="M24 284C70 262 210 262 256 284 210 297 70 297 24 284Z"/>
          <rect class="fx-trunk" x="129" y="258" width="22" height="24" rx="4"/>
          <path class="fx-fir fx-fir-4" d="M140 176 244 266H36Z"/>
          <path class="fx-fir fx-fir-3" d="M140 130 226 214H54Z"/>
          <path class="fx-fir fx-fir-2" d="M140 84 206 160H74Z"/>
          <path class="fx-fir fx-fir-1" d="M140 44 186 108H94Z"/>
          <g transform="translate(58 262)"><rect class="fx-gift-a" width="30" height="22" rx="3"/><rect class="fx-ribbon" x="13" width="4" height="22"/></g>
          <g transform="translate(194 266)"><rect class="fx-gift-b" width="24" height="18" rx="3"/><rect class="fx-ribbon" x="10" width="4" height="18"/></g>
          <g transform="translate(140 32) scale(2.2)"><path class="fx-star" d="${STAR}"/></g>
        </svg>
        ${hung}
      </div>
      <div class="season-tree-caption" id="support-tree-caption" aria-live="polite">${esc(caption)}</div>
    </div>`;
  }

  App.festive.art = { sceneSvg, miniTreeSvg, communityTreeHtml };
  App.festive.syncCanvas = syncCanvas;

  App.action('tree-ornament', (el) => {
    const cap = byId('support-tree-caption');
    const item = treeItems[Number(el.dataset.idx)];
    if (item) {
      const sum = item.amount != null ? ` (${App.money(item.amount, item.currency)})` : '';
      const text = `${item.name}${sum}${item.message ? ` — «${item.message}»` : ' — спасибо за поддержку к Новому году!'}`;
      if (cap) App.text(cap, text);
      App.toast(text, 'ok', 4200);
      return;
    }
    if (cap) App.text(cap, 'Свободное место на ёлке. После доната здесь появится игрушка с вашим именем.');
    App.toast('Нажмите «Поддержать на DonationAlerts» — и ваша игрушка появится на ёлке', 'ok', 4200);
    const btn = byId('support-donate');
    if (btn && btn.classList) {
      btn.classList.add('festive-pulse');
      setTimeout(() => btn.classList.remove('festive-pulse'), 1500);
    }
  });

  if (typeof window.addEventListener === 'function') window.addEventListener('resize', syncCanvas);
  if (typeof document.addEventListener === 'function') document.addEventListener('visibilitychange', syncCanvas);
  if (motionQuery && typeof motionQuery.addEventListener === 'function') motionQuery.addEventListener('change', syncCanvas);
})();
