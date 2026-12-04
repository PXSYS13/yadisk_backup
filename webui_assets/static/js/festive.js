/* Новогодние интерактивные слои:
   - фон (#festive-canvas) рисует App.festiveGL (шейдер неба и снега) — здесь только запуск и остановка;
   - редкий снег поверх страницы (#festive-front): CSS-анимации без работы скрипта;
   - верхняя гирлянда (#garland-svg) на всю ширину правее меню: цветные SVG-лампочки и цветомузыка —
     десять узоров в такт, пружинное покачивание, а по нажатию мелодия колокольчиками (Web Audio)
     с огнями под каждую ноту;
   - на широких экранах в свободных полях по бокам от колонки (#garland-drops) висят нити с бегущими
     огоньками и стеклянные шары: шар качается от курсора и звенит по нажатию;
   - снежки (#snowball-canvas): 3D-дуга, осколки, морозные трещины-дендриты на стекле;
   - зимняя SVG-графика: сугробы и ельник в конце экрана, звезда в сайдбаре, ёлка сообщества в «Поддержать».
   Украшения двигаются всегда, когда включены кнопкой в программе: системная настройка
   «меньше движения» их не останавливает (иначе на Windows с выключенными эффектами анимации
   праздник выглядел застывшей картинкой). Остановить всё можно кнопкой «Убрать снег и гирлянду». */
(function () {
  'use strict';
  const App = window.App;
  if (!App || !App.festive) return;
  const { esc, fmt, byId } = App;

  const festiveOn = () => {
    const root = document.documentElement;
    return !!(root && typeof root.getAttribute === 'function' && root.getAttribute('data-festive') === 'on');
  };

  // ── Звук гирлянды (Web Audio API, без внешних файлов) ──
  const SOUND_KEY = 'yadisk-garland-sound';
  const CHIME_NOTES = [1046.5, 1174.7, 1318.5, 1568.0, 1760.0, 2093.0];
  let audioCtx = null;
  let audioUnlocked = false;
  let soundMem = null;

  function garlandSoundOn() {
    try { return localStorage.getItem(SOUND_KEY) !== 'off'; }
    catch { return soundMem !== 'off'; }
  }

  function syncGarlandSoundBtn() {
    const btn = byId('garland-sound');
    if (!btn || !App.html) return;
    const on = garlandSoundOn();
    const label = on ? 'Выключить звон гирлянды' : 'Включить звон гирлянды';
    App.html(btn, App.icon(on ? 'volume' : 'volume-off'));
    if (typeof btn.setAttribute === 'function') {
      btn.setAttribute('aria-label', label);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
    btn.title = label;
  }

  function unlockAudio() {
    if (!garlandSoundOn()) return null;
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    if (!audioCtx) {
      try { audioCtx = new AC(); } catch { return null; }
    }
    if (audioCtx.state === 'suspended' && typeof audioCtx.resume === 'function') {
      audioCtx.resume().catch(() => {});
    }
    audioUnlocked = true;
    return audioCtx;
  }

  function playChime(idx, intensity, fromUserClick) {
    if (!garlandSoundOn() || !festiveOn()) return;
    if (!audioUnlocked && !fromUserClick) return;
    const ctx = fromUserClick ? unlockAudio() : audioCtx;
    if (!ctx || ctx.state === 'suspended') return;
    try {
      const now = ctx.currentTime;
      const freq = CHIME_NOTES[Math.abs(idx) % CHIME_NOTES.length];
      const vol = Math.min(0.045, Math.max(0.008, (intensity || 0.7) * 0.036));
      const master = ctx.createGain();
      master.gain.setValueAtTime(0.0001, now);
      master.gain.exponentialRampToValueAtTime(vol, now + 0.012);
      master.gain.exponentialRampToValueAtTime(0.0001, now + 0.75);
      master.connect(ctx.destination);

      const osc1 = ctx.createOscillator();
      osc1.type = 'sine';
      osc1.frequency.setValueAtTime(freq, now);
      osc1.connect(master);
      osc1.start(now);
      osc1.stop(now + 0.78);

      const overGain = ctx.createGain();
      overGain.gain.setValueAtTime(0.22, now);
      overGain.connect(master);
      const osc2 = ctx.createOscillator();
      osc2.type = 'sine';
      osc2.frequency.setValueAtTime(freq * 2.75, now);
      osc2.connect(overGain);
      osc2.start(now);
      osc2.stop(now + 0.45);
    } catch { /* игнор в окружении без AudioContext */ }
  }

  // Нота мелодии: основной тон и три обертона с быстрым затуханием — звук музыкальной шкатулки
  function bell(ctx, out, when, freq, len) {
    const g = ctx.createGain();
    g.gain.setValueAtTime(0.0001, when);
    g.gain.exponentialRampToValueAtTime(0.085, when + 0.01);
    g.gain.exponentialRampToValueAtTime(0.0001, when + len);
    g.connect(out);
    for (const [mult, vol, part] of [[1, 1, 1], [2, 0.38, 0.6], [3.01, 0.13, 0.35], [5.4, 0.05, 0.18]]) {
      const pg = ctx.createGain();
      pg.gain.setValueAtTime(vol, when);
      pg.gain.exponentialRampToValueAtTime(0.0001, when + len * part);
      pg.connect(g);
      const osc = ctx.createOscillator();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(freq * mult, when);
      osc.connect(pg);
      osc.start(when);
      osc.stop(when + len * part + 0.02);
    }
  }

  function toggleGarlandSound() {
    const next = !garlandSoundOn();
    soundMem = next ? 'on' : 'off';
    try { localStorage.setItem(SOUND_KEY, next ? 'on' : 'off'); } catch { /* игнор */ }
    syncGarlandSoundBtn();
    if (!next) stopTune();
    if (next) {
      unlockAudio();
      playChime(2, 0.75, true);
      App.toast('Звон гирлянды включён', 'ok', 2200);
    } else {
      App.toast('Звон гирлянды выключен', 'ok', 2200);
    }
  }

  // ── SVG-гирлянда (#garland-svg): цветные лампочки, режимы мигания, пружинное качание и бегущая волна ──
  // core — раскалённая середина, glow — цвет стекла и ореола, deep — тёмный край стекла
  const BULB_PALETTE = [
    { core: '#fff6d8', glow: '#ffc24d', deep: '#b9781a', rgb: '255,194,77' },
    { core: '#ffe1dc', glow: '#ff5f6d', deep: '#9c1b31', rgb: '255,95,109' },
    { core: '#ffffff', glow: '#ffeec9', deep: '#c9a45c', rgb: '255,238,201' },
    { core: '#dcffee', glow: '#35d69a', deep: '#0e7353', rgb: '53,214,154' },
    { core: '#e6f5ff', glow: '#5fb4ff', deep: '#1d68b8', rgb: '95,180,255' },
  ];

  // Стеклянные шары в боковых полях: c1 — блик, c2 — цвет стекла, c3 — тень, glow — отсвет вокруг
  const ORN_PALETTE = [
    { c1: '#ffa3ad', c2: '#d42a48', c3: '#6d0f24', glow: '255,95,109' },
    { c1: '#ffeab0', c2: '#e0a437', c3: '#7a4c0c', glow: '255,194,77' },
    { c1: '#a8f5d6', c2: '#1fa87a', c3: '#0a4a37', glow: '53,214,154' },
    { c1: '#c4e2ff', c2: '#3d8fe6', c3: '#12407c', glow: '95,180,255' },
    { c1: '#ffffff', c2: '#d5deec', c3: '#7b89a1', glow: '226,236,250' },
  ];
  const DROP_PATTERN = [1, 0.52, 0.8, 0.4, 0.92, 0.62]; // длины соседних нитей, как у «сосулек»
  const MIN_GUTTER = 96; // поле уже этого остаётся пустым

  let gRaf = 0;
  let gW = 0;
  let gH = 90;
  let gBulbs = [];
  let gSprings = [];
  let gSwingEls = [];
  let gHaloEls = [];
  let gOffEls = [];
  let gShown = [];
  let gTurn = [];
  let gFrameNo = 0;
  let gEnergy = 0;
  let gLit = [];
  let gFlashLvl = [];
  let gTune = null;
  let gTuneIdx = 0;
  let gNextGust = 12;
  let gClock = 0;
  let gLastTs = 0;
  let gWave = null;
  let gWelcomed = false;
  let gTimer = 0;
  let gInView = true;
  let gObs = null;
  let gSceneObs = null;
  let sceneInView = true;
  let gRect = null;
  let gKey = '';
  let gSizeObs = null;
  let gOrns = [];
  let gOrnSprings = [];
  let gOrnEls = [];
  let gOrnReach = 0;
  let gDropsEl = null;
  let gDropPulse = 0;
  let gDropLevel = 1;
  let gDropShown = { level: -1 };
  let vpW = window.innerWidth || 1280;
  let vpH = window.innerHeight || 800;
  const gPointer = { prevX: null, lastChimeAt: 0 };

  function updateGarlandRect() {
    const svg = byId('garland-svg');
    if (svg && typeof svg.getBoundingClientRect === 'function') {
      gRect = svg.getBoundingClientRect();
    } else {
      gRect = null;
    }
    return gRect;
  }

  // Высота провода в точке x: он провисает дугами между крючками
  function wireY(x, padL, span, swags, sag) {
    const t = Math.max(0, Math.min(swags - 0.000001, (x - padL) / span)) % 1;
    return 5 + 4 * sag * t * (1 - t);
  }

  // gutterL и gutterR — свободные поля слева и справа от колонки с содержимым (0 на обычном экране)
  function makeGarlandGeometry(width, height, gutterL = 0, gutterR = 0) {
    const spacing = 58;
    const swags = Math.max(2, Math.min(12, Math.round(width / 290)));
    const padL = Math.min(6, width / 12);
    const padR = padL + 38; // в правом углу кнопка звука: провод кончается до неё
    const usable = Math.max(1, width - padL - padR);
    const span = usable / swags;
    const sag = height < 80 ? 20 : 31;
    const anchors = Array.from({ length: swags + 1 }, (_, i) => padL + i * span);
    const wire = anchors.slice(0, -1).map((x) =>
      `M${x.toFixed(2)} 5Q${(x + span / 2).toFixed(2)} ${5 + sag * 2} ${(x + span).toFixed(2)} 5`
    ).join(' ');
    const samples = Math.max(1, Math.ceil(usable / 3));
    const strand = Array.from({ length: samples + 1 }, (_, i) => {
      const x = padL + (usable * i) / samples;
      const y = wireY(x, padL, span, swags, sag) + Math.sin((x * Math.PI) / 9) * 0.65;
      return `${i === 0 ? 'M' : 'L'}${x.toFixed(2)} ${y.toFixed(2)}`;
    }).join(' ');
    const count = Math.max(1, Math.floor(usable / spacing));
    const offset = padL + (usable - (count - 1) * spacing) / 2;
    const bulbs = Array.from({ length: count }, (_, i) => {
      const x = offset + i * spacing;
      return { x, y: wireY(x, padL, span, swags, sag), lead: 5 + (i % 3) * 2 };
    });

    // Боковые поля: между лампочками висят нити с огоньками, каждая третья — шар.
    // Чем дальше от колонки, тем длиннее: по краям окна получается занавес
    const drops = [];
    const orns = [];
    const maxLen = Math.max(120, Math.min(300, vpH * 0.34));
    const zones = [];
    if (gutterL >= MIN_GUTTER) zones.push({ lo: 18, hi: gutterL - 34, edge: gutterL, size: gutterL, side: -1 });
    if (gutterR >= MIN_GUTTER) zones.push({ lo: width - gutterR + 34, hi: width - padR - 10, edge: width - gutterR, size: gutterR, side: 1 });
    for (const zone of zones) {
      const slots = [];
      for (let i = 0; i + 1 < bulbs.length; i++) {
        const x = (bulbs[i].x + bulbs[i + 1].x) / 2;
        if (x >= zone.lo && x <= zone.hi) slots.push(x);
      }
      if (zone.side < 0) slots.reverse(); // счёт идёт от колонки наружу
      slots.forEach((x, j) => {
        const u = Math.min(1, Math.abs(x - zone.edge) / zone.size);
        const env = 0.3 + 0.7 * Math.pow(u, 1.15);
        const y = wireY(x, padL, span, swags, sag);
        if (j % 3 === 1) {
          const k = orns.length;
          orns.push({
            x, y,
            len: Math.round(46 + maxLen * 0.5 * env * (0.7 + (0.3 * ((k * 3) % 4)) / 3)),
            size: 24 + ((k * 5) % 4) * 3,
            tone: (k * 2 + (zone.side > 0 ? 1 : 0)) % ORN_PALETTE.length,
          });
        } else {
          const raw = 30 + maxLen * env * DROP_PATTERN[(j + (zone.side > 0 ? 2 : 0)) % DROP_PATTERN.length];
          // Длина кратна шагу огоньков: последний не обрезается пополам
          drops.push({ x, y, len: 10 + 19 * Math.max(2, Math.round((raw - 10) / 19)) });
        }
      });
    }
    return { wire, strand, anchors, bulbs, drops, orns };
  }

  function buildGarlandSvg(width, height, gutterL = 0, gutterR = 0) {
    const svg = byId('garland-svg');
    if (!svg) return false;
    const geom = makeGarlandGeometry(width, height, gutterL, gutterR);
    gBulbs = geom.bulbs;
    gSprings = gBulbs.map(() => ({ angle: 0, velocity: 0, boost: 0 }));

    if (typeof svg.setAttribute === 'function') {
      svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
      svg.setAttribute('preserveAspectRatio', 'none');
    }

    const defs =
      '<defs>' +
      '<linearGradient id="g-cap" x1="0" y1="0" x2="1" y2="1">' +
      '<stop offset="0" stop-color="#4c3f35"/><stop offset=".5" stop-color="#2b2420"/><stop offset="1" stop-color="#1a1512"/>' +
      '</linearGradient>' +
      BULB_PALETTE.map((c, i) =>
        `<radialGradient id="g-glass-${i}" gradientUnits="userSpaceOnUse" cx="-1.5" cy="18" r="13" fx="-1.5" fy="17">` +
        `<stop offset="0" stop-color="${c.core}"/><stop offset=".5" stop-color="${c.glow}"/><stop offset="1" stop-color="${c.deep}"/>` +
        '</radialGradient>'
      ).join('') +
      '</defs>';

    const hooks = geom.anchors.map((x) =>
      `<path class="garland-hook" d="M${(x - 2.5).toFixed(2)} 1v3a2.5 2.5 0 0 0 5 0V1"/>`
    ).join('');

    const GLASS = 'M-3.1 7.5C-4.2 11.5-7.8 16-7.3 22.5C-6.9 27.8-3.2 31 0 31C3.2 31 6.9 27.8 7.3 22.5C7.8 16 4.2 11.5 3.1 7.5Z';
    const bulbsMarkup = gBulbs.map((b, i) => {
      const pIdx = i % BULB_PALETTE.length;
      return `<g transform="translate(${b.x.toFixed(2)} ${b.y.toFixed(2)})">` +
        `<g data-g-swing="${i}" class="garland-swing">` +
        `<path class="garland-lead" d="M0 0v${b.lead}"/>` +
        `<g transform="translate(0 ${b.lead})">` +
        '<rect class="garland-cap" x="-3.6" y="-1" width="7.2" height="8.5" rx="1.5" fill="url(#g-cap)"/>' +
        '<path class="garland-cap-thread" d="M-2.8 1h5.6M-2.8 3h5.6M-2.8 5h5.6"/>' +
        `<path class="garland-glass" d="${GLASS}" fill="url(#g-glass-${pIdx})" stroke="${BULB_PALETTE[pIdx].deep}"/>` +
        '<path class="garland-filament" d="M-2 11.5-1.1 21 0 17.5 1.1 21 2 11.5"/>' +
        `<path data-g-off="${i}" class="garland-off" d="${GLASS}"/>` +
        '<path class="garland-specular" d="M-4.6 15.5Q-5.6 20.5-3.5 25.5"/>' +
        '<ellipse class="garland-bulb-hit" cx="0" cy="17" rx="22" ry="24"><title>Нажмите — гирлянда сыграет мелодию</title></ellipse>' +
        '</g></g></g>';
    }).join('');

    svg.innerHTML = defs +
      `<path class="garland-wire" d="${geom.wire}"/>` +
      `<path class="garland-strand" d="${geom.strand}"/>` +
      `<path class="garland-wire-hit" d="${geom.wire}"/>` +
      hooks + bulbsMarkup;

    gSwingEls = typeof svg.querySelectorAll === 'function' ? Array.from(svg.querySelectorAll('[data-g-swing]')) : [];
    // Ореолы — отдельные HTML-слои под лампочками: их прозрачность меняет видеокарта без перерисовки гирлянды
    const glow = byId('garland-glow');
    gHaloEls = [];
    if (glow) {
      glow.innerHTML = gBulbs.map((b, i) => {
        const rgb = BULB_PALETTE[i % BULB_PALETTE.length].rgb;
        return `<i style="left:${b.x.toFixed(1)}px;top:${(b.y + b.lead + 20).toFixed(1)}px;` +
          `background:radial-gradient(closest-side,rgba(${rgb},.62),rgba(${rgb},.2) 36%,rgba(${rgb},0))"></i>`;
      }).join('');
      if (typeof glow.querySelectorAll === 'function') gHaloEls = Array.from(glow.querySelectorAll('i'));
    }
    gOffEls = typeof svg.querySelectorAll === 'function' ? Array.from(svg.querySelectorAll('[data-g-off]')) : [];
    gShown = gBulbs.map(() => ({ halo: -1, off: -1 }));
    gTurn = [];
    gLit = gBulbs.map(() => 0.6);
    gFlashLvl = gBulbs.map(() => 0);

    // Украшения боковых полей — HTML-слои: бег огоньков и лёгкое покачивание ведёт сам браузер
    const decor = byId('garland-drops');
    gOrns = geom.orns;
    gOrnSprings = gOrns.map((o) => ({ angle: 0, velocity: 0, live: false, stiff: 2400 / Math.max(60, o.len) }));
    gOrnEls = [];
    gOrnReach = gOrns.reduce((max, o) => Math.max(max, o.y + o.len + o.size + 24), 0);
    gDropsEl = decor || null;
    gDropShown = { level: -1 };
    gDropLevel = 1;
    if (decor) {
      if (decor.style) decor.style.opacity = '';
      decor.innerHTML = geom.drops.map((d, i) => {
        const run = 2.4 + ((i * 37) % 10) * 0.19 + d.len / 170;
        return `<i class="gd" style="left:${d.x.toFixed(1)}px;top:${d.y.toFixed(1)}px;height:${d.len}px;--h:${d.len - 16}px;` +
          `--d:${(2.6 + ((i * 13) % 7) * 0.34).toFixed(2)}s;--r:${run.toFixed(2)}s;--w:-${((i * 1.37) % run).toFixed(2)}s"><b></b></i>`;
      }).join('') + gOrns.map((o, k) => {
        const tone = ORN_PALETTE[o.tone];
        return `<i class="go" data-g-orn="${k}" style="left:${o.x.toFixed(1)}px;top:${o.y.toFixed(1)}px;--len:${o.len}px;--sz:${o.size}px;` +
          `--c1:${tone.c1};--c2:${tone.c2};--c3:${tone.c3};--cg:rgba(${tone.glow},.5);` +
          `--d:${(4.6 + (k % 4) * 0.7).toFixed(1)}s;--w:-${((k * 1.9) % 5).toFixed(1)}s">` +
          '<span><em></em><b title="Нажмите — шар зазвенит"></b></span></i>';
      }).join('');
      if (typeof decor.querySelectorAll === 'function') gOrnEls = Array.from(decor.querySelectorAll('[data-g-orn]'));
    }
    return true;
  }

  // Свободные поля по бокам от колонки с содержимым. Они есть только на широких экранах
  function measureGutters(hostRect) {
    const main = typeof document.querySelector === 'function' ? document.querySelector('.main') : null;
    if (!hostRect || !(hostRect.width > 0) || !main || typeof main.getBoundingClientRect !== 'function') return [0, 0];
    const m = main.getBoundingClientRect();
    if (!m || !(m.width > 0)) return [0, 0];
    const snap = (v) => Math.max(0, Math.round(v / 4) * 4);
    return [snap(m.left - hostRect.left), snap(hostRect.left + hostRect.width - m.left - m.width)];
  }

  function resizeGarland() {
    const svg = byId('garland-svg');
    if (!svg) return false;
    const host = byId('garland');
    const hostRect = host && typeof host.getBoundingClientRect === 'function' ? host.getBoundingClientRect() : null;
    const width = Math.max(320, Math.round((hostRect && hostRect.width) || (vpW - 260)));
    const height = Math.max(60, Math.round((hostRect && hostRect.height) || (vpW <= 1023 ? 74 : 90)));
    const [gutterL, gutterR] = measureGutters(hostRect);
    const key = `${width}x${height}:${gutterL}:${gutterR}:${Math.round(vpH / 60)}`;
    if (gKey !== key || !gBulbs.length) {
      gKey = key;
      gW = width;
      gH = height;
      buildGarlandSvg(width, height, gutterL, gutterR);
    }
    updateGarlandRect();
    return true;
  }

  function resetGarland() {
    for (let i = 0; i < gSwingEls.length; i++) {
      if (gSwingEls[i] && gSwingEls[i].style) gSwingEls[i].style.transform = 'rotate(0deg)';
    }
    gTurn = [];
    for (let i = 0; i < gHaloEls.length; i++) {
      if (gHaloEls[i] && gHaloEls[i].style) gHaloEls[i].style.opacity = '.8';
    }
    for (let i = 0; i < gOffEls.length; i++) {
      if (gOffEls[i] && gOffEls[i].style) gOffEls[i].style.opacity = '.06';
    }
    for (let i = 0; i < gShown.length; i++) {
      gShown[i].halo = -1;
      gShown[i].off = -1;
    }
    for (let i = 0; i < gSprings.length; i++) {
      gSprings[i].angle = 0;
      gSprings[i].velocity = 0;
      gSprings[i].boost = 0;
    }
    for (let i = 0; i < gLit.length; i++) {
      gLit[i] = 0.6;
      gFlashLvl[i] = 0;
    }
    for (let k = 0; k < gOrnSprings.length; k++) {
      gOrnSprings[k].angle = 0;
      gOrnSprings[k].velocity = 0;
      gOrnSprings[k].live = false;
      if (gOrnEls[k] && gOrnEls[k].style) gOrnEls[k].style.transform = '';
    }
    gDropLevel = 1;
    gDropShown.level = -1;
    if (gDropsEl && gDropsEl.style) gDropsEl.style.opacity = '';
    gWave = null;
    gPointer.prevX = null;
  }

  function stopGarlandRaf() {
    if (gRaf && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(gRaf);
    clearTimeout(gTimer);
    gTimer = 0;
    gRaf = 0;
    gLastTs = 0;
  }

  function wakeGarland() {
    if (!gRaf && !gTimer && festiveOn() && !document.hidden && gInView && typeof requestAnimationFrame === 'function') {
      gLastTs = 0;
      gRaf = requestAnimationFrame(garlandFrame);
    } else if (!gRaf && gTimer && festiveOn() && !document.hidden && gInView && typeof requestAnimationFrame === 'function') {
      clearTimeout(gTimer);
      gTimer = 0;
      gLastTs = 0;
      gRaf = requestAnimationFrame(garlandFrame);
    }
  }

  function ringGarland(fromUser = false) {
    if (!festiveOn()) return;
    if (fromUser && garlandSoundOn()) unlockAudio();
    if (document.hidden || !gInView) return;
    gWave = { start: gClock, nextChime: 0 };
    wakeGarland();
  }

  // ── Цветомузыка: узор меняется каждые восемь шагов. Шаг не чаще двух раз в секунду — без резких вспышек ──
  const BEAT_SEC = 0.55;
  const FRAME_MS = 100 / 3; // общий с небом шаг кадров
  const PATTERN_STEPS = 8;
  const DIM = 0.1;

  // Постоянная «случайность» для искр: одна и та же лампочка на одном шаге горит одинаково
  function sparkle(a, b) {
    const v = Math.sin(a * 127.1 + b * 311.7) * 43758.5453;
    return v - Math.floor(v);
  }

  // Узоры идут по кругу. Каждый получает номер лампочки i из n, шаг, долю шага и время, отдаёт яркость 0…1
  const PATTERNS = [
    // мерцание вразнобой
    (i, n, step, frac, t) => 0.6 + 0.4 * Math.sin(t * 1.15 + i * 2.4),
    // бегущие огни
    (i, n, step) => ((((i - step) % 3) + 3) % 3 === 0 ? 1 : DIM),
    // цвета по очереди
    (i, n, step) => (i % BULB_PALETTE.length === step % BULB_PALETTE.length ? 1 : DIM),
    // плавная волна
    (i, n, step, frac, t) => {
      const v = 0.5 + 0.5 * Math.sin(t * 1.7 - i * 0.55);
      return DIM + (1 - DIM) * v * v;
    },
    // через одну
    (i, n, step) => ((i + step) % 2 === 0 ? 1 : DIM),
    // гирлянда загорается слева направо
    (i, n, step, frac) => (i <= (((step % PATTERN_STEPS) + frac) / (PATTERN_STEPS - 1)) * n ? 1 : DIM),
    // общий пульс в такт
    (i, n, step, frac) => 0.3 + 0.7 * Math.exp(-frac * 3),
    // огонёк бегает туда и обратно
    (i, n, step, frac) => {
      const k = (((step % PATTERN_STEPS) + frac) / PATTERN_STEPS) * 2;
      const pos = (k <= 1 ? k : 2 - k) * (n - 1);
      return DIM + (1 - DIM) * Math.exp(-((i - pos) * (i - pos)) / 3.5);
    },
    // искры
    (i, n, step) => (sparkle(i, step) > 0.56 ? 1 : DIM + 0.05),
    // кольца от середины к краям
    (i, n, step, frac) => {
      const half = (n - 1) / 2;
      const d = Math.abs(i - half) - (((step % 4) + frac) / 4) * (half + 1.5);
      return DIM + (1 - DIM) * Math.exp(-(d * d) / 2.2);
    },
  ];

  function showLevel(i, n, t) {
    const beat = t / BEAT_SEC;
    const step = Math.floor(beat);
    const pattern = PATTERNS[Math.floor(step / PATTERN_STEPS) % PATTERNS.length];
    return Math.max(0, Math.min(1, pattern(i, n, step, beat - step, t)));
  }

  // ── Мелодии: [нота MIDI и длительность в долях]. Все три — народные или давно в общественном достоянии ──
  const TUNES = [
    {
      name: 'Jingle Bells', beat: 0.29,
      notes: [[76, 1], [76, 1], [76, 2], [76, 1], [76, 1], [76, 2], [76, 1], [79, 1], [72, 1.5], [74, 0.5], [76, 4],
        [77, 1], [77, 1], [77, 1.5], [77, 0.5], [77, 1], [76, 1], [76, 1], [76, 0.5], [76, 0.5], [79, 1], [79, 1], [77, 1], [74, 1], [72, 4]],
    },
    {
      name: 'We Wish You a Merry Christmas', beat: 0.36,
      notes: [[74, 1], [79, 1], [79, 0.5], [81, 0.5], [79, 0.5], [78, 0.5], [76, 1], [76, 1], [76, 1],
        [81, 1], [81, 0.5], [83, 0.5], [81, 0.5], [79, 0.5], [78, 1], [74, 1], [74, 1],
        [83, 1], [83, 0.5], [84, 0.5], [83, 0.5], [81, 0.5], [79, 1], [76, 1], [74, 0.5], [74, 0.5],
        [76, 1], [81, 1], [78, 1], [79, 3]],
    },
    {
      name: 'Щедрик', beat: 0.27,
      notes: [[82, 1], [81, 0.5], [82, 0.5], [79, 1], [82, 1], [81, 0.5], [82, 0.5], [79, 1],
        [82, 1], [81, 0.5], [82, 0.5], [79, 1], [82, 1], [81, 0.5], [82, 0.5], [79, 1],
        [86, 1], [84, 0.5], [86, 0.5], [82, 1], [86, 1], [84, 0.5], [86, 0.5], [82, 1],
        [82, 1], [81, 0.5], [82, 0.5], [79, 1], [82, 1], [81, 0.5], [82, 0.5], [79, 3]],
    },
  ];

  function stopTune() {
    const tune = gTune;
    gTune = null;
    if (!tune || !tune.bus || !tune.ctx) return;
    try {
      tune.bus.gain.setTargetAtTime(0.0001, tune.ctx.currentTime, 0.03);
      setTimeout(() => { try { tune.bus.disconnect(); } catch { /* уже отключён */ } }, 400);
    } catch { /* игнор */ }
  }

  // Следующая мелодия по кругу. Без звука огни играют её молча — по своим часам
  function startTune() {
    const tune = TUNES[gTuneIdx % TUNES.length];
    gTuneIdx += 1;
    let at = 0;
    const notes = tune.notes.map(([midi, beats]) => {
      const note = { at, midi, len: beats * tune.beat };
      at += note.len;
      return note;
    });
    const pitches = tune.notes.map((nt) => nt[0]);
    const ctx = garlandSoundOn() ? unlockAudio() : null;
    let bus = null;
    let startAudio = 0;
    if (ctx) {
      try {
        bus = ctx.createGain();
        bus.gain.setValueAtTime(1, ctx.currentTime);
        bus.connect(ctx.destination);
        startAudio = ctx.currentTime + 0.09;
        for (const note of notes) {
          bell(ctx, bus, startAudio + note.at, 440 * Math.pow(2, (note.midi - 69) / 12), Math.max(0.5, Math.min(1.7, note.len * 1.8 + 0.35)));
        }
      } catch { bus = null; }
    }
    gTune = {
      name: tune.name, notes, end: at, idx: 0,
      lo: Math.min(...pitches), hi: Math.max(...pitches),
      bus, ctx: bus ? ctx : null, startAudio, startClock: gClock + 0.09, startedAt: gClock,
    };
    gDropPulse = 1;
    wakeGarland();
    return gTune;
  }

  // Нажатие на гирлянду: мелодия начинается, второе нажатие её останавливает
  function toggleTune() {
    if (!festiveOn()) return;
    if (gTune) {
      stopTune();
      return;
    }
    const tune = startTune();
    App.toast(tune.ctx
      ? `Гирлянда играет «${tune.name}». Нажмите на неё ещё раз, чтобы остановить`
      : 'Цветомузыка без звука. Звук включает кнопка с динамиком справа от гирлянды', 'ok', 3600);
  }

  // Нота зажигает «свою» лампочку с соседями и один цвет целиком. Цвет меняется с каждой нотой:
  // повтор одной ноты всё равно переливается
  function flashNote(midi, n) {
    const span = Math.max(1, gTune.hi - gTune.lo);
    const centre = Math.round(((midi - gTune.lo) / span) * (n - 1));
    const colour = (centre + gTune.idx) % BULB_PALETTE.length;
    for (let i = 0; i < n; i++) {
      const d = Math.abs(i - centre);
      const v = d === 0 ? 1 : d === 1 ? 0.8 : i % BULB_PALETTE.length === colour ? 0.62 : 0;
      if (v > gFlashLvl[i]) gFlashLvl[i] = v;
    }
    if (App.festiveGL && typeof App.festiveGL.pulse === 'function') App.festiveGL.pulse(0.8);
    gDropPulse = 1; // занавес из огоньков вспыхивает вместе с нотой
  }

  // Пишем в стиль только заметное изменение: лишняя запись — лишний пересчёт стилей
  function setOpacity(el, shown, key, value, step = 0.012) {
    if (!el || !el.style || Math.abs(shown[key] - value) < step) return;
    shown[key] = value;
    el.style.opacity = value.toFixed(3);
  }

  // Небо и гирлянда просыпаются по общей сетке времени (30 раз в секунду) и попадают в один кадр браузера:
  // иначе два независимых таймера будили бы страницу до 60 раз в секунду
  function gridDelay() {
    const now = typeof performance !== 'undefined' && performance.now ? performance.now() : Date.now();
    let wait = FRAME_MS - (now % FRAME_MS);
    // Кадр пришёл чуть раньше точки сетки (так бывает на мониторах 120 Гц и выше): ждём следующую точку.
    // Иначе в каждый шаг попадало бы по два кадра
    if (wait < 10) wait += FRAME_MS;
    return Math.max(4, wait - 6);
  }

  function garlandFrame(ts) {
    gRaf = 0;
    if (!festiveOn() || document.hidden || !gInView) {
      if (!festiveOn()) resetGarland();
      return;
    }
    const dt = gLastTs ? Math.min(0.05, Math.max(0.001, (ts - gLastTs) / 1000)) : 0.016;
    gLastTs = ts;
    gClock += dt;
    const t = gClock;
    const n = gSwingEls.length;

    const currentWave = gWave;
    const wavePos = currentWave ? (t - currentWave.start) / 0.08 : -100;
    const waveIdx = Math.floor(wavePos);
    if (currentWave && waveIdx >= currentWave.nextChime) {
      for (let idx = currentWave.nextChime; idx <= Math.min(waveIdx, n - 1); idx++) {
        if (!gTune && garlandSoundOn() && audioCtx && audioCtx.state === 'running') playChime(idx, 0.75, false);
      }
      currentWave.nextChime = waveIdx + 1;
    }

    // Мелодия: ноты, время которых подошло, зажигают лампочки
    let tuneOn = false;
    if (gTune) {
      // Браузер так и не дал звук: мелодию доигрывают одни огни по своим часам
      if (gTune.ctx && gTune.ctx.state !== 'running' && t - gTune.startedAt > 0.7) {
        const bus = gTune.bus;
        try { bus.disconnect(); } catch { /* уже отключён */ }
        gTune.ctx = null;
        gTune.bus = null;
        gTune.startClock = t;
      }
      const pos = gTune.ctx ? gTune.ctx.currentTime - gTune.startAudio : t - gTune.startClock;
      while (gTune.idx < gTune.notes.length && gTune.notes[gTune.idx].at <= pos) {
        const note = gTune.notes[gTune.idx];
        gTune.idx += 1;
        if (pos - note.at < 0.3) flashNote(note.midi, n);
      }
      if (pos > gTune.end + 1.1) stopTune();
      else tuneOn = true;
    }

    // Изредка по гирлянде проходит сквозняк
    if (t > gNextGust) {
      gNextGust = t + 14 + Math.random() * 16;
      const push = (Math.random() < 0.5 ? -1 : 1) * (12 + Math.random() * 10);
      for (let i = 0; i < gSprings.length; i++) gSprings[i].velocity += push * (0.7 + (i % 4) * 0.12);
    }

    let springEnergy = 0;
    gFrameNo += 1;
    const writeTurn = gEnergy > 0.05 || gFrameNo % 2 === 0;
    const decay = Math.exp(-dt * 5);
    const flashDecay = Math.exp(-dt * 4.2);
    const attack = 1 - Math.exp(-dt * 22);
    const release = 1 - Math.exp(-dt * 6);
    for (let i = 0; i < n; i++) {
      const s = gSprings[i];
      s.velocity += (-48 * s.angle - 6.5 * s.velocity) * dt;
      s.angle += s.velocity * dt;
      s.boost *= decay;
      springEnergy += Math.abs(s.angle) + Math.abs(s.velocity) + s.boost;

      const ambient = Math.sin((t * Math.PI * 2) / (3.2 + (i % 5) * 0.4) + i * 1.31) * (2 + (i % 3) * 0.35);
      const turn = ambient + s.angle;
      const shownTurn = gTurn[i];
      if (writeTurn && gSwingEls[i] && gSwingEls[i].style && (shownTurn === undefined || Math.abs(shownTurn - turn) > 0.12)) {
        gTurn[i] = turn;
        gSwingEls[i].style.transform = `rotate(${turn.toFixed(2)}deg)`;
      }

      // Лампа накаливания: разгорается быстро и гаснет медленнее
      gFlashLvl[i] *= flashDecay;
      const target = tuneOn ? Math.max(DIM, gFlashLvl[i]) : showLevel(i, n, t);
      gLit[i] += (target - gLit[i]) * (target > gLit[i] ? attack : release);
      const bright = currentWave ? Math.max(0, 1 - Math.abs(wavePos - i) / 1.7) : 0;
      const lit = Math.min(1, gLit[i] + bright * 0.6 + s.boost * 0.5);
      const shown = gShown[i];
      if (shown) {
        setOpacity(gHaloEls[i], shown, 'halo', 0.04 + 0.96 * lit * lit);
        setOpacity(gOffEls[i], shown, 'off', (1 - lit) * 0.6, 0.03);
      }
    }

    // Шары на нитях: длинная нить качается медленнее. В покое их двигает только CSS.
    // Их энергия считается отдельно: качающийся шар не заставляет переписывать наклон всех лампочек
    let ornEnergy = 0;
    for (let k = 0; k < gOrnSprings.length; k++) {
      const s = gOrnSprings[k];
      if (!s.live) continue;
      s.velocity += (-s.stiff * s.angle - 1.6 * s.velocity) * dt;
      s.angle += s.velocity * dt;
      const el = gOrnEls[k];
      const energy = Math.abs(s.angle) + Math.abs(s.velocity) * 0.15;
      if (energy < 0.12) {
        s.live = false;
        s.angle = 0;
        s.velocity = 0;
        if (el && el.style) el.style.transform = '';
      } else {
        ornEnergy += energy;
        if (el && el.style) el.style.transform = `rotate(${s.angle.toFixed(2)}deg)`;
      }
    }

    // Занавес из огоньков: под мелодию притухает и вспыхивает на каждую ноту
    if (gDropsEl && gDropsEl.style) {
      if (tuneOn) {
        gDropPulse *= Math.exp(-dt * 3.6);
        gDropLevel = 0.42 + 0.58 * gDropPulse;
      } else {
        gDropLevel += (1 - gDropLevel) * (1 - Math.exp(-dt * 4));
      }
      if (!tuneOn && gDropLevel > 0.985) {
        if (gDropShown.level !== -1) {
          gDropShown.level = -1;
          gDropsEl.style.opacity = '';
        }
      } else {
        setOpacity(gDropsEl, gDropShown, 'level', gDropLevel);
      }
    }

    gEnergy = springEnergy;
    if (currentWave && wavePos > n + 3) gWave = null;

    // Пока лампы или шары качаются — каждый кадр экрана. В покое хватает ~30 кадров в секунду
    if (gWave || springEnergy > 0.05 || ornEnergy > 0) {
      gRaf = requestAnimationFrame(garlandFrame);
    } else if (!gTimer) {
      gTimer = setTimeout(() => {
        gTimer = 0;
        if (!gRaf && festiveOn() && !document.hidden && gInView) {
          gRaf = requestAnimationFrame(garlandFrame);
        }
      }, gridDelay());
    }
  }

  // Лёгкий порыв: лампы покачиваются (смена экрана, открытие страницы)
  function swayGarland(power) {
    if (!festiveOn() || !gSprings.length) return;
    const impulse = (Number(power) || 1.6) * 8;
    for (let i = 0; i < gSprings.length; i++) {
      gSprings[i].velocity = Math.max(-65, Math.min(65, gSprings[i].velocity + impulse * (1 + (i % 3) * 0.15)));
    }
    for (let k = 0; k < gOrnSprings.length; k++) {
      gOrnSprings[k].velocity = Math.max(-150, Math.min(150, gOrnSprings[k].velocity + impulse * (1.1 + (k % 3) * 0.25)));
      gOrnSprings[k].live = true;
    }
    wakeGarland();
  }

  function syncSceneMotion() {
    const scene = byId('festive-scene');
    if (!scene || typeof scene.setAttribute !== 'function') return;
    const run = festiveOn() && !document.hidden && sceneInView;
    scene.setAttribute('data-running', run ? 'true' : 'false');
    if (!gSceneObs && typeof IntersectionObserver !== 'undefined') {
      gSceneObs = new IntersectionObserver((entries) => {
        const entry = entries[entries.length - 1];
        sceneInView = !entry || entry.isIntersecting;
        const sc = byId('festive-scene');
        if (sc && typeof sc.setAttribute === 'function') {
          sc.setAttribute('data-running', festiveOn() && !document.hidden && sceneInView ? 'true' : 'false');
        }
      }, { threshold: 0 });
      gSceneObs.observe(scene);
    }
  }

  function syncGarland() {
    if (!festiveOn()) {
      stopGarlandRaf();
      resetGarland();
      return;
    }
    if (!gObs && typeof IntersectionObserver !== 'undefined') {
      const host = byId('garland');
      if (host) {
        gObs = new IntersectionObserver((entries) => {
          const entry = entries[entries.length - 1];
          gInView = !entry || entry.isIntersecting;
          if (gInView) syncGarland();
          else stopGarlandRaf();
        }, { threshold: 0 });
        gObs.observe(host);
      }
    }
    if (!gSizeObs && typeof ResizeObserver !== 'undefined') {
      const host = byId('garland');
      if (host) {
        // Ширина полосы меняется и без события resize: например когда у страницы появляется полоса прокрутки
        gSizeObs = new ResizeObserver(() => { if (festiveOn()) resizeGarland(); });
        gSizeObs.observe(host);
      }
    }
    if (!resizeGarland()) return;
    if (document.hidden || !gInView) {
      stopGarlandRaf();
      return;
    }
    wakeGarland();
    if (!gWelcomed) {
      // Страницу только открыли: гирлянда качнулась навстречу; в новогоднюю ночь и 1 января — три залпа искр
      gWelcomed = true;
      swayGarland(2.2);
      const d = new Date();
      if ((d.getMonth() === 11 && d.getDate() === 31) || (d.getMonth() === 0 && d.getDate() === 1)) {
        for (const ms of [400, 900, 1500]) setTimeout(burst, ms);
      }
    }
  }

  // ── Редкий снег поверх страницы (#festive-front): положение и скорость задаём раз. Дальше его двигает сам браузер ──
  let frontKey = '';
  function syncFront() {
    const box = byId('festive-front');
    if (!box) return;
    if (!festiveOn()) {
      if (frontKey) {
        frontKey = '';
        box.innerHTML = '';
      }
      return;
    }
    const count = Math.max(8, Math.min(26, Math.round((vpW * vpH) / 70000)));
    const key = String(count);
    if (frontKey === key) return;
    frontKey = key;
    let seed = 20261231;
    const rnd = () => {
      seed = (seed * 1103515245 + 12345) % 2147483648;
      return seed / 2147483648;
    };
    let html = '';
    for (let i = 0; i < count; i++) {
      const crystal = i % 4 === 0;
      const size = crystal ? 11 + rnd() * 6 : 3 + rnd() * 4.5;
      const dur = (crystal ? 15 : 10) + rnd() * 11;
      html += `<i style="left:${(rnd() * 100).toFixed(1)}%;--s:${size.toFixed(1)}px;--o:${(crystal ? 0.42 : 0.3 + rnd() * 0.36).toFixed(2)};` +
        `--d:${dur.toFixed(1)}s;--w:${(-rnd() * dur).toFixed(1)}s;--dx:${((rnd() - 0.5) * 180).toFixed(0)}px">` +
        `<b${crystal ? ' class="c"' : ''}>${crystal ? App.icon('snowflake') : ''}</b></i>`;
    }
    box.innerHTML = html;
  }

  // ── Интерактивные снежки и золотые искры на #snowball-canvas (0% CPU в покое) ──
  let sbCtx = null;
  let sbRaf = 0;
  let sbLast = 0;
  let sbW = 0;
  let sbH = 0;
  let snowballs = [];
  let sbParticles = [];
  let splats = [];
  let shockwaves = [];
  let snowballsThrown = 0;

  function ensureSnowballCanvas() {
    const canvas = byId('snowball-canvas');
    if (!canvas || typeof canvas.getContext !== 'function' || typeof requestAnimationFrame !== 'function') return null;
    sbCtx = sbCtx || canvas.getContext('2d');
    if (!sbCtx) return null;
    const dpr = Math.min(window.devicePixelRatio || 1, 1.25);
    const cw = vpW || window.innerWidth || 1280;
    const ch = vpH || window.innerHeight || 800;
    if (sbW !== cw || sbH !== ch || canvas.width !== Math.round(cw * dpr)) {
      sbW = cw;
      sbH = ch;
      canvas.width = Math.round(cw * dpr);
      canvas.height = Math.round(ch * dpr);
      sbCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    return sbCtx;
  }

  function setSnowballLayerActive(on) {
    const canvas = byId('snowball-canvas');
    if (canvas && canvas.classList) canvas.classList.toggle('active', !!on);
  }

  function kickSnowballLoop() {
    if (!sbRaf && !document.hidden && typeof requestAnimationFrame === 'function' && ensureSnowballCanvas()) {
      setSnowballLayerActive(true);
      sbLast = 0;
      sbRaf = requestAnimationFrame(sbFrame);
    }
  }

  function updateSnowballBadge() {
    const btn = byId('side-snowball');
    if (!btn || !App.html) return;
    const sub = snowballsThrown > 0 ? `Брошено: ${snowballsThrown}` : 'По экрану';
    App.html(btn, `<span class="ico">${App.icon('snowflake')}</span><span class="fx-text"><b>Кинуть снежок</b><span>${esc(sub)}</span></span>`);
  }

  // Процедурные ветвящиеся ледяные трещины-дендриты и тающие капли конденсата
  function makeSplat(x, y, baseR) {
    const rayCount = 7 + (Math.floor(Math.random() * 3));
    const branches = Array.from({ length: rayCount }, (_, i) => {
      const a = (Math.PI * 2 * i) / rayCount + (Math.random() - 0.5) * 0.38;
      const len = baseR * (1.25 + Math.random() * 1.15);
      const mid = len * (0.42 + Math.random() * 0.22);
      const sideSign = Math.random() > 0.5 ? 1 : -1;
      const subAngle1 = a + sideSign * (0.46 + Math.random() * 0.22);
      const subAngle2 = a - sideSign * (0.48 + Math.random() * 0.2);
      return {
        a,
        len,
        mid,
        subAngle1,
        subLen1: len * (0.34 + Math.random() * 0.2),
        mid2: len * 0.68,
        subAngle2,
        subLen2: len * (0.24 + Math.random() * 0.16),
      };
    });
    const drops = Array.from({ length: 4 }, () => ({
      dx: (Math.random() - 0.5) * baseR * 1.4,
      dy: (Math.random() - 0.2) * baseR * 0.9,
      len: 0,
      speed: 3.5 + Math.random() * 5,
      r: 1.4 + Math.random() * 1.6,
    }));
    splats.push({ x, y, r: baseR * 1.55, branches, drops, life: 4.0, maxLife: 4.0 });
    if (splats.length > 18) splats.shift();
  }

  function impactSnowball(x, y, r) {
    const dark = App.theme.get() === 'dark';
    makeSplat(x, y, r * 1.18);
    shockwaves.push({ x, y, r: r * 0.55, maxR: r * 4.6, life: 0.44, maxLife: 0.44 });
    const cols = dark
      ? ['#ffffff', '#e0f2fe', '#bae6fd', '#f1dca7']
      : ['#ffffff', '#bae6fd', '#60a5fa', '#cbd5e1'];
    for (let i = 0; i < 32; i++) {
      const a = Math.random() * Math.PI * 2;
      const spd = 70 + Math.random() * 220;
      const life = 0.42 + Math.random() * 0.58;
      sbParticles.push({
        x, y,
        vx: Math.cos(a) * spd,
        vy: Math.sin(a) * spd - 75,
        r: 1.4 + Math.random() * 3.0,
        color: cols[i % cols.length],
        life, maxLife: life,
        grav: 300,
      });
    }
    snowballsThrown += 1;
    updateSnowballBadge();
    if (snowballsThrown === 5 || snowballsThrown === 15 || snowballsThrown === 30) {
      App.toast(`Снежный залп: уже ${snowballsThrown} снежков!`, 'ok', 2800);
    }
  }

  function throwSnowball(tx, ty, opts) {
    if (!festiveOn()) return;
    if (!ensureSnowballCanvas()) return;
    const cw = sbW || window.innerWidth || 1280;
    const ch = sbH || window.innerHeight || 800;
    const targetX = typeof tx === 'number' ? tx : cw * (0.28 + Math.random() * 0.44);
    const targetY = typeof ty === 'number' ? ty : ch * (0.20 + Math.random() * 0.48);
    const fromLeft = opts && opts.fromSide ? opts.fromSide === 'left' : snowballsThrown % 2 === 0;
    const sx = opts && typeof opts.sx === 'number' ? opts.sx : (fromLeft ? cw * 0.14 : cw * 0.88);
    const sy = opts && typeof opts.sy === 'number' ? opts.sy : ch + 26;
    const dist = Math.hypot(targetX - sx, targetY - sy);
    const dur = Math.max(0.34, Math.min(0.48, 0.28 + dist / 3000));
    snowballs.push({
      sx, sy, tx: targetX, ty: targetY,
      t: 0, dur,
      arc: Math.min(180, Math.max(65, dist * 0.23)),
      r: 12.5 + Math.random() * 4.5,
      crumbAt: 0,
    });
    kickSnowballLoop();
  }

  function snowballSalvo() {
    if (!festiveOn()) return;
    const cw = window.innerWidth || 1280;
    const ch = window.innerHeight || 800;
    const btn = byId('side-snowball');
    let sx = cw * 0.16;
    let sy = ch - 90;
    if (btn && typeof btn.getBoundingClientRect === 'function') {
      const rect = btn.getBoundingClientRect();
      if (rect.width > 0) {
        sx = rect.left + rect.width * 0.5;
        sy = rect.top + rect.height * 0.5;
      }
    }
    throwSnowball(cw * (0.34 + Math.random() * 0.18), ch * (0.24 + Math.random() * 0.22), { sx, sy });
    setTimeout(() => {
      if (festiveOn()) {
        throwSnowball(cw * (0.56 + Math.random() * 0.22), ch * (0.30 + Math.random() * 0.26), { fromSide: 'right' });
      }
    }, 170);
  }

  function emitSparks(x, y, cols, count) {
    if (!festiveOn() || !ensureSnowballCanvas()) return;
    for (let i = 0; i < count; i++) {
      const a = (Math.PI * 2 * i) / count + Math.random() * 0.35;
      const spd = 38 + Math.random() * 88;
      const life = 0.30 + Math.random() * 0.32;
      sbParticles.push({
        x, y, vx: Math.cos(a) * spd, vy: Math.sin(a) * spd - 28,
        r: 1.2 + Math.random() * 1.7, color: cols[i % cols.length], life, maxLife: life, grav: 160,
      });
    }
    kickSnowballLoop();
  }

  function clickSparks(x, y) {
    emitSparks(x, y, ['#f1dca7', '#e0f2fe', '#ffffff', '#e6cc92'], 11);
  }

  function burst() {
    if (!festiveOn()) return;
    const cw = sbW || window.innerWidth || 1280;
    const ch = sbH || window.innerHeight || 800;
    emitSparks(
      cw * (0.34 + Math.random() * 0.32),
      Math.min(220, ch * 0.25),
      ['#f7dfa8', '#e6cc92', '#bae6fd', '#fff1d0', '#99f6e4'],
      28,
    );
  }

  function sbDraw(dt) {
    if (!sbCtx) return;
    sbCtx.clearRect(0, 0, sbW, sbH);
    const dark = App.theme.get() === 'dark';

    // Морозный узор на стекле: полупрозрачный иней + ветвящиеся дендриты + капли таяния
    if (splats.length) {
      const aliveSplats = [];
      for (const sp of splats) {
        sp.life -= dt;
        if (sp.life <= 0) continue;
        const k = Math.min(1, sp.life / 1.35);
        sbCtx.save();

        // Радиальная ледяная дымка
        const frost = sbCtx.createRadialGradient(sp.x, sp.y, 1, sp.x, sp.y, sp.r * 1.25);
        frost.addColorStop(0, dark ? `rgba(224,242,254,${(0.32 * k).toFixed(3)})` : `rgba(255,255,255,${(0.65 * k).toFixed(3)})`);
        frost.addColorStop(0.45, dark ? `rgba(186,230,253,${(0.14 * k).toFixed(3)})` : `rgba(148,184,224,${(0.28 * k).toFixed(3)})`);
        frost.addColorStop(1, 'rgba(186,230,253,0)');
        sbCtx.fillStyle = frost;
        sbCtx.beginPath();
        sbCtx.arc(sp.x, sp.y, sp.r * 1.25, 0, 6.2832);
        sbCtx.fill();

        // Ветвящиеся ледяные трещины-дендриты
        sbCtx.strokeStyle = dark ? `rgba(240,249,255,${(0.68 * k).toFixed(3)})` : `rgba(71,115,168,${(0.55 * k).toFixed(3)})`;
        sbCtx.lineWidth = 1.2;
        sbCtx.lineCap = 'round';
        sbCtx.beginPath();
        for (const b of sp.branches) {
          const ex = sp.x + Math.cos(b.a) * b.len;
          const ey = sp.y + Math.sin(b.a) * b.len;
          sbCtx.moveTo(sp.x, sp.y);
          sbCtx.lineTo(ex, ey);

          const mx1 = sp.x + Math.cos(b.a) * b.mid;
          const my1 = sp.y + Math.sin(b.a) * b.mid;
          sbCtx.moveTo(mx1, my1);
          sbCtx.lineTo(mx1 + Math.cos(b.subAngle1) * b.subLen1, my1 + Math.sin(b.subAngle1) * b.subLen1);

          const mx2 = sp.x + Math.cos(b.a) * b.mid2;
          const my2 = sp.y + Math.sin(b.a) * b.mid2;
          sbCtx.moveTo(mx2, my2);
          sbCtx.lineTo(mx2 + Math.cos(b.subAngle2) * b.subLen2, my2 + Math.sin(b.subAngle2) * b.subLen2);
        }
        sbCtx.stroke();

        // Кристаллическое ядро + капли тающего конденсата
        sbCtx.fillStyle = dark ? `rgba(255,255,255,${(0.58 * k).toFixed(3)})` : `rgba(255,255,255,${(0.85 * k).toFixed(3)})`;
        sbCtx.beginPath();
        sbCtx.arc(sp.x, sp.y, 3.2 * k, 0, 6.2832);
        for (const d of sp.drops) {
          d.len += d.speed * dt;
          const cy = sp.y + d.dy + d.len;
          sbCtx.moveTo(sp.x + d.dx + d.r * k, cy);
          sbCtx.arc(sp.x + d.dx, cy, d.r * k, 0, 6.2832);
        }
        sbCtx.fill();

        sbCtx.restore();
        aliveSplats.push(sp);
      }
      splats = aliveSplats;
    }

    // Ударные кольца при столкновении
    if (shockwaves.length) {
      const aliveRings = [];
      for (const sw of shockwaves) {
        sw.life -= dt;
        if (sw.life <= 0) continue;
        const p = 1 - sw.life / sw.maxLife;
        const rad = sw.r + (sw.maxR - sw.r) * (1 - (1 - p) * (1 - p));
        sbCtx.save();
        sbCtx.globalAlpha = (1 - p) * 0.65;
        sbCtx.strokeStyle = dark ? '#bae6fd' : '#4b74a8';
        sbCtx.lineWidth = 2.0 * (1 - p) + 0.5;
        sbCtx.beginPath();
        sbCtx.arc(sw.x, sw.y, rad, 0, 6.2832);
        sbCtx.stroke();
        sbCtx.restore();
        aliveRings.push(sw);
      }
      shockwaves = aliveRings;
    }

    // Летящие снежки с объёмной тенью и 3D-дугой
    if (snowballs.length) {
      const flying = [];
      for (const b of snowballs) {
        b.t += dt / b.dur;
        if (b.t >= 1) {
          impactSnowball(b.tx, b.ty, b.r);
          continue;
        }
        const p = b.t;
        const lift = Math.sin(p * Math.PI);
        const bx = b.sx + (b.tx - b.sx) * p;
        const groundY = b.sy + (b.ty - b.sy) * p;
        const by = groundY - b.arc * lift;
        const br = b.r * (0.68 + 0.62 * lift);

        sbCtx.save();
        sbCtx.globalAlpha = 0.16 * (1 - lift * 0.45);
        sbCtx.fillStyle = '#020617';
        sbCtx.beginPath();
        sbCtx.ellipse(bx, groundY, br * 0.9, br * 0.36, 0, 0, 6.2832);
        sbCtx.fill();
        sbCtx.restore();

        b.crumbAt += dt;
        if (b.crumbAt >= 0.025) {
          b.crumbAt = 0;
          sbParticles.push({
            x: bx + (Math.random() - 0.5) * br * 0.6,
            y: by + (Math.random() - 0.5) * br * 0.6,
            vx: (Math.random() - 0.5) * 32,
            vy: (Math.random() - 0.5) * 32 + 12,
            r: 1.4 + Math.random() * 2,
            color: '#f0f9ff',
            life: 0.34, maxLife: 0.34, grav: 75,
          });
        }

        sbCtx.save();
        sbCtx.globalAlpha = dark ? 0.24 : 0.14;
        sbCtx.fillStyle = dark ? '#bae6fd' : '#475569';
        sbCtx.beginPath();
        sbCtx.arc(bx, by, br * 1.45, 0, 6.2832);
        sbCtx.fill();
        sbCtx.globalAlpha = 1;
        const grad = sbCtx.createRadialGradient(bx - br * 0.3, by - br * 0.3, br * 0.15, bx, by, br);
        grad.addColorStop(0, '#ffffff');
        grad.addColorStop(0.68, '#e2eefb');
        grad.addColorStop(1, '#94b3d8');
        sbCtx.fillStyle = grad;
        sbCtx.beginPath();
        sbCtx.arc(bx, by, br, 0, 6.2832);
        sbCtx.fill();
        sbCtx.restore();

        flying.push(b);
      }
      snowballs = flying;
    }

    // Осколки льда и золотые искры
    if (sbParticles.length) {
      const aliveParts = [];
      for (const pt of sbParticles) {
        pt.life -= dt;
        if (pt.life <= 0) continue;
        pt.vx *= Math.pow(0.28, dt);
        pt.vy += pt.grav * dt;
        pt.x += pt.vx * dt;
        pt.y += pt.vy * dt;
        const k = Math.max(0, pt.life / pt.maxLife);
        sbCtx.globalAlpha = k * 0.94;
        sbCtx.fillStyle = pt.color;
        sbCtx.beginPath();
        sbCtx.arc(pt.x, pt.y, pt.r * (0.4 + 0.6 * k), 0, 6.2832);
        sbCtx.fill();
        aliveParts.push(pt);
      }
      sbParticles = aliveParts;
    }
    sbCtx.globalAlpha = 1;
  }

  function sbFrame(ts) {
    sbRaf = 0;
    if (!festiveOn() || document.hidden) return;
    sbDraw(sbLast ? Math.min(0.05, (ts - sbLast) / 1000) : 0.016);
    sbLast = ts;
    if (snowballs.length || sbParticles.length || splats.length || shockwaves.length) {
      sbRaf = requestAnimationFrame(sbFrame);
    } else {
      if (sbCtx) sbCtx.clearRect(0, 0, sbW, sbH);
      setSnowballLayerActive(false);
    }
  }

  // Значок вкладки: в сезон — золотая хрустальная звезда вместо облака
  let plainFavicon = null;
  function syncFavicon() {
    const link = byId('favicon');
    const root = document.documentElement;
    if (!link || typeof link.getAttribute !== 'function' || !root || typeof root.getAttribute !== 'function') return;
    if (plainFavicon == null) plainFavicon = link.getAttribute('href');
    const mode = root.getAttribute('data-festive');
    const href = mode === 'on' || mode === 'calm'
      ? 'data:image/svg+xml,' + encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="8" fill="#0f3d33"/><path transform="translate(16 16) scale(1.1)" fill="#e8ce93" d="${STAR_CRYSTAL}"/></svg>`)
      : plainFavicon;
    if (link.getAttribute('href') !== href) link.setAttribute('href', href);
  }

  function syncCanvas() {
    syncFavicon();
    const on = festiveOn();
    if (document.hidden && on) {
      stopTune();
      if (App.festiveGL && typeof App.festiveGL.sync === 'function') {
        App.festiveGL.sync(on, App.theme.get() === 'dark', false);
      }
      if (sbRaf && typeof cancelAnimationFrame === 'function') { cancelAnimationFrame(sbRaf); sbRaf = 0; }
      return;
    }
    vpW = Math.max(1, window.innerWidth || 1280);
    vpH = Math.max(1, window.innerHeight || 800);
    if (App.festiveGL && typeof App.festiveGL.sync === 'function') {
      // Третий параметр — пауза. Окно без фокуса не пауза: на втором мониторе его видно и застывший снег выглядит поломкой
      App.festiveGL.sync(on, App.theme.get() === 'dark', false);
    }
    syncGarland();
    syncSceneSize();
    syncSceneMotion();
    syncGarlandSoundBtn();
    syncFront();
    if (!on) {
      stopTune();
      snowballs = [];
      sbParticles = [];
      splats = [];
      shockwaves = [];
      if (sbRaf && typeof cancelAnimationFrame === 'function') { cancelAnimationFrame(sbRaf); sbRaf = 0; }
      if (sbCtx) sbCtx.clearRect(0, 0, sbW, sbH);
      setSnowballLayerActive(false);
    } else if (snowballs.length || sbParticles.length || splats.length || shockwaves.length) {
      if (document.hidden) {
        if (sbRaf && typeof cancelAnimationFrame === 'function') { cancelAnimationFrame(sbRaf); sbRaf = 0; }
      } else if (sbRaf) {
        ensureSnowballCanvas();
      } else {
        kickSnowballLoop();
      }
    } else if (sbRaf) {
      ensureSnowballCanvas();
    }
  }

  // ── Зимняя графика: строгие силуэты без мультяшных персонажей ──
  const STAR_CRYSTAL = 'M0-11 2.2-3.4 9.5-5.5 3.6-0.5 11 0 3.6 0.5 9.5 5.5 2.2 3.4 0 11-2.2 3.4-9.5 5.5-3.6 0.5-11 0-3.6-0.5-9.5-5.5-2.2-3.4Z';

  // Строгая 8-лучевая гранёная хрустальная звезда-снежинка для сайдбара и полосы приветствия
  function miniTreeSvg() {
    return `<svg class="fx-mini-tree" viewBox="0 0 36 36" aria-hidden="true" focusable="false">
      <g transform="translate(18 18)">
        <circle class="fx-prism-halo" r="13"/>
        <path class="fx-prism" d="M0-12 2-3.5 8.5-8.5 3.5-2 12 0 3.5 2 8.5 8.5 2 3.5 0 12-2 3.5-8.5 8.5-3.5 2-12 0-3.5-2-8.5-8.5-2-3.5Z"/>
        <path class="fx-prism-core" d="M0-6 1.7-1.7 6 0 1.7 1.7 0 6-1.7 1.7-6 0-1.7-1.7Z"/>
        <circle class="fx-l fx-c1" cx="0" cy="-12.5" r="1.2"/>
        <circle class="fx-l fx-c2" cx="12.5" cy="0" r="1.1"/>
        <circle class="fx-l fx-c1" cx="-12.5" cy="0" r="1.1"/>
      </g>
    </svg>`;
  }

  // Зимняя опушка в конце экрана: три плавных сугроба, дальний ельник, огоньки на ближних елях и искры в небе
  const driftBack = (x) => 100 + 11 * Math.sin(x / 170) + 5 * Math.sin(x / 61 + 1);
  const driftMid = (x) => 119 + 8 * Math.sin(x / 140 + 2) + 4 * Math.sin(x / 53);
  const driftFront = (x) => 136 + 6 * Math.sin(x / 190 + 4) + 3 * Math.sin(x / 77 + 1);

  const SCENE_TILE = 1200; // ельник повторяется с этим шагом
  let sceneW = SCENE_TILE; // ширина опушки на экране: её меряет syncSceneSize

  function driftPath(fn, width) {
    let d = `M0 ${fn(0).toFixed(1)}`;
    for (let x = 24; x < width + 24; x += 24) d += `L${x} ${fn(x).toFixed(1)}`;
    return d + 'V160H0Z';
  }

  // Повторяет набор [x и высота] на всю ширину. Повторы немного сдвинуты и разной высоты: копий не видно
  function tileScene(list, width) {
    const out = [];
    for (let tile = 0; tile * SCENE_TILE < width + 40; tile++) {
      for (let i = 0; i < list.length; i++) {
        const x = list[i][0] + tile * SCENE_TILE + (tile ? Math.round((sparkle(i + 7, tile) - 0.5) * 44) : 0);
        if (x > width + 40) continue;
        out.push([x, tile ? Math.round(list[i][1] * (0.86 + 0.28 * sparkle(i + 1, tile))) : list[i][1], list[i][2]]);
      }
    }
    return out;
  }

  // Ель силуэтом: три яруса и короткий ствол
  function firPath(x, base, h) {
    let d = '';
    for (let k = 0; k < 3; k++) {
      const top = base - h + k * h * 0.24;
      const bottom = Math.min(base - h * 0.1, top + h * 0.46);
      const half = h * 0.31 * (0.52 + 0.24 * k);
      d += `M${x} ${top.toFixed(1)}L${(x + half).toFixed(1)} ${bottom.toFixed(1)}H${(x - half).toFixed(1)}Z`;
    }
    return d + `M${x - 1.3} ${(base - h * 0.12).toFixed(1)}h2.6V${base.toFixed(1)}h-2.6Z`;
  }

  const FAR_FIRS = [
    [38, 26], [62, 38], [88, 30], [118, 22], [318, 28], [344, 40], [372, 31], [548, 24], [574, 36], [602, 44],
    [632, 29], [838, 32], [866, 42], [894, 27], [1052, 25], [1080, 39], [1110, 33], [1142, 23],
  ];
  const NEAR_FIRS = [[214, 58], [742, 64], [986, 52]];

  const FIR_LIGHTS = [[-0.09, 0.66], [0.11, 0.5], [-0.15, 0.36], [0.17, 0.2], [0, 0.82]];
  const BIG_FIR_LIGHTS = FIR_LIGHTS.concat([[0.06, 0.3], [-0.05, 0.56], [-0.21, 0.16], [0.09, 0.72]]);

  // width — ширина опушки в px. Без него берётся последняя измеренная
  function sceneSvg(width) {
    const w = Math.max(320, Math.round(Number(width) || sceneW));
    const farList = tileScene(FAR_FIRS, w);
    const nearList = tileScene(NEAR_FIRS, w);
    // На широком экране по краям стоят две большие ели: они попадают в свободные поля по бокам от колонки
    if (w >= 1500) nearList.push([104, 96], [w - 148, 86]);
    const far = farList.map(([x, h]) => firPath(x, driftBack(x) + 3, h)).join('');
    const near = nearList.map(([x, h]) => firPath(x, driftMid(x) + 3, h)).join('');
    // Огоньки на ближних елях: по краям ярусов
    const lights = nearList.flatMap(([x, h], t) => {
      const base = driftMid(x) + 3;
      return (h > 80 ? BIG_FIR_LIGHTS : FIR_LIGHTS).map(([dx, up], i) =>
        `<circle class="fx-l fx-c${(i + t) % 4}" cx="${(x + dx * h).toFixed(1)}" cy="${(base - up * h).toFixed(1)}" r="${h > 80 ? 2.3 : 1.9}"/>`);
    }).join('');
    const sparks = tileScene([[300, 46, 0.5], [704, 30, 0.62], [1012, 50, 0.45], [470, 62, 0.34]], w).map(([x, y, k], i) =>
      `<g class="fx-crystal-shimmer" transform="translate(${x} ${y}) scale(${k})"><path class="${i % 2 ? 'fx-prism-core' : 'fx-prism'}" d="${STAR_CRYSTAL}"/></g>`
    ).join('');
    return `<svg class="fx-scene" viewBox="0 0 ${w} 150" preserveAspectRatio="xMidYMax slice" aria-hidden="true" focusable="false">
      ${sparks}
      <path class="fx-wood far" d="${far}"/>
      <path class="fx-ridge-back" d="${driftPath(driftBack, w)}"/>
      <path class="fx-wood" d="${near}"/>
      ${lights}
      <path class="fx-ridge-mid" d="${driftPath(driftMid, w)}"/>
      <path class="fx-ridge-front" d="${driftPath(driftFront, w)}"/>
    </svg>`;
  }

  // Опушка тянется на всю ширину правее меню: рисунок строится под её настоящую ширину
  function syncSceneSize() {
    const scene = byId('festive-scene');
    const root = document.documentElement;
    const mode = root && typeof root.getAttribute === 'function' ? root.getAttribute('data-festive') : null;
    if (!scene || (mode !== 'on' && mode !== 'calm') || typeof scene.getBoundingClientRect !== 'function') return;
    const rect = scene.getBoundingClientRect();
    const width = rect && rect.width > 0 ? Math.round(rect.width) : 0;
    if (!width || Math.abs(width - sceneW) < 12) return;
    sceneW = width;
    if (App.html) App.html(scene, sceneSvg());
  }

  // ── Ёлка сообщества с жемчужными игрушками (экран «Поддержать», перерисована в строгом взрослом стиле) ──
  const TREE_W = 280;
  const TREE_H = 300;
  const TIERS = [[44, 108, 46, 2], [84, 160, 66, 3], [130, 214, 86, 3], [176, 266, 104, 4]];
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
    if (total > shown) caption = `В этом сезоне проект поддержали ${fmt.num(total)} ${fmt.plural(total, 'раз', 'раза', 'раз')}, на ёлке поместилось ${toys(shown)}. Нажмите на любую`;
    else if (shown) caption = `На ёлке уже ${toys(shown)} от тех, кто поддержал проект. Нажмите на любую`;
    return `<div class="season-tree-card">
      <div class="season-tree-stage">
        <svg class="season-tree-svg" viewBox="0 0 ${TREE_W} ${TREE_H}" aria-hidden="true" focusable="false">
          <defs>
            <radialGradient id="fx-tree-aura" cx="50%" cy="46%" r="48%">
              <stop offset="0%" stop-color="rgba(230,204,146,0.20)"/>
              <stop offset="55%" stop-color="rgba(44,165,141,0.10)"/>
              <stop offset="100%" stop-color="rgba(0,0,0,0)"/>
            </radialGradient>
          </defs>
          <circle cx="140" cy="148" r="130" fill="url(#fx-tree-aura)"/>
          <path class="fx-hill" d="M30 284C78 268 202 268 250 284 202 293 78 293 30 284Z"/>
          <rect class="fx-trunk" x="133" y="258" width="14" height="22" rx="3"/>
          <path class="fx-fir fx-fir-4" d="M140 166 238 266Q140 256 42 266Z"/>
          <path class="fx-fir fx-fir-3" d="M140 122 222 214Q140 205 58 214Z"/>
          <path class="fx-fir fx-fir-2" d="M140 78 204 160Q140 152 76 160Z"/>
          <path class="fx-fir fx-fir-1" d="M140 40 184 108Q140 102 96 108Z"/>
          <g class="fx-star" transform="translate(140 28) scale(1.25)"><path d="${STAR_CRYSTAL}"/></g>
        </svg>
        ${hung}
      </div>
      <div class="season-tree-caption" id="support-tree-caption" aria-live="polite">${esc(caption)}</div>
    </div>`;
  }

  App.festive.art = { sceneSvg, miniTreeSvg, communityTreeHtml };
  App.festive.syncCanvas = syncCanvas;
  App.festive.burst = burst;
  App.festive.throwSnowball = throwSnowball;
  App.festive.snowballSalvo = snowballSalvo;
  App.festive.snowballCount = () => snowballsThrown;
  App.festive.clickSparks = clickSparks;
  App.festive.garlandSoundOn = garlandSoundOn;
  App.festive.toggleGarlandSound = toggleGarlandSound;
  App.festive.syncGarlandSoundBtn = syncGarlandSoundBtn;
  App.festive.ringGarland = ringGarland;
  App.festive.toggleTune = toggleTune;
  App.festive.tunePlaying = () => !!gTune;
  App.festive._showLevel = showLevel;
  App.festive._beatSec = BEAT_SEC;
  App.festive._patterns = PATTERNS.length * PATTERN_STEPS;
  App.festive._tunes = TUNES;
  App.festive._buildGarlandSvg = buildGarlandSvg;
  App.festive._garlandGeometry = makeGarlandGeometry;

  let donatePulseTimer = null;
  let resizeTimer = null;
  function onResize() {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      resizeTimer = null;
      vpW = Math.max(1, window.innerWidth || 1280);
      vpH = Math.max(1, window.innerHeight || 800);
      syncCanvas();
    }, 150);
  }

  App.action('tree-ornament', (el) => {
    const cap = byId('support-tree-caption');
    const item = treeItems[Number(el.dataset.idx)];
    if (item) {
      const sum = item.amount != null ? ` (${App.money(item.amount, item.currency)})` : '';
      const text = `${item.name}${sum}${item.message ? ` — «${item.message}»` : ' — спасибо за поддержку к Новому году!'}`;
      if (cap) App.text(cap, text);
      burst();
      App.toast(text, 'ok', 4200);
      return;
    }
    if (cap) App.text(cap, 'Свободное место на ёлке. После доната здесь появится игрушка с вашим именем.');
    const cta = App.festive.season() ? 'Поддержать к Новому году' : 'Поддержать на DonationAlerts';
    App.toast(`Нажмите «${cta}» — и ваша игрушка появится на ёлке`, 'ok', 4200);
    const btn = byId('support-donate');
    if (btn && btn.classList) {
      btn.classList.add('festive-pulse');
      clearTimeout(donatePulseTimer);
      donatePulseTimer = setTimeout(() => {
        donatePulseTimer = null;
        btn.classList.remove('festive-pulse');
      }, 1500);
    }
  });

  function onPointerMove(e) {
    if (!festiveOn() || !e || typeof e.clientY !== 'number') return;
    if (App.festiveGL) App.festiveGL.setPointer(e.clientX / vpW, e.clientY / vpH);
    if (!gInView || !gBulbs.length) {
      gPointer.prevX = null;
      return;
    }
    // Шары в боковых полях висят ниже лампочек: с ними полоса внимания глубже
    const reach = gOrns.length ? gOrnReach : 0;
    if (gRect) {
      if (e.clientY < gRect.top - 10 || e.clientY > Math.max(gRect.bottom + 24, gRect.top + reach)) {
        gPointer.prevX = null;
        return;
      }
    } else if (e.clientY > Math.max(vpW <= 1023 ? 240 : 120, reach + 30)) {
      gPointer.prevX = null;
      return;
    }
    const rect = gRect || updateGarlandRect();
    if (!rect) return;
    const lx = e.clientX - rect.left;
    const ly = e.clientY - rect.top;
    if (lx < -20 || lx > gW + 20 || ly < -10 || ly > Math.max(gH + 24, reach)) {
      gPointer.prevX = null;
      return;
    }
    const dx = gPointer.prevX == null ? 2 : Math.max(-30, Math.min(30, lx - gPointer.prevX));
    gPointer.prevX = lx;
    let touched = false;
    const now = Date.now();
    if (ly <= gH + 24) {
      for (let i = 0; i < gBulbs.length; i++) {
        const b = gBulbs[i];
        const s = gSprings[i];
        if (!s) continue;
        const dist = Math.hypot(b.x - lx, b.y + b.lead + 17 - ly);
        if (dist < 45) {
          const power = 1 - dist / 45;
          s.velocity = Math.max(-65, Math.min(65, s.velocity - dx * 2 * power));
          s.boost = Math.max(s.boost, power);
          touched = true;
          if (Math.abs(dx) > 6 && now - gPointer.lastChimeAt > 420) {
            gPointer.lastChimeAt = now;
            playChime(i, Math.min(0.7, Math.abs(dx) / 24), false);
          }
        }
      }
    }
    // Курсор задел шар: шар уходит в ту же сторону. Положительный угол в CSS отводит шар влево
    for (let k = 0; k < gOrns.length; k++) {
      const o = gOrns[k];
      const s = gOrnSprings[k];
      if (!s) continue;
      const rad = (s.angle * Math.PI) / 180;
      const bx = o.x - Math.sin(rad) * (o.len + o.size / 2);
      const by = o.y + Math.cos(rad) * (o.len + o.size / 2);
      const near = o.size / 2 + 14;
      const dist = Math.hypot(bx - lx, by - ly);
      if (dist < near) {
        const power = 1 - dist / near;
        s.velocity = Math.max(-150, Math.min(150, s.velocity - (dx / o.len) * 400 * power));
        s.live = true;
        touched = true;
        if (Math.abs(dx) > 6 && now - gPointer.lastChimeAt > 420) {
          gPointer.lastChimeAt = now;
          playChime(k, Math.min(0.7, Math.abs(dx) / 24), false);
        }
      }
    }
    if (touched) wakeGarland();
  }

  function onDocClick(e) {
    if (!festiveOn() || !e || typeof e.clientX !== 'number') return;
    const t = e.target;
    if (e.shiftKey) {
      if (t && typeof t.closest === 'function'
          && t.closest('input, textarea, select, a, button, label, [contenteditable]')) return;
      throwSnowball(e.clientX, e.clientY);
      return;
    }

    // Щелчок по шару в боковом поле: шар отлетает от курсора и звенит своей нотой
    const ornEl = t && typeof t.closest === 'function' ? t.closest('[data-g-orn]') : null;
    if (ornEl && typeof ornEl.getAttribute === 'function') {
      const k = Number(ornEl.getAttribute('data-g-orn'));
      const o = gOrns[k];
      const s = gOrnSprings[k];
      if (o && s) {
        const rect = gRect || updateGarlandRect();
        const cx = (rect ? rect.left : 0) + o.x - Math.sin((s.angle * Math.PI) / 180) * o.len;
        s.velocity = Math.max(-170, Math.min(170, s.velocity + (e.clientX < cx ? -1 : 1) * (95 + Math.random() * 35)));
        s.live = true;
        playChime(k, 0.85, true);
        const tone = ORN_PALETTE[o.tone];
        emitSparks(e.clientX, e.clientY, [tone.c1, tone.c2, '#fff4d6'], 9);
        wakeGarland();
      }
      return;
    }

    // Щелчок по лампе или проводу: гирлянда играет мелодию (или останавливает её) и сыплет искры
    if (t && typeof t.closest === 'function' && t.closest('.garland-bulb-hit, .garland-wire-hit')) {
      toggleTune();
      emitSparks(e.clientX, e.clientY, ['#f7dfa8', '#fff4d6', '#eab965'], 10);
    }
  }

  function onDblClick(e) {
    if (!festiveOn() || !e || typeof e.clientX !== 'number') return;
    const t = e.target;
    if (t && typeof t.closest === 'function' && t.closest('button, a, input, select, textarea, label, .modal, .ys-dialog, .card, .dialog, .ppl-modal-box, .ys-modal, .viewer, pre, code, p, span, td, th, h1, h2, h3, li')) return;
    throwSnowball(e.clientX, e.clientY);
  }

  if (typeof window.addEventListener === 'function') {
    window.addEventListener('resize', onResize);
    // Скролл только сбрасывает кэш: размер меряем позже, когда курсор придёт к гирлянде
    window.addEventListener('scroll', () => { gRect = null; }, { passive: true });
    // Окно без фокуса остаётся на экране (второй монитор, окно рядом): украшения двигаются дальше.
    // Останавливает их только скрытая вкладка — событие visibilitychange
    window.addEventListener('blur', () => { gPointer.prevX = null; });
    window.addEventListener('hashchange', () => swayGarland(1.6));
    window.addEventListener('pointermove', onPointerMove, { passive: true });
    // pointerout всплывает с каждого элемента: нас интересует только уход курсора из окна
    window.addEventListener('pointerout', (e) => { if (!e.relatedTarget) gPointer.prevX = null; }, { passive: true });
  }
  if (typeof document.addEventListener === 'function') {
    document.addEventListener('visibilitychange', syncCanvas);
    document.addEventListener('click', onDocClick);
    document.addEventListener('dblclick', onDblClick);
  }

  // Превью-флаг ?snowball=1 для демонстрационного броска снежков сразу после открытия
  try {
    const sp = window.location && window.location.search ? new URLSearchParams(window.location.search) : null;
    if (sp && sp.get('snowball') === '1') {
      setTimeout(() => { if (festiveOn()) throwSnowball(Math.round((window.innerWidth || 1280) * 0.42), Math.round((window.innerHeight || 900) * 0.34), { fromSide: 'left' }); }, 120);
      setTimeout(() => { if (festiveOn()) throwSnowball(Math.round((window.innerWidth || 1280) * 0.68), Math.round((window.innerHeight || 900) * 0.45), { fromSide: 'right' }); }, 620);
      setTimeout(() => { if (festiveOn()) throwSnowball(Math.round((window.innerWidth || 1280) * 0.54), Math.round((window.innerHeight || 900) * 0.30), { fromSide: 'left' }); }, 1350);
    }
  } catch { /* игнор в тестовой среде без window.location */ }
})();
