/* Новогодняя мини-игра «Спаси архив в метель»: 25-секундная аркада на HTML5 Canvas.
   Ловите фото и золотые воспоминания, уклоняйтесь от ошибок 503. Три пойманных файла подряд
   поднимают множитель (до ×5), упущенный файл опускает его на ступень, ошибка 503 сбрасывает.
   Льдинка замедляет метель, подарок расширяет щит, последние секунды — финальная метель.
   Раунд ждёт первого движения и встаёт на паузу, когда окно теряет фокус.
   После раунда предлагает закрепить рекорд в поздравлении на экране «Поддержать».
   0% CPU в покое: работает только пока открыто модальное окно игры. */
(function () {
  'use strict';
  const App = window.App;
  if (!App) return;
  const { esc, fmt, byId } = App;
  const icon = App.icon || ((n) => n);

  const GAME_W = 560;
  const GAME_H = 340;
  const SHIELD_W = 84;
  const SHIELD_H = 16;
  const SHIELD_Y = GAME_H - 34;
  const ROUND_SEC = 25;
  const FINALE_SEC = 6;
  const MAX_MULT = 5;
  const STREAK_STEP = 3;
  const SLOW_SEC = 4;
  const WIDE_SEC = 6;
  const WIDE_SCALE = 1.6;
  const CLEAN_BONUS = 50;
  const BEST_KEY = 'yadisk-ny-game-best';
  const GOOD = { photo: 10, gold: 30 };
  const RADIUS = { photo: 13, gold: 14, err503: 15, ice: 13, gift: 13 };
  const SPEED = { photo: 140, gold: 175, err503: 165, ice: 150, gift: 150 };
  // Звания по убыванию порога: первое подходящее — звание игрока. Пороги подобраны прогоном
  // ботов: неточный игрок набирает около 1100, точный — около 2000, удачный раунд — 2800
  const RANKS = [
    { min: 2200, title: 'Легенда облака', badge: 'Максимальный разряд' },
    { min: 1300, title: 'Повелитель бэкапов', badge: 'Мастер архива' },
    { min: 600, title: 'Хранитель фото', badge: 'Верный защитник' },
    { min: 0, title: 'Новичок архива', badge: 'Хорошее начало' },
  ];

  /* Правила счёта без экрана и таймеров: каждая функция возвращает новое состояние.
     Их проверяет test_frontend. */
  const rules = {
    newScore: () => ({ score: 0, streak: 0, bestStreak: 0, photo: 0, gold: 0, hits: 0 }),
    multiplier: (streak) => Math.min(MAX_MULT, 1 + Math.floor(streak / STREAK_STEP)),
    caught(st, kind) {
      if (kind === 'err503') return { ...st, score: Math.max(0, st.score - 15), streak: 0, hits: st.hits + 1 };
      if (!GOOD[kind]) return st;
      const streak = st.streak + 1;
      return {
        ...st,
        score: st.score + GOOD[kind] * rules.multiplier(st.streak),
        streak,
        bestStreak: Math.max(st.bestStreak, streak),
        [kind]: st[kind] + 1,
      };
    },
    // Упущенный файл опускает множитель на одну ступень, а не до нуля: одна ошибка не губит раунд
    missed(st, kind) {
      if (!GOOD[kind]) return st;
      return { ...st, streak: Math.max(0, (rules.multiplier(st.streak) - 2) * STREAK_STEP) };
    },
    // В финальной метели золота вдвое больше, ошибок чуть больше
    kindFor(roll, finale) {
      const [photo, gold, err, ice] = finale ? [0.38, 0.68, 0.94, 0.97] : [0.52, 0.68, 0.91, 0.955];
      if (roll < photo) return 'photo';
      if (roll < gold) return 'gold';
      if (roll < err) return 'err503';
      return roll < ice ? 'ice' : 'gift';
    },
    cleanBonus: (st) => (st.hits === 0 && st.photo + st.gold >= 10 ? CLEAN_BONUS : 0),
  };

  let isOpen = false;
  let phase = 'idle'; // 'play' | 'done' | 'idle'
  let raf = 0;
  let lastTs = 0;
  let spawnAcc = 0;
  let releaseTrap = null;
  let audioCtx = null;

  let st = rules.newScore();
  let best = 0;
  let isNewRecord = false;
  let cleanBonus = 0;
  let hold = '';       // 'start' — ждём первого движения, 'pause' — окно потеряло фокус
  let slowLeft = 0;    // сколько секунд ещё действует льдинка
  let wideLeft = 0;    // сколько секунд ещё действует подарок
  let finaleSaid = false;
  let lastSpawn = null;
  let canvasRect = null;
  let timeLeft = ROUND_SEC;
  let shieldX = GAME_W / 2;
  let targetX = null;
  let keyDir = 0;
  let leftHeld = false;
  let rightHeld = false;
  let hudNodes = null;
  let hudLast = { score: '', combo: '', streak: '', time: '' };
  let items = [];
  let sparks = [];
  let floatTexts = [];
  let flashTime = 0;
  let flashColor = '#34d399';
  let stars = [];

  const motionQuery = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : null;
  const isReducedMotion = () => !!(motionQuery && motionQuery.matches);

  function loadBest() {
    if (App.storage && typeof App.storage.get === 'function') {
      const n = Number(App.storage.get(BEST_KEY, '0'));
      return Number.isFinite(n) && n > 0 ? Math.trunc(n) : 0;
    }
    return 0;
  }

  function saveBest(val) {
    if (App.storage && typeof App.storage.set === 'function') {
      App.storage.set(BEST_KEY, String(Math.max(0, Math.trunc(val))));
    }
  }

  function rankForScore(pts) {
    const s = Number(pts) || 0;
    return RANKS.find((r) => s >= r.min) || RANKS[RANKS.length - 1];
  }

  // Ближайшее звание выше текущего счёта или null, если выше некуда
  function nextRank(pts) {
    const s = Number(pts) || 0;
    return RANKS.filter((r) => r.min > s).pop() || null;
  }

  const num = (n) => (fmt ? fmt.num(n) : String(n));
  const points = (n) => `${num(n)} ${fmt && fmt.plural ? fmt.plural(n, 'очко', 'очка', 'очков') : 'очков'}`;
  const shieldW = () => (wideLeft > 0 ? SHIELD_W * WIDE_SCALE : SHIELD_W);

  function playTone(freq, dur, vol, type = 'sine') {
    if (App.festive && typeof App.festive.garlandSoundOn === 'function' && !App.festive.garlandSoundOn()) return;
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      if (!audioCtx) audioCtx = new AC();
      if (audioCtx.state === 'suspended' && typeof audioCtx.resume === 'function') {
        audioCtx.resume().catch(() => {});
      }
      const now = audioCtx.currentTime;
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.type = type;
      osc.frequency.setValueAtTime(freq, now);
      gain.gain.setValueAtTime(vol, now);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + dur);
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.start(now);
      osc.stop(now + dur + 0.02);
    } catch (e) { /* без звука */ }
  }

  function initStars() {
    stars = Array.from({ length: 34 }, (_, i) => ({
      x: ((i * 97) % GAME_W) + 8,
      y: ((i * 53) % (GAME_H - 60)) + 10,
      r: (i % 3 === 0) ? 1.8 : 1.1,
      spd: 14 + (i % 4) * 8,
      phase: i * 0.7,
    }));
  }

  function spawnItem(startY = -20) {
    const kind = rules.kindFor(Math.random(), timeLeft <= FINALE_SEC);
    const elapsed = ROUND_SEC - timeLeft;
    let x = 28 + Math.random() * (GAME_W - 56);
    // Ошибка и файл не падают вплотную друг за другом: такую пару щитом не разделить
    if (lastSpawn && elapsed - lastSpawn.at < 0.6 && Math.abs(x - lastSpawn.x) < 70
        && (kind === 'err503') !== (lastSpawn.kind === 'err503')) {
      x = lastSpawn.x + (lastSpawn.x < GAME_W / 2 ? 110 : -110);
    }
    lastSpawn = { kind, x, at: elapsed };
    const speedScale = isReducedMotion() ? 0.65 : 1;
    items.push({
      kind,
      x,
      y: startY,
      r: RADIUS[kind],
      vy: (SPEED[kind] + Math.random() * 65 + elapsed * 2.4) * speedScale,
      drift: (Math.random() - 0.5) * 26,
      rot: Math.random() * 6.28,
      vrot: (Math.random() - 0.5) * 2.2,
    });
  }

  function emitSparks(x, y, color, count = 10) {
    if (isReducedMotion()) return;
    for (let i = 0; i < count; i++) {
      const a = (Math.PI * 2 * i) / count + Math.random() * 0.4;
      const spd = 45 + Math.random() * 95;
      sparks.push({
        x, y,
        vx: Math.cos(a) * spd,
        vy: Math.sin(a) * spd - 20,
        r: 1.8 + Math.random() * 2.2,
        color,
        life: 0.42,
        maxLife: 0.42,
      });
    }
  }

  function addFloatText(x, y, text, color, life = 0.75) {
    floatTexts.push({ x, y, text, color, life, maxLife: life });
  }

  function stopLoop() {
    if (raf && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(raf);
    raf = 0;
    lastTs = 0;
  }

  function updateHud() {
    if (!hudNodes) {
      hudNodes = {
        score: byId('nyg-score'),
        combo: byId('nyg-combo'),
        streak: byId('nyg-streak'),
        time: byId('nyg-time'),
      };
    }
    const mult = rules.multiplier(st.streak);
    const nextScore = fmt ? fmt.num(st.score) : String(st.score);
    const nextCombo = `×${mult}`;
    const nextStreak = mult >= MAX_MULT ? 'Множитель: предел' : `Серия ${st.streak % STREAK_STEP} из ${STREAK_STEP}`;
    const sec = Math.max(0, Math.ceil(timeLeft));
    const nextTime = `${sec} с`;
    if (hudLast.score !== nextScore) { hudLast.score = nextScore; App.text(hudNodes.score, nextScore); }
    if (hudLast.combo !== nextCombo) { hudLast.combo = nextCombo; App.text(hudNodes.combo, nextCombo); }
    if (hudLast.streak !== nextStreak) { hudLast.streak = nextStreak; App.text(hudNodes.streak, nextStreak); }
    if (hudLast.time !== nextTime) { hudLast.time = nextTime; App.text(hudNodes.time, nextTime); }
  }

  function catchItem(it) {
    const mult = rules.multiplier(st.streak);
    st = rules.caught(st, it.kind);
    if (GOOD[it.kind]) {
      const gold = it.kind === 'gold';
      const light = gold ? '#fde68a' : '#6ee7b7';
      flashColor = gold ? '#f5d076' : '#34d399';
      flashTime = gold ? 0.22 : 0.16;
      emitSparks(it.x, SHIELD_Y, light, gold ? 14 : 9);
      addFloatText(it.x, SHIELD_Y - 12, `+${GOOD[it.kind] * mult}${gold ? ' ★' : ''}`, light);
      playTone((gold ? 880 : 587) + mult * (gold ? 90 : 65), gold ? 0.14 : 0.09, gold ? 0.045 : 0.035, gold ? 'sine' : 'triangle');
      // Новая ступень множителя: подпись над щитом и короткий высокий звук
      const now = rules.multiplier(st.streak);
      if (now > mult) {
        addFloatText(shieldX, SHIELD_Y - 30, `множитель ×${now}`, '#ffffff', 1);
        playTone(1175, 0.16, 0.035, 'sine');
      }
    } else if (it.kind === 'err503') {
      flashColor = '#ef4444';
      flashTime = 0.24;
      emitSparks(it.x, SHIELD_Y, '#fca5a5', 12);
      addFloatText(it.x, SHIELD_Y - 12, '−15 (503)', '#fca5a5');
      playTone(190, 0.14, 0.05, 'sawtooth');
    } else {
      const ice = it.kind === 'ice';
      if (ice) slowLeft = SLOW_SEC; else wideLeft = WIDE_SEC;
      flashColor = ice ? '#a5d8ff' : '#f5d076';
      flashTime = 0.22;
      emitSparks(it.x, SHIELD_Y, flashColor, 12);
      addFloatText(it.x, SHIELD_Y - 12, ice ? 'метель тише' : 'щит шире', flashColor, 1);
      playTone(ice ? 1320 : 990, 0.2, 0.04, 'sine');
    }
  }

  function stepGame(dt) {
    timeLeft = Math.max(0, timeLeft - dt);
    if (timeLeft <= 0) {
      finishRound();
      return;
    }

    // Движение щита клавиатурой или курсором
    if (keyDir !== 0) {
      targetX = null;
      shieldX += keyDir * 390 * dt;
    } else if (targetX != null) {
      shieldX += (targetX - shieldX) * Math.min(1, dt * 18);
    }
    if (slowLeft > 0) slowLeft = Math.max(0, slowLeft - dt);
    if (wideLeft > 0) wideLeft = Math.max(0, wideLeft - dt);
    const sw = shieldW();
    const minX = sw / 2 + 12;
    const maxX = GAME_W - sw / 2 - 12;
    shieldX = Math.max(minX, Math.min(maxX, shieldX));

    // Фоновые снежинки
    const snowScale = isReducedMotion() ? 0.35 : 1;
    for (const s of stars) {
      s.y += s.spd * snowScale * dt;
      s.x += Math.sin(s.phase + timeLeft * 0.9) * 8 * snowScale * dt;
      if (s.y > GAME_H + 6) {
        s.y = -6;
        s.x = Math.random() * GAME_W;
      }
    }

    // Спаун падающих объектов
    spawnAcc += dt;
    const finale = timeLeft <= FINALE_SEC;
    if (finale && !finaleSaid) {
      finaleSaid = true;
      addFloatText(GAME_W / 2, 78, 'Финальная метель: золота больше', '#fde68a', 1.8);
      playTone(660, 0.18, 0.04, 'triangle');
    }
    const spawnEvery = Math.max(0.3, 0.56 - (ROUND_SEC - timeLeft) * 0.008) * (finale ? 0.8 : 1);
    if (spawnAcc >= spawnEvery) {
      spawnAcc -= spawnEvery;
      spawnItem(-20);
    }

    const alive = [];
    const shieldLeft = shieldX - sw / 2 - 4;
    const shieldRight = shieldX + sw / 2 + 4;
    const shieldTop = SHIELD_Y - 6;
    const shieldBot = SHIELD_Y + SHIELD_H + 6;
    const fall = slowLeft > 0 ? 0.5 : 1;

    for (const it of items) {
      it.y += it.vy * fall * dt;
      it.x += it.drift * dt;
      it.rot += it.vrot * dt;
      if (it.x < 18 || it.x > GAME_W - 18) it.drift *= -1;

      const hit = (
        it.x >= shieldLeft && it.x <= shieldRight &&
        it.y + it.r >= shieldTop && it.y - it.r <= shieldBot
      );
      if (hit) {
        catchItem(it);
        continue;
      }
      if (it.y - it.r <= GAME_H + 10) {
        alive.push(it);
        continue;
      }
      const before = rules.multiplier(st.streak);
      st = rules.missed(st, it.kind);
      const after = rules.multiplier(st.streak);
      if (after < before) {
        addFloatText(Math.max(48, Math.min(GAME_W - 48, it.x)), GAME_H - 8, `мимо · ×${after}`, '#94a3b8');
      }
    }
    items = alive;

    if (flashTime > 0) flashTime = Math.max(0, flashTime - dt);

    sparks = sparks.filter((p) => {
      p.life -= dt;
      if (p.life <= 0) return false;
      p.x += p.vx * dt;
      p.y += p.vy * dt;
      p.vy += 170 * dt;
      return true;
    });

    floatTexts = floatTexts.filter((ft) => {
      ft.life -= dt;
      if (ft.life <= 0) return false;
      ft.y -= 34 * dt;
      return true;
    });

    updateHud();
  }

  function drawItem(ctx, it) {
    ctx.save();
    ctx.translate(it.x, it.y);
    ctx.rotate(it.rot * 0.28);
    if (it.kind === 'photo') {
      const grad = ctx.createLinearGradient(-11, -11, 11, 11);
      grad.addColorStop(0, '#34d399');
      grad.addColorStop(1, '#38bdf8');
      ctx.fillStyle = grad;
      ctx.strokeStyle = 'rgba(255,255,255,0.65)';
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      if (typeof ctx.roundRect === 'function') ctx.roundRect(-11, -9, 22, 18, 4);
      else ctx.rect(-11, -9, 22, 18);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = 'rgba(6,16,28,0.62)';
      ctx.beginPath();
      ctx.arc(-3.5, -2.5, 2.2, 0, Math.PI * 2);
      ctx.fill();
      ctx.beginPath();
      ctx.moveTo(-7, 6);
      ctx.lineTo(-1, 0);
      ctx.lineTo(3, 4);
      ctx.lineTo(6, 1.5);
      ctx.lineTo(8, 6);
      ctx.closePath();
      ctx.fill();
    } else if (it.kind === 'gold') {
      const halo = ctx.createRadialGradient(0, 0, 2, 0, 0, 20);
      halo.addColorStop(0, 'rgba(253,230,138,0.55)');
      halo.addColorStop(1, 'rgba(253,230,138,0)');
      ctx.fillStyle = halo;
      ctx.beginPath();
      ctx.arc(0, 0, 20, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = '#fde68a';
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      for (let i = 0; i < 8; i++) {
        const rad = i % 2 === 0 ? 13 : 5.2;
        const a = -Math.PI / 2 + (i * Math.PI) / 4;
        const px = Math.cos(a) * rad;
        const py = Math.sin(a) * rad;
        if (i === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      }
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
    } else if (it.kind === 'err503') {
      ctx.fillStyle = 'rgba(239,68,68,0.92)';
      ctx.strokeStyle = '#fecaca';
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      for (let i = 0; i < 6; i++) {
        const a = (i * Math.PI) / 3;
        const px = Math.cos(a) * 14;
        const py = Math.sin(a) * 14;
        if (i === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      }
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = '#ffffff';
      ctx.font = '700 9px "Segoe UI",Inter,sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('503', 0, 0.5);
    } else if (it.kind === 'ice') {
      ctx.strokeStyle = '#a5d8ff';
      ctx.lineWidth = 2.2;
      ctx.lineCap = 'round';
      ctx.beginPath();
      for (let i = 0; i < 3; i++) {
        const a = (i * Math.PI) / 3;
        ctx.moveTo(Math.cos(a) * -12, Math.sin(a) * -12);
        ctx.lineTo(Math.cos(a) * 12, Math.sin(a) * 12);
      }
      ctx.stroke();
      ctx.fillStyle = '#e0f2fe';
      ctx.beginPath();
      ctx.arc(0, 0, 3.2, 0, Math.PI * 2);
      ctx.fill();
    } else {
      // Подарок: коробка с лентой и бантом
      ctx.fillStyle = '#f5d076';
      ctx.strokeStyle = 'rgba(255,255,255,0.7)';
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      if (typeof ctx.roundRect === 'function') ctx.roundRect(-11, -7, 22, 17, 3);
      else ctx.rect(-11, -7, 22, 17);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = '#0f766e';
      ctx.fillRect(-2, -7, 4, 17);
      ctx.fillRect(-11, -0.5, 22, 3.5);
      ctx.beginPath();
      ctx.arc(-3.6, -9.5, 3, 0, Math.PI * 2);
      ctx.arc(3.6, -9.5, 3, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  }

  function drawGame() {
    const canvas = byId('nyg-canvas');
    if (!canvas || typeof canvas.getContext !== 'function') return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const pw = Math.round(GAME_W * dpr);
    const ph = Math.round(GAME_H * dpr);
    if (canvas.width !== pw || canvas.height !== ph) {
      canvas.width = pw;
      canvas.height = ph;
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    // Ночное полярное небо внутри арены
    const sky = ctx.createLinearGradient(0, 0, 0, GAME_H);
    sky.addColorStop(0, '#070b14');
    sky.addColorStop(0.65, '#0c1626');
    sky.addColorStop(1, '#101d30');
    ctx.fillStyle = sky;
    ctx.fillRect(0, 0, GAME_W, GAME_H);

    // Мягкое сияние в верхней части
    const aura = ctx.createRadialGradient(GAME_W * 0.5, 42, 10, GAME_W * 0.5, 42, 240);
    aura.addColorStop(0, 'rgba(45,212,191,0.16)');
    aura.addColorStop(0.55, 'rgba(56,189,248,0.08)');
    aura.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = aura;
    ctx.fillRect(0, 0, GAME_W, GAME_H);

    // Снежинки фона
    for (const s of stars) {
      ctx.fillStyle = 'rgba(218,236,255,0.48)';
      ctx.beginPath();
      ctx.arc(s.x, s.y, s.r, 0, Math.PI * 2);
      ctx.fill();
    }

    // Линия горизонта
    ctx.strokeStyle = 'rgba(255,255,255,0.08)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(16, SHIELD_Y + SHIELD_H + 8);
    ctx.lineTo(GAME_W - 16, SHIELD_Y + SHIELD_H + 8);
    ctx.stroke();

    // Объекты
    for (const it of items) drawItem(ctx, it);

    // Щит-хранилище игрока
    ctx.save();
    const sw = shieldW();
    const sx = shieldX - sw / 2;
    const sg = ctx.createLinearGradient(sx, SHIELD_Y, sx + sw, SHIELD_Y + SHIELD_H);
    if (flashTime > 0) {
      sg.addColorStop(0, flashColor);
      sg.addColorStop(1, '#34d399');
    } else {
      sg.addColorStop(0, '#34d399');
      sg.addColorStop(0.55, '#10b981');
      sg.addColorStop(1, '#38bdf8');
    }
    ctx.shadowColor = flashTime > 0 ? flashColor : 'rgba(52,211,153,0.48)';
    ctx.shadowBlur = flashTime > 0 ? 18 : 12;
    ctx.fillStyle = sg;
    ctx.beginPath();
    if (typeof ctx.roundRect === 'function') ctx.roundRect(sx, SHIELD_Y, sw, SHIELD_H, 8);
    else ctx.rect(sx, SHIELD_Y, sw, SHIELD_H);
    ctx.fill();
    ctx.strokeStyle = wideLeft > 0 ? '#f5d076' : 'rgba(255,255,255,0.65)';
    ctx.lineWidth = 1.2;
    ctx.stroke();
    ctx.restore();

    // Искры
    for (const p of sparks) {
      ctx.globalAlpha = Math.max(0, p.life / p.maxLife);
      ctx.fillStyle = p.color;
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.globalAlpha = 1;

    // Всплывающие очки
    ctx.font = '700 13px "Segoe UI",Inter,sans-serif';
    ctx.textAlign = 'center';
    for (const ft of floatTexts) {
      ctx.globalAlpha = Math.max(0, ft.life / ft.maxLife);
      ctx.fillStyle = ft.color;
      ctx.fillText(ft.text, ft.x, ft.y);
    }
    ctx.globalAlpha = 1;

    // Действующие бонусы: подпись и убывающая полоска в верхнем углу
    ctx.textAlign = 'left';
    ctx.font = '600 12px "Segoe UI",Inter,sans-serif';
    let ey = 22;
    for (const [left, total, label, color] of [
      [slowLeft, SLOW_SEC, 'Метель тише', '#a5d8ff'],
      [wideLeft, WIDE_SEC, 'Щит шире', '#f5d076'],
    ]) {
      if (left <= 0) continue;
      ctx.fillStyle = color;
      ctx.fillText(label, 14, ey);
      ctx.globalAlpha = 0.28;
      ctx.fillRect(14, ey + 6, 76, 3);
      ctx.globalAlpha = 1;
      ctx.fillRect(14, ey + 6, 76 * (left / total), 3);
      ey += 26;
    }

    if (hold) {
      ctx.fillStyle = 'rgba(7,11,20,0.6)';
      ctx.fillRect(0, 0, GAME_W, GAME_H);
      ctx.textAlign = 'center';
      ctx.fillStyle = '#ffffff';
      ctx.font = '700 26px "Segoe UI",Inter,sans-serif';
      ctx.fillText(hold === 'pause' ? 'Пауза' : 'Готовы?', GAME_W / 2, GAME_H / 2 - 10);
      ctx.fillStyle = 'rgba(226,232,240,0.9)';
      ctx.font = '500 16px "Segoe UI",Inter,sans-serif';
      ctx.fillText(hold === 'pause' ? 'Нажмите на поле, чтобы продолжить' : 'Двиньте щит, и время пойдёт', GAME_W / 2, GAME_H / 2 + 18);
    }
  }

  function frame(ts) {
    raf = 0;
    if (!isOpen || phase !== 'play' || hold) return;
    const dt = lastTs ? Math.min(0.05, Math.max(0.004, (ts - lastTs) / 1000)) : 0.016;
    lastTs = ts;
    stepGame(dt);
    if (phase === 'play') {
      drawGame();
      if (typeof requestAnimationFrame === 'function') raf = requestAnimationFrame(frame);
    }
  }

  // Снимает заставку «Готовы?» или паузу и запускает время раунда
  function resume() {
    if (!isOpen || phase !== 'play' || !hold) return;
    hold = '';
    lastTs = 0;
    if (!raf && typeof requestAnimationFrame === 'function') raf = requestAnimationFrame(frame);
  }

  // Окно потеряло фокус или вкладку свернули: время раунда не тратится впустую
  function pause() {
    if (!isOpen || phase !== 'play' || hold) return;
    hold = 'pause';
    leftHeld = false;
    rightHeld = false;
    keyDir = 0;
    stopLoop();
    drawGame();
  }

  const onVisibility = () => { if (document.hidden) pause(); };
  const dropRect = () => { canvasRect = null; };

  function renderPlayView() {
    const body = byId('ny-game-body');
    if (!body) return;
    App.html(body, `<div class="nyg-head">
        <div class="ys-badge">${icon('gamepad')}Новогодняя мини-игра</div>
        <h2 id="ny-game-title">Спаси архив в метель</h2>
        <p class="nyg-sub">Ловите щитом фото и золотые воспоминания, уклоняйтесь от ошибок <b>503</b>. Три файла подряд поднимают множитель до ×${MAX_MULT}, упущенный файл его снижает. Управление: мышь, палец или стрелки <code>←</code> <code>→</code>.</p>
      </div>
      <div class="nyg-hud">
        <div class="nyg-stat"><span class="tiny">Очки</span><b id="nyg-score">0</b></div>
        <div class="nyg-stat"><span class="tiny" id="nyg-streak">Множитель</span><b id="nyg-combo">×1</b></div>
        <div class="nyg-stat"><span class="tiny">Осталось</span><b id="nyg-time">${ROUND_SEC} с</b></div>
        <div class="nyg-stat"><span class="tiny">Рекорд</span><b>${esc(num(best))}</b></div>
      </div>
      <div class="nyg-stage">
        <canvas id="nyg-canvas" class="nyg-canvas" width="${GAME_W}" height="${GAME_H}" aria-label="Игровое поле мини-игры Спаси архив в метель"></canvas>
      </div>
      <div class="nyg-legend tiny">
        <span><i class="nyg-dot photo"></i>Фото: +10</span>
        <span><i class="nyg-dot gold"></i>Золотое воспоминание: +30</span>
        <span><i class="nyg-dot err"></i>Ошибка 503: −15 и сброс множителя</span>
        <span><i class="nyg-dot ice"></i>Льдинка: метель тише</span>
        <span><i class="nyg-dot gift"></i>Подарок: щит шире</span>
      </div>`);

    const canvas = byId('nyg-canvas');
    canvasRect = null;
    hudNodes = {
      score: byId('nyg-score'),
      combo: byId('nyg-combo'),
      streak: byId('nyg-streak'),
      time: byId('nyg-time'),
    };
    hudLast = { score: '0', combo: '×1', streak: '', time: `${ROUND_SEC} с` };
    if (canvas && typeof canvas.addEventListener === 'function') {
      const movePointer = (ev) => {
        if (!ev || typeof ev.clientX !== 'number' || typeof canvas.getBoundingClientRect !== 'function') return;
        // Рамку поля меряем один раз, а не на каждое движение мыши: замер заставляет браузер пересчитывать вёрстку
        if (!canvasRect) canvasRect = canvas.getBoundingClientRect();
        if (canvasRect.width > 0) targetX = ((ev.clientX - canvasRect.left) / canvasRect.width) * GAME_W;
        // С паузы снимает только нажатие: мышь над окном без фокуса тоже шлёт движения
        if (hold === 'start' || ev.type === 'pointerdown') resume();
      };
      canvas.addEventListener('pointerdown', (ev) => {
        canvasRect = null;
        if (ev && ev.pointerId != null && typeof canvas.setPointerCapture === 'function') {
          try { canvas.setPointerCapture(ev.pointerId); } catch (e) { /* игнор */ }
        }
        movePointer(ev);
      });
      canvas.addEventListener('pointermove', movePointer);
    }
    updateHud();
    drawGame();
  }

  function renderDoneView() {
    const body = byId('ny-game-body');
    if (!body) return;
    const rank = rankForScore(st.score);
    const next = nextRank(st.score);
    const facts = [`Лучшая серия: ${fmt ? fmt.files(st.bestStreak) : st.bestStreak} подряд`];
    if (cleanBonus) facts.push(`Чистый раунд без ошибок 503: +${cleanBonus}`);
    if (next) facts.push(`До звания «${next.title}» — ${points(next.min - st.score)}`);
    App.html(body, `<div class="nyg-done">
        <div class="ys-badge">${icon('award')}${esc(rank.title)}</div>
        <h2 id="ny-game-title">${isNewRecord ? 'Новый личный рекорд!' : 'Раунд завершён!'}</h2>
        <p class="nyg-sub">${esc(rank.badge)}. Вы можете сохранить свой рекорд в новогоднем пожелании — оно попадёт на доску «Нас поддерживают» и украсит ёлку проекта.</p>
        <div class="nyg-result-grid">
          <div class="ys-kpi ok"><span class="ys-kpi-l">Ваш счёт</span><b class="num">${esc(num(st.score))}</b><span class="tiny">${isNewRecord ? 'личный рекорд!' : `рекорд: ${esc(num(best))}`}</span></div>
          <div class="ys-kpi gold"><span class="ys-kpi-l">Поймано файлов</span><b class="num">${esc(num(st.photo + st.gold))}</b><span class="tiny">золотых: ${st.gold} · ошибок 503: ${st.hits}</span></div>
        </div>
        <div class="ys-facts">${facts.map((f) => `<span class="ys-fact">${icon('sparkles')}${esc(f)}</span>`).join('')}</div>
        <div class="row nyg-actions">
          <button type="button" class="primary" data-action="ny-game-donate">${icon('gift')}Записать рекорд на ёлку и поддержать</button>
          <button type="button" data-action="ny-game-restart">${icon('refresh')}Сыграть ещё раз</button>
          <button type="button" class="ghost small" data-action="ny-game-copy">${icon('copy')}Скопировать результат</button>
        </div>
      </div>`);
  }

  function finishRound() {
    if (phase !== 'play') return;
    stopLoop();
    phase = 'done';
    hold = '';
    cleanBonus = rules.cleanBonus(st);
    st = { ...st, score: st.score + cleanBonus };
    const prev = best;
    isNewRecord = st.score > best;
    if (isNewRecord) {
      best = st.score;
      saveBest(best);
    }
    if (App.festive && typeof App.festive.paint === 'function') App.festive.paint();
    if (isNewRecord && App.render && App.state && App.state.route === 'support') App.render();
    renderDoneView();
    if (App.festive && typeof App.festive.burst === 'function' && st.score >= RANKS[2].min) App.festive.burst();
    if (prev > 0 && isNewRecord) App.toast(`Новый рекорд: ${points(best)}!`, 'ok', 3500);
  }

  function startRound() {
    stopLoop();
    phase = 'play';
    hold = 'start';
    st = rules.newScore();
    cleanBonus = 0;
    isNewRecord = false;
    timeLeft = ROUND_SEC;
    best = loadBest();
    shieldX = GAME_W / 2;
    targetX = null;
    leftHeld = false;
    rightHeld = false;
    keyDir = 0;
    hudNodes = null;
    items = [];
    sparks = [];
    floatTexts = [];
    spawnAcc = 0;
    flashTime = 0;
    slowLeft = 0;
    wideLeft = 0;
    finaleSaid = false;
    lastSpawn = null;
    initStars();
    // Четыре предмета уже на поле: под заставкой «Готовы?» видно, что ловить и чего избегать
    ['photo', 'gold', 'err503', 'photo'].forEach((kind, i) => {
      items.push({
        kind,
        x: 95 + i * 115,
        y: [54, 118, 178, 224][i],
        r: RADIUS[kind],
        vy: 155,
        drift: (i % 2 === 0 ? 12 : -12),
        rot: i * 0.6,
        vrot: 0.9,
      });
    });
    // Время пойдёт с первого движения щита: resume() запускает кадры
    renderPlayView();
  }

  function syncKeyDir() {
    keyDir = (rightHeld ? 1 : 0) - (leftHeld ? 1 : 0);
  }

  function onKeyDown(e) {
    if (!isOpen || phase !== 'play' || !e) return;
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      if (typeof e.preventDefault === 'function') e.preventDefault();
    }
    if (e.key === 'ArrowLeft' || e.key === 'a' || e.key === 'A' || e.key === 'ф' || e.key === 'Ф') {
      leftHeld = true;
      syncKeyDir();
      resume();
    } else if (e.key === 'ArrowRight' || e.key === 'd' || e.key === 'D' || e.key === 'в' || e.key === 'В') {
      rightHeld = true;
      syncKeyDir();
      resume();
    }
  }

  function onKeyUp(e) {
    if (!e) return;
    if (e.key === 'ArrowLeft' || e.key === 'a' || e.key === 'A' || e.key === 'ф' || e.key === 'Ф') {
      leftHeld = false;
      syncKeyDir();
    } else if (e.key === 'ArrowRight' || e.key === 'd' || e.key === 'D' || e.key === 'в' || e.key === 'В') {
      rightHeld = false;
      syncKeyDir();
    }
  }

  function closeModal() {
    if (!isOpen) return;
    isOpen = false;
    phase = 'idle';
    stopLoop();
    if (typeof document.removeEventListener === 'function') {
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('keyup', onKeyUp);
      document.removeEventListener('visibilitychange', onVisibility);
    }
    if (typeof window.removeEventListener === 'function') {
      window.removeEventListener('blur', pause);
      window.removeEventListener('resize', dropRect);
      window.removeEventListener('scroll', dropRect, true);
    }
    hudNodes = null;
    leftHeld = false;
    rightHeld = false;
    keyDir = 0;
    const root = byId('ny-game-root');
    if (root) {
      root.classList.add('hidden');
      App.html(root, '');
    }
    if (releaseTrap) {
      releaseTrap();
      releaseTrap = null;
    }
  }

  function openModal() {
    hudNodes = null;
    leftHeld = false;
    rightHeld = false;
    keyDir = 0;
    const root = byId('ny-game-root');
    if (!root) return;
    isOpen = true;
    root.classList.remove('hidden');
    App.html(root, `<div class="ys-backdrop" data-action="ny-game-close"></div>
      <div class="ys-modal nyg-modal" id="ny-game-box" role="dialog" aria-modal="true" aria-labelledby="ny-game-title">
        <button type="button" class="ys-close ghost small" data-action="ny-game-close" aria-label="Закрыть мини-игру">${icon('x')}</button>
        <div id="ny-game-body"></div>
      </div>`);
    if (releaseTrap) releaseTrap();
    if (App.trapFocus) releaseTrap = App.trapFocus(byId('ny-game-box'), closeModal);
    if (typeof document.addEventListener === 'function') {
      document.addEventListener('keydown', onKeyDown);
      document.addEventListener('keyup', onKeyUp);
      document.addEventListener('visibilitychange', onVisibility);
    }
    if (typeof window.addEventListener === 'function') {
      window.addEventListener('blur', pause);
      window.addEventListener('resize', dropRect);
      window.addEventListener('scroll', dropRect, true);
    }
    startRound();
  }

  function buildWishFromResult() {
    const r = rankForScore(st.score);
    const greet = new Date().getMonth() === 0 ? 'С Новым годом!' : 'С наступающим!';
    return `${greet} Набрал(а) ${points(st.score)} (${r.title}) в новогодней игре — спасибо за программу!`;
  }

  async function copyResultText() {
    const r = rankForScore(st.score);
    const text = `Я набрал(а) ${points(st.score)} (${r.title}) в мини-игре «Спаси архив в метель» — Бэкап Яндекс.Диска!`;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        App.toast('Результат скопирован!', 'ok');
        return;
      }
    } catch (e) { /* запасной путь */ }
    App.toast(text, 'info', 6000);
  }

  App.nyGame = {
    open: openModal,
    close: closeModal,
    startRound,
    finishRound,
    rankForScore,
    rules,
    bestScore: () => Math.max(best, loadBest()),
    shouldAutoOpen: () => {
      try { return new URLSearchParams(location.search).get('game') === '1'; } catch (e) { return false; }
    },
  };

  App.action('ny-game-open', () => openModal());
  App.action('ny-game-close', () => closeModal());
  App.action('ny-game-restart', () => startRound());
  App.action('ny-game-copy', () => copyResultText());
  App.action('ny-game-donate', () => {
    const msg = buildWishFromResult();
    closeModal();
    if (typeof App.supportDraftWish === 'function') App.supportDraftWish(msg);
    App.pendingWishScroll = true;
    App.go('#/support');
  });
})();
