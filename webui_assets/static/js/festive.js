/* Новогодние интерактивные слои:
   - фон (#festive-canvas) делегирован WebGL2-движку App.festiveGL;
   - верхняя гирлянда (#garland-canvas): физика Verlet-провода, лампы накаливания и Web Audio звон;
   - снежки (#snowball-canvas): 3D-дуга, осколки, морозные трещины-дендриты на стекле;
   - архитектурная зимняя SVG-графика для футера, сайдбара и ёлки сообщества в «Поддержать». */
(function () {
  'use strict';
  const App = window.App;
  if (!App || !App.festive) return;
  const { esc, fmt, byId } = App;

  const motionQuery = window.matchMedia ? matchMedia('(prefers-reduced-motion: reduce)') : null;
  const festiveOn = () => {
    const root = document.documentElement;
    return !!(root && typeof root.getAttribute === 'function' && root.getAttribute('data-festive') === 'on');
  };
  const still = () => !!(motionQuery && motionQuery.matches);

  // ── Звук гирлянды (Web Audio API, без внешних файлов) ──
  const SOUND_KEY = 'yadisk-garland-sound';
  const CHIME_NOTES = [1046.5, 1174.7, 1318.5, 1568.0, 1760.0, 2093.0];
  let audioCtx = null;
  let audioUnlocked = false;

  function garlandSoundOn() {
    try { return localStorage.getItem(SOUND_KEY) !== 'off'; }
    catch { return true; }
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

  function toggleGarlandSound() {
    const next = !garlandSoundOn();
    try { localStorage.setItem(SOUND_KEY, next ? 'on' : 'off'); } catch { /* игнор */ }
    syncGarlandSoundBtn();
    if (next) {
      unlockAudio();
      playChime(2, 0.75, true);
      App.toast('Звон гирлянды включён', 'ok', 2200);
    } else {
      App.toast('Звон гирлянды выключен', 'ok', 2200);
    }
  }

  // ── Verlet-гирлянда на #garland-canvas с тёплыми лампами накаливания ──
  const EDISON_PALETTE = [
    { core: '#fff4d6', glow: '#f7dfa8', halo: 'rgba(247,223,168,', glass: 'rgba(255,244,214,0.22)' },
    { core: '#ffe8b6', glow: '#eab965', halo: 'rgba(234,185,101,', glass: 'rgba(255,232,182,0.22)' },
    { core: '#fff9ea', glow: '#fff1d0', halo: 'rgba(255,241,208,', glass: 'rgba(255,249,234,0.20)' },
    { core: '#f0f8ff', glow: '#dceeff', halo: 'rgba(220,238,255,', glass: 'rgba(220,238,255,0.20)' },
  ];

  let gCtx = null;
  let gRaf = 0;
  let gW = 0;
  let gH = 90;
  let gDpr = 1;
  let gPoints = [];
  let gSticks = [];
  let gBulbs = [];
  let gDewdrops = [];
  let gClock = 0;
  let gLastTs = 0;
  let gBlurred = false;
  let gCalm = 0;  // сколько кадров подряд гирлянда почти неподвижна
  const CALM_FRAMES = 20;
  let gWelcomed = false;
  let gTimer = 0;
  let gInView = true;
  let gObs = null;
  let gRect = null;
  let vpW = window.innerWidth || 1280;
  let vpH = window.innerHeight || 800;
  const gMouse = { x: -9999, y: -9999, prevX: -9999, prevY: -9999, vx: 0, vy: 0, inside: false, moving: false };
  const bulbSpriteCache = { key: '', items: [] };

  function updateGarlandRect() {
    const canvas = byId('garland-canvas');
    if (canvas && typeof canvas.getBoundingClientRect === 'function') {
      gRect = canvas.getBoundingClientRect();
    } else {
      gRect = null;
    }
    return gRect;
  }

  function makeOffscreen(w, h, dpr) {
    if (typeof document.createElement !== 'function') return null;
    const c = document.createElement('canvas');
    if (!c || typeof c.getContext !== 'function') return null;
    c.width = Math.max(1, Math.round(w * dpr));
    c.height = Math.max(1, Math.round(h * dpr));
    const ctx = c.getContext('2d');
    if (!ctx) return null;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { canvas: c, ctx };
  }

  function ensureBulbSprites(dark, dpr) {
    const key = `${dark ? 'd' : 'l'}@${dpr}`;
    if (bulbSpriteCache.key === key && bulbSpriteCache.items.length === EDISON_PALETTE.length) {
      return bulbSpriteCache.items;
    }
    const items = EDISON_PALETTE.map((pal) => {
      const haloBox = makeOffscreen(112, 112, dpr);
      if (haloBox) {
        const hctx = haloBox.ctx;
        const r = dark ? 50 : 32;
        const grad = hctx.createRadialGradient(56, 56, 2, 56, 56, r);
        if (dark) {
          grad.addColorStop(0, `${pal.halo}0.50)`);
          grad.addColorStop(0.38, `${pal.halo}0.17)`);
          grad.addColorStop(1, `${pal.halo}0)`);
        } else {
          grad.addColorStop(0, `${pal.halo}0.34)`);
          grad.addColorStop(1, `${pal.halo}0)`);
        }
        hctx.fillStyle = grad;
        hctx.beginPath();
        hctx.arc(56, 56, r, 0, 6.2832);
        hctx.fill();
      }

      const baseBox = makeOffscreen(28, 38, dpr);
      if (baseBox) {
        const ctx = baseBox.ctx;
        ctx.translate(14, 3);

        const capGrad = ctx.createLinearGradient(-3.5, -1, 3.5, 8);
        capGrad.addColorStop(0, '#4c3f35');
        capGrad.addColorStop(0.5, '#2b2420');
        capGrad.addColorStop(1, '#1a1512');
        ctx.fillStyle = capGrad;
        ctx.beginPath();
        if (typeof ctx.roundRect === 'function') ctx.roundRect(-3.6, -1, 7.2, 8.5, 1.5);
        else ctx.rect(-3.6, -1, 7.2, 8.5);
        ctx.fill();
        ctx.strokeStyle = 'rgba(230,204,146,0.32)';
        ctx.lineWidth = 0.7;
        ctx.stroke();

        ctx.beginPath();
        ctx.moveTo(-3.1, 7.5);
        ctx.bezierCurveTo(-4.2, 11.5, -7.8, 16, -7.3, 22.5);
        ctx.bezierCurveTo(-6.9, 27.8, -3.2, 31, 0, 31);
        ctx.bezierCurveTo(3.2, 31, 6.9, 27.8, 7.3, 22.5);
        ctx.bezierCurveTo(7.8, 16, 4.2, 11.5, 3.1, 7.5);
        ctx.closePath();

        const glassGrad = ctx.createRadialGradient(-2, 17, 1, 0, 20, 12);
        glassGrad.addColorStop(0, dark ? pal.core : '#fffdf6');
        glassGrad.addColorStop(0.55, pal.glow);
        glassGrad.addColorStop(1, dark ? 'rgba(180,136,68,0.45)' : 'rgba(212,175,95,0.68)');
        ctx.globalAlpha = dark ? 0.88 : 0.92;
        ctx.fillStyle = glassGrad;
        ctx.fill();
        ctx.globalAlpha = 1;
        ctx.strokeStyle = dark ? 'rgba(255,242,212,0.42)' : 'rgba(140,99,32,0.45)';
        ctx.lineWidth = 0.9;
        ctx.stroke();

        ctx.beginPath();
        ctx.moveTo(-2, 11.5);
        ctx.lineTo(-1.1, 21);
        ctx.lineTo(0, 17.5);
        ctx.lineTo(1.1, 21);
        ctx.lineTo(2, 11.5);
        ctx.strokeStyle = dark ? '#ffffff' : '#fff8e1';
        ctx.lineWidth = 1.15;
        ctx.stroke();

        ctx.beginPath();
        ctx.moveTo(-4.6, 15.5);
        ctx.quadraticCurveTo(-5.6, 20.5, -3.5, 25.5);
        ctx.strokeStyle = 'rgba(255,255,255,0.62)';
        ctx.lineWidth = 1.15;
        ctx.lineCap = 'round';
        ctx.stroke();
      }
      return { halo: haloBox ? haloBox.canvas : null, base: baseBox ? baseBox.canvas : null };
    });
    bulbSpriteCache.key = key;
    bulbSpriteCache.items = items;
    return items;
  }

  function buildGarlandGeometry(width) {
    gPoints = [];
    gSticks = [];
    gBulbs = [];
    gDewdrops = [];
    const spans = width < 680 ? 1 : (width <= 1120 ? 2 : 3);
    const segsPerSpan = 14;
    const totalPts = spans * segsPerSpan + 1;
    const padX = spans === 1 ? 14 : 18;
    const spanW = (width - padX * 2) / spans;
    const sag = spans === 1 ? 26 : (spans === 2 ? 33 : 38);

    for (let i = 0; i < totalPts; i++) {
      const spanIdx = Math.min(spans - 1, Math.floor(i / segsPerSpan));
      const localIdx = i - spanIdx * segsPerSpan;
      const t = localIdx / segsPerSpan;
      const x = padX + spanIdx * spanW + t * spanW;
      const y = 3 + Math.sin(t * Math.PI) * sag;
      const pinned = (i % segsPerSpan === 0);
      gPoints.push({ x, y, oldX: x, oldY: y, pinned, ax: 0 });
    }

    for (let i = 0; i < gPoints.length - 1; i++) {
      const a = gPoints[i];
      const b = gPoints[i + 1];
      const len = Math.hypot(b.x - a.x, b.y - a.y) * 1.015;
      gSticks.push({ a, b, len });
    }

    // Шаг узлов внутри каждого пролёта (~9–10 основных ламп + микрозвёзды «роса»)
    const bulbNodes = spans === 1 ? [2, 5, 7, 9, 12] : (spans === 2 ? [3, 6, 9, 12] : [3, 7, 11]);
    const bulbSet = new Set();
    let bIdx = 0;
    for (let s = 0; s < spans; s++) {
      for (const local of bulbNodes) {
        const nodeIdx = s * segsPerSpan + local;
        bulbSet.add(nodeIdx);
        gBulbs.push({
          idx: nodeIdx,
          paletteIdx: bIdx % EDISON_PALETTE.length,
          theta: 0,
          omega: 0,
          glowBoost: 0,
          phase: Math.random() * 6.2832,
          speed: 0.7 + Math.random() * 0.65,
          chimeAt: 0,
        });
        bIdx += 1;
      }
      for (let local = 1; local < segsPerSpan; local++) {
        const nodeIdx = s * segsPerSpan + local;
        if (!bulbSet.has(nodeIdx) && local % 2 === 1) {
          gDewdrops.push({
            idx: nodeIdx,
            phase: Math.random() * 6.2832,
            speed: 1.1 + Math.random() * 1.3,
          });
        }
      }
    }
    // Предварительное успокоение провода в равновесную цепную линию, чтобы в покое не было лишних кадров
    for (let step = 0; step < 50; step++) stepGarland(0.016);
    for (let i = 0; i < gPoints.length; i++) {
      gPoints[i].oldX = gPoints[i].x;
      gPoints[i].oldY = gPoints[i].y;
      gPoints[i].ax = 0;
    }
    for (let i = 0; i < gBulbs.length; i++) {
      gBulbs[i].theta = 0;
      gBulbs[i].omega = 0;
      gBulbs[i].glowBoost = 0;
    }
  }

  function resizeGarland() {
    const canvas = byId('garland-canvas');
    if (!canvas || typeof canvas.getContext !== 'function') return false;
    gCtx = gCtx || canvas.getContext('2d');
    if (!gCtx) return false;
    const host = byId('garland');
    const hostRect = host && typeof host.getBoundingClientRect === 'function' ? host.getBoundingClientRect() : null;
    const width = Math.max(320, Math.round((hostRect && hostRect.width) || (vpW - 260)));
    const height = Math.max(60, Math.round((hostRect && hostRect.height) || (vpW <= 1023 ? 74 : 90)));
    const dpr = 1;
    if (gW !== width || gH !== height || gDpr !== dpr || canvas.width !== Math.round(width * dpr)) {
      gW = width;
      gH = height;
      gDpr = dpr;
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      gCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
      buildGarlandGeometry(width);
    }
    updateGarlandRect();
    return true;
  }

  function stepGarland(dt) {
    const scale = dt * 60;
    const grav = 0.16 * scale;
    const damp = Math.pow(0.985, scale);
    let energy = 0;

    for (let i = 0; i < gPoints.length; i++) {
      const p = gPoints[i];
      if (p.pinned) { p.ax = 0; continue; }
      const prevVx = p.x - p.oldX;
      const vx = prevVx * damp;
      const vy = (p.y - p.oldY) * damp;
      p.oldX = p.x;
      p.oldY = p.y;
      p.x += vx;
      p.y += vy + grav;

      if (gMouse.moving) {
        const dx = p.x - gMouse.x;
        const dy = p.y - gMouse.y;
        const dist = Math.sqrt(dx * dx + dy * dy);
        if (dist < 64 && dist > 0.5) {
          const push = (1 - dist / 64);
          p.x += gMouse.vx * 0.22 * push + (dx / dist) * push * 1.4;
          p.y += gMouse.vy * 0.18 * push + (dy / dist) * push * 1.1;
        }
      }
      p.ax = (p.x - p.oldX) - prevVx;
      energy += (Math.abs(vx) + Math.abs(vy)) * 0.1;
    }

    for (let iter = 0; iter < 4; iter++) {
      for (const s of gSticks) {
        const dx = s.b.x - s.a.x;
        const dy = s.b.y - s.a.y;
        const dist = Math.sqrt(dx * dx + dy * dy) || 0.0001;
        const diff = (s.len - dist) / dist;
        if (s.a.pinned && s.b.pinned) continue;
        if (s.a.pinned) {
          s.b.x += dx * diff;
          s.b.y += dy * diff;
        } else if (s.b.pinned) {
          s.a.x -= dx * diff;
          s.a.y -= dy * diff;
        } else {
          const ox = dx * diff * 0.5;
          const oy = dy * diff * 0.5;
          s.a.x -= ox; s.a.y -= oy;
          s.b.x += ox; s.b.y += oy;
        }
      }
    }

    const now = Date.now();
    for (let i = 0; i < gBulbs.length; i++) {
      const b = gBulbs[i];
      const node = gPoints[b.idx];
      b.omega -= node.ax * 0.022;
      if (gMouse.moving) {
        const bx = node.x;
        const by = node.y + 18;
        const dx = bx - gMouse.x;
        const dy = by - gMouse.y;
        const dist = Math.sqrt(dx * dx + dy * dy);
        if (dist < 42) {
          const spd = Math.sqrt(gMouse.vx * gMouse.vx + gMouse.vy * gMouse.vy);
          b.omega += (gMouse.vx >= 0 ? -1 : 1) * Math.min(0.14, spd * 0.006);
          b.glowBoost = Math.max(b.glowBoost, Math.min(1, 0.35 + spd * 0.02));
          if (spd > 6 && now - b.chimeAt > 420) {
            b.chimeAt = now;
            playChime(i, Math.min(0.7, spd / 24), false);
          }
        }
      }
      b.omega += -0.085 * b.theta * scale;
      b.omega *= Math.pow(0.955, scale);
      b.omega = Math.max(-0.35, Math.min(0.35, b.omega));
      b.theta += b.omega * scale;
      b.theta = Math.max(-0.85, Math.min(0.85, b.theta));
      b.glowBoost *= Math.pow(0.94, scale);
      energy += Math.abs(b.theta) + Math.abs(b.omega) + b.glowBoost;
    }
    return energy;
  }

  function drawGarland() {
    if (!gCtx || !gPoints.length) return;
    gCtx.clearRect(0, 0, gW, gH);
    const dark = App.theme.get() === 'dark';

    // 1. Плетёный тёмно-бронзовый провод
    gCtx.save();
    gCtx.lineCap = 'round';
    gCtx.lineJoin = 'round';
    gCtx.beginPath();
    gCtx.moveTo(gPoints[0].x, gPoints[0].y);
    for (let i = 1; i < gPoints.length - 1; i++) {
      const xc = (gPoints[i].x + gPoints[i + 1].x) * 0.5;
      const yc = (gPoints[i].y + gPoints[i + 1].y) * 0.5;
      gCtx.quadraticCurveTo(gPoints[i].x, gPoints[i].y, xc, yc);
    }
    const lastPt = gPoints[gPoints.length - 1];
    gCtx.lineTo(lastPt.x, lastPt.y);
    gCtx.strokeStyle = dark ? '#2d241e' : '#4a433d';
    gCtx.lineWidth = 2.6;
    gCtx.stroke();

    // Тонкий металлический блик по верхней кромке провода
    gCtx.strokeStyle = dark ? 'rgba(212,175,95,0.22)' : 'rgba(255,248,230,0.45)';
    gCtx.lineWidth = 0.9;
    gCtx.stroke();
    gCtx.restore();

    // 1.5. Миниатюрные микрозвёзды «роса» на пролётах между крупными лампами
    if (gDewdrops.length) {
      gCtx.save();
      if (dark) gCtx.globalCompositeOperation = 'lighter';
      for (let i = 0; i < gDewdrops.length; i++) {
        const d = gDewdrops[i];
        const pt = gPoints[d.idx];
        if (!pt) continue;
        const pulse = 0.48 + 0.52 * Math.sin(gClock * d.speed + d.phase);
        gCtx.globalAlpha = dark ? (0.32 + 0.45 * pulse) : (0.28 + 0.35 * pulse);
        gCtx.fillStyle = dark ? '#f8e6b8' : '#b8860b';
        gCtx.beginPath();
        gCtx.arc(pt.x, pt.y + 3.5, 1.55, 0, 6.2832);
        gCtx.fill();
        if (dark) {
          gCtx.globalAlpha = 0.14 * pulse;
          gCtx.beginPath();
          gCtx.arc(pt.x, pt.y + 3.5, 5.5, 0, 6.2832);
          gCtx.fill();
        }
      }
      gCtx.restore();
    }

    // 2. Стеклянные лампы накаливания Edison ST58 (два батч-прохода без лишних переключений blend)
    const sprites = ensureBulbSprites(dark, gDpr);
    gCtx.save();
    if (dark) gCtx.globalCompositeOperation = 'lighter';
    for (let i = 0; i < gBulbs.length; i++) {
      const b = gBulbs[i];
      const sp = sprites[b.paletteIdx];
      const p = gPoints[b.idx];
      const prev = gPoints[Math.max(0, b.idx - 1)];
      const next = gPoints[Math.min(gPoints.length - 1, b.idx + 1)];
      const slopeAngle = Math.atan2(next.y - prev.y, next.x - prev.x);
      b._rot = b.theta + slopeAngle * 0.25;
      if (!sp || !sp.halo) continue;
      const twinkle = 0.82 + 0.18 * Math.sin(gClock * b.speed + b.phase);
      // Раз в ~20 секунд по лампам слева направо пробегает мягкая волна света
      const wave = Math.max(0, 1 - Math.abs(i - ((gClock * 0.9) % (gBulbs.length + 16) - 2)) / 1.6);
      const power = Math.min(1.45, twinkle + b.glowBoost * 0.55 + wave * 0.45);
      gCtx.save();
      gCtx.translate(p.x, p.y);
      gCtx.rotate(b._rot);
      gCtx.globalAlpha = Math.min(1, 0.72 * power);
      gCtx.drawImage(sp.halo, -56, 19 - 56, 112, 112);
      gCtx.restore();
    }
    gCtx.restore();

    gCtx.save();
    gCtx.globalAlpha = 1;
    for (let i = 0; i < gBulbs.length; i++) {
      const b = gBulbs[i];
      const sp = sprites[b.paletteIdx];
      if (!sp || !sp.base) continue;
      const p = gPoints[b.idx];
      gCtx.save();
      gCtx.translate(p.x, p.y);
      gCtx.rotate(b._rot || 0);
      gCtx.drawImage(sp.base, -14, -3, 28, 38);
      gCtx.restore();
    }
    gCtx.restore();
  }

  function stopGarlandRaf() {
    if (gRaf && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(gRaf);
    clearTimeout(gTimer);
    gTimer = 0;
    gRaf = 0;
    gLastTs = 0;
  }

  function wakeGarland() {
    if (!gRaf && festiveOn() && !document.hidden && !gBlurred && gInView && typeof requestAnimationFrame === 'function') {
      gLastTs = 0;
      gRaf = requestAnimationFrame(garlandFrame);
    }
  }

  function garlandFrame(ts) {
    gRaf = 0;
    if (!festiveOn() || document.hidden || gBlurred || !gInView) return;
    const passed = gLastTs ? Math.max(0.001, (ts - gLastTs) / 1000) : 0.016;
    const dt = Math.min(0.06, passed);
    gLastTs = ts;
    gClock += Math.min(0.12, passed);
    if (gMouse.inside) {
      const vx = Math.max(-42, Math.min(42, gMouse.x - gMouse.prevX));
      const vy = Math.max(-42, Math.min(42, gMouse.y - gMouse.prevY));
      gMouse.vx = gMouse.vx * 0.35 + vx * 0.65;
      gMouse.vy = gMouse.vy * 0.35 + vy * 0.65;
      gMouse.prevX = gMouse.x;
      gMouse.prevY = gMouse.y;
    } else {
      gMouse.vx *= 0.8;
      gMouse.vy *= 0.8;
    }
    // Гирлянду качает только движущийся курсор: стоящий в верхней полосе раньше не давал циклу уснуть
    gMouse.moving = gMouse.inside && Math.abs(gMouse.vx) + Math.abs(gMouse.vy) > 0.2;
    // Уснувшую гирлянду физика не трогает: другой шаг времени менял бы провис провода и будил её сам.
    // Будят её курсор, щелчок по лампе и порыв — они обнуляют gCalm
    if (gCalm < CALM_FRAMES) {
      const energy = stepGarland(dt);
      gCalm = gMouse.moving || energy > 0.05 ? 0 : gCalm + 1;
    }
    drawGarland();
    if (gCalm < CALM_FRAMES) {
      gRaf = requestAnimationFrame(garlandFrame);
    } else if (still()) {
      gLastTs = 0;  // «меньше движения»: гирлянда ответила на касание и уснула
    } else if (!gTimer) {
      // В покое лампы только дышат светом: 12 кадров в секунду по таймеру, а не опросом каждого кадра
      gTimer = setTimeout(() => {
        gTimer = 0;
        if (!gRaf) gRaf = requestAnimationFrame(garlandFrame);
      }, 80);
    }
  }

  // Лёгкий порыв: провод качнулся, лампы отозвались (смена экрана, открытие страницы)
  function swayGarland(power) {
    if (!festiveOn() || still() || !gPoints.length) return;
    for (const p of gPoints) if (!p.pinned) p.oldX -= power;
    gCalm = 0;
    wakeGarland();
  }

  function syncGarland() {
    if (!festiveOn()) {
      stopGarlandRaf();
      if (gCtx) gCtx.clearRect(0, 0, gW, gH);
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
    if (!resizeGarland()) return;
    drawGarland();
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
    vpW = Math.max(1, window.innerWidth || 1280);
    vpH = Math.max(1, window.innerHeight || 800);
    const on = festiveOn();
    if (App.festiveGL && typeof App.festiveGL.sync === 'function') {
      // Окно без фокуса — небо стоит, как при «меньше движения»: программа открыта часами
      App.festiveGL.sync(on, App.theme.get() === 'dark', still() || gBlurred);
    }
    syncGarland();
    syncGarlandSoundBtn();
    if (!on) {
      snowballs = [];
      sbParticles = [];
      splats = [];
      shockwaves = [];
      if (sbRaf && typeof cancelAnimationFrame === 'function') { cancelAnimationFrame(sbRaf); sbRaf = 0; }
      if (sbCtx) sbCtx.clearRect(0, 0, sbW, sbH);
      setSnowballLayerActive(false);
    } else if (sbRaf) {
      ensureSnowballCanvas();
    }
  }

  // ── Взрослая архитектурная зимняя графика (без мультяшных ёлок и снеговика) ──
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

  // Архитектурный полярный горизонт в конце экрана: слоистые ледяные хребты, грани кристаллов и мягкое боке
  function sceneSvg() {
    const bokeh = [
      [96, 78, 5.5, 0], [218, 54, 3.2, 1], [356, 86, 6.2, 2], [492, 62, 3.8, 3],
      [648, 72, 4.8, 1], [788, 56, 3.4, 2], [928, 82, 5.8, 0], [1084, 60, 4.0, 1],
    ].map(([cx, cy, r, ci]) => `<circle class="fx-l fx-c${ci}" cx="${cx}" cy="${cy}" r="${r}" opacity=".32"/>`).join('');
    return `<svg class="fx-scene" viewBox="0 0 1200 150" preserveAspectRatio="xMidYMax slice" aria-hidden="true" focusable="false">
      <path class="fx-ridge-back" d="M0 108 160 66 320 96 510 58 680 94 870 62 1040 88 1200 64V150H0Z"/>
      <path class="fx-ridge-mid" d="M0 122 210 88 410 116 600 80 810 114 990 86 1200 112V150H0Z"/>
      <path class="fx-ridge-front" d="M0 132C240 110 470 138 720 122S1030 112 1200 130V151H0Z"/>
      <g class="fx-crystal-shimmer" transform="translate(510 80) scale(1.1)"><path class="fx-prism" d="${STAR_CRYSTAL}"/></g>
      <g class="fx-crystal-shimmer" transform="translate(690 74) scale(0.85)"><path class="fx-prism-core" d="${STAR_CRYSTAL}"/></g>
      ${bokeh}
    </svg>`;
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
    App.toast('Нажмите «Поддержать на DonationAlerts» — и ваша игрушка появится на ёлке', 'ok', 4200);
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
    if (e.clientY > 96) {
      gMouse.inside = false;
      return;
    }
    const rect = gRect || updateGarlandRect();
    if (rect) {
      const lx = e.clientX - rect.left;
      const ly = e.clientY - rect.top;
      if (lx >= -20 && lx <= gW + 20 && ly >= -10 && ly <= gH + 24) {
        if (!gMouse.inside) {
          gMouse.prevX = lx;
          gMouse.prevY = ly;
        }
        gMouse.x = lx;
        gMouse.y = ly;
        gMouse.inside = true;
        gCalm = 0;
        wakeGarland();
      } else {
        gMouse.inside = false;
      }
    }
  }

  function onDocClick(e) {
    if (!festiveOn() || !e || typeof e.clientX !== 'number') return;
    const t = e.target;
    if (e.shiftKey) {
      if (t && t.tagName && /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)) return;
      throwSnowball(e.clientX, e.clientY);
      return;
    }

    // Проверка попадания по одной из ламп верхней гирлянды
    const isControl = t && typeof t.closest === 'function' && t.closest('button, a, input, select, textarea, label');
    if (!isControl && gBulbs.length) {
      const rect = gRect || updateGarlandRect();
      if (rect) {
        const lx = e.clientX - rect.left;
        const ly = e.clientY - rect.top;
        if (ly >= -10 && ly <= gH + 18 && lx >= 0 && lx <= gW) {
          let hitIdx = -1;
          let bestDist = 26;
          for (let i = 0; i < gBulbs.length; i++) {
            const p = gPoints[gBulbs[i].idx];
            const d = Math.hypot(lx - p.x, ly - (p.y + 18));
            if (d < bestDist) { bestDist = d; hitIdx = i; }
          }
          if (hitIdx >= 0) {
            const b = gBulbs[hitIdx];
            const p = gPoints[b.idx];
            b.omega += (lx <= p.x ? 0.24 : -0.24);
            b.glowBoost = 1.0;
            p.x += (lx <= p.x ? 5 : -5);
            gCalm = 0;
            wakeGarland();
            emitSparks(e.clientX, e.clientY, ['#f7dfa8', '#fff4d6', '#eab965'], 10);
            playChime(hitIdx, 1.0, true);
            return;
          }
        }
      }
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
    window.addEventListener('blur', () => { gBlurred = true; gMouse.inside = false; stopGarlandRaf(); syncCanvas(); });
    window.addEventListener('focus', () => { gBlurred = false; syncCanvas(); });
    window.addEventListener('hashchange', () => swayGarland(1.6));
    window.addEventListener('pointermove', onPointerMove, { passive: true });
    // pointerout всплывает с каждого элемента: нас интересует только уход курсора из окна
    window.addEventListener('pointerout', (e) => { if (!e.relatedTarget) gMouse.inside = false; }, { passive: true });
  }
  if (typeof document.addEventListener === 'function') {
    document.addEventListener('visibilitychange', syncCanvas);
    document.addEventListener('click', onDocClick);
    document.addEventListener('dblclick', onDblClick);
  }
  if (motionQuery && typeof motionQuery.addEventListener === 'function') motionQuery.addEventListener('change', syncCanvas);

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
