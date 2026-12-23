/* Новогодние «Итоги года вашего архива»: модальное окно, локальная генерация
   праздничной PNG-открытки (1080×1350) на HTML5 Canvas и копирование текстовой сводки.
   Никакие личные пути, имена файлов и ссылки в сводку и открытку не попадают. */
(function () {
  'use strict';
  const App = window.App;
  if (!App) return;
  const { esc, fmt, byId } = App;
  const icon = App.icon;

  const CAT_COLORS = {
    photos: '#34c77b',
    videos: '#f5b428',
    documents: '#56b4f5',
    archives: '#e85d75',
    audio: '#b48eff',
    programs: '#fb923c',
    other: '#8aa39d',
  };

  const CARD_THEMES = {
    pine: {
      label: 'Полярная ночь',
      sky: ['#050911', '#0b1424', '#070d18'],
      aura0: 'rgba(230, 204, 146, 0.16)',
      aura1: 'rgba(44, 165, 141, 0.12)',
      frame: 'rgba(230, 204, 146, 0.34)',
      cardBg: 'rgba(14, 24, 39, 0.88)',
      catBg: 'rgba(13, 24, 38, 0.86)',
      pillBg: 'rgba(251, 191, 36, 0.14)',
      pillStroke: 'rgba(251, 191, 36, 0.42)',
      subText: '#8aa8a1',
      hillBack: '#0a1423',
      hillFront: '#101d32',
      ridgeEdge: 'rgba(230, 204, 146, 0.30)',
      badge: ['#e6cc92', '#caa75d', '#1f1606'],
      accentText: '#f1dca7',
    },
    aurora: {
      label: 'Северное сияние',
      sky: ['#050b16', '#0a1b2e', '#06101e'],
      aura0: 'rgba(94, 234, 212, 0.18)',
      aura1: 'rgba(56, 189, 248, 0.14)',
      frame: 'rgba(125, 211, 252, 0.34)',
      cardBg: 'rgba(13, 28, 48, 0.88)',
      catBg: 'rgba(12, 27, 46, 0.86)',
      pillBg: 'rgba(56, 189, 248, 0.14)',
      pillStroke: 'rgba(94, 234, 212, 0.42)',
      subText: '#92b6c4',
      hillBack: '#0a1a2e',
      hillFront: '#102642',
      ridgeEdge: 'rgba(94, 234, 212, 0.30)',
      badge: ['#7dd3fc', '#5eead4', '#061a24'],
      accentText: '#bae6fd',
    },
    ruby: {
      label: 'Винный бархат',
      sky: ['#160810', '#240c18', '#14070e'],
      aura0: 'rgba(230, 204, 146, 0.18)',
      aura1: 'rgba(159, 29, 62, 0.18)',
      frame: 'rgba(229, 164, 180, 0.36)',
      cardBg: 'rgba(38, 14, 26, 0.88)',
      catBg: 'rgba(34, 12, 24, 0.86)',
      pillBg: 'rgba(229, 164, 180, 0.15)',
      pillStroke: 'rgba(230, 204, 146, 0.44)',
      subText: '#c5a4b0',
      hillBack: '#210c17',
      hillFront: '#2e1120',
      ridgeEdge: 'rgba(229, 164, 180, 0.32)',
      badge: ['#f1dca7', '#e5a4b4', '#220a14'],
      accentText: '#f5d0d9',
    },
  };

  let releaseTrap = null;
  let lastData = null;
  let isOpen = false;
  let reqSeq = 0;
  let cardTheme = 'pine';

  function roundRect(ctx, x, y, w, h, r) {
    const rad = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rad, y);
    ctx.arcTo(x + w, y, x + w, y + h, rad);
    ctx.arcTo(x + w, y + h, x, y + h, rad);
    ctx.arcTo(x, y + h, x, y, rad);
    ctx.arcTo(x, y, x + w, y, rad);
    ctx.closePath();
  }

  function wrapText(ctx, text, x, y, maxW, lineH, maxLines) {
    const words = String(text || '').split(/\s+/).filter(Boolean);
    const lines = [];
    let cur = '';
    for (const w of words) {
      const cand = cur ? `${cur} ${w}` : w;
      if (ctx.measureText(cand).width <= maxW || !cur) {
        cur = cand;
      } else {
        lines.push(cur);
        cur = w;
      }
    }
    if (cur) lines.push(cur);
    let shown = lines;
    if (maxLines && lines.length > maxLines) {
      shown = lines.slice(0, maxLines);
      let tail = shown[maxLines - 1];
      while (tail.length > 1 && ctx.measureText(`${tail}…`).width > maxW) {
        tail = tail.slice(0, -1).trimEnd();
      }
      shown[maxLines - 1] = `${tail}…`;
    }
    shown.forEach((line, i) => ctx.fillText(line, x, y + i * lineH));
    return y + shown.length * lineH;
  }

  function drawCrystalStar(ctx, cx, cy, outerR, innerR, color) {
    ctx.save();
    ctx.fillStyle = color;
    ctx.beginPath();
    for (let i = 0; i < 8; i++) {
      const r = i % 2 === 0 ? outerR : innerR;
      const a = -Math.PI / 2 + (i * Math.PI) / 4;
      const px = cx + Math.cos(a) * r;
      const py = cy + Math.sin(a) * r;
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    ctx.closePath();
    ctx.fill();
    ctx.restore();
  }

  function mediaCount(data) {
    const cats = (data && data.categories) || [];
    const ph = cats.find((c) => c.key === 'photos');
    const vd = cats.find((c) => c.key === 'videos');
    return {
      photos: ph ? ph.files : 0,
      videos: vd ? vd.files : 0,
      total: (ph ? ph.files : 0) + (vd ? vd.files : 0),
    };
  }

  function fourthTileData(data) {
    const p = (data && data.people) || {};
    const up = ((data && data.sources) || {}).uploads || {};
    const links = ((data && data.sources) || {}).links || {};
    if (p.named > 0 || p.total_persons > 0) {
      const n = p.named || p.total_persons;
      return {
        label: 'Людей в архиве',
        value: `${fmt.num(n)}`,
        sub: p.faces ? `${fmt.num(p.faces)} ${fmt.plural(p.faces, 'лицо', 'лица', 'лиц')} найдено` : 'сортировка по людям',
      };
    }
    if (up.files > 0) {
      return {
        label: 'Загружено в Безлимит',
        value: fmt.num(up.files),
        sub: up.bytes_text || '',
      };
    }
    if (links.files > 0) {
      return {
        label: 'По публичным ссылкам',
        value: fmt.num(links.files),
        sub: links.bytes_text || '',
      };
    }
    const diskF = (((data && data.sources) || {}).disk || {}).files || 0;
    const unlimF = (((data && data.sources) || {}).unlim || {}).files || 0;
    const activeSrc = (diskF ? 1 : 0) + (unlimF ? 1 : 0);
    return {
      label: 'Источников сохранено',
      value: String(activeSrc),
      sub: activeSrc === 2 ? 'Диск и Безлимит' : diskF ? 'Обычный Диск' : unlimF ? 'Безлимит' : 'готово к старту',
    };
  }

  function holidaySignoff(data, forCanvas) {
    const d = new Date();
    const nextY = (data && data.next_year) || (d.getMonth() === 0 ? d.getFullYear() : d.getFullYear() + 1);
    if (d.getMonth() === 0) return `С Новым ${nextY} годом!`;
    return forCanvas ? `С наступающим ${nextY} годом!` : `С наступающим ${nextY}!`;
  }

  function renderPostcardCanvas(canvas, data) {
    if (!canvas || typeof canvas.getContext !== 'function' || !data) return;
    const W = 1080;
    const H = 1350;
    canvas.width = W;
    canvas.height = H;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const fontDisp = '"Segoe UI Variable Display","Segoe UI",-apple-system,BlinkMacSystemFont,Inter,Roboto,sans-serif';
    const fontBody = '"Segoe UI Variable Text","Segoe UI",-apple-system,BlinkMacSystemFont,Inter,Roboto,sans-serif';

    const ct = CARD_THEMES[cardTheme] || CARD_THEMES.pine;

    // 1. Ночное зимнее небо с мягким сиянием выбранной палитры
    const sky = ctx.createLinearGradient(0, 0, 0, H);
    sky.addColorStop(0, ct.sky[0]);
    sky.addColorStop(0.55, ct.sky[1]);
    sky.addColorStop(1, ct.sky[2]);
    ctx.fillStyle = sky;
    ctx.fillRect(0, 0, W, H);

    const aura = ctx.createRadialGradient(W * 0.5, 220, 20, W * 0.5, 240, 560);
    aura.addColorStop(0, ct.aura0);
    aura.addColorStop(0.5, ct.aura1);
    aura.addColorStop(1, 'rgba(7, 19, 25, 0)');
    ctx.fillStyle = aura;
    ctx.fillRect(0, 0, W, H);

    // 2. Звёзды и лёгкие снежинки на фоне
    const stars = [
      [110, 145, 2.2, 0.55], [220, 195, 1.8, 0.45], [340, 128, 2.5, 0.65], [470, 162, 1.5, 0.4],
      [630, 134, 2.4, 0.6], [760, 185, 1.9, 0.5], [890, 140, 2.8, 0.7], [975, 210, 1.8, 0.45],
      [85, 310, 1.7, 0.38], [995, 355, 2.1, 0.42], [140, 1020, 2, 0.35], [935, 1040, 2.2, 0.4],
      [540, 118, 2.2, 0.5], [820, 275, 1.6, 0.35], [275, 260, 1.6, 0.35],
      [162, 224, 1.4, 0.32], [685, 212, 1.5, 0.36], [912, 295, 1.6, 0.32], [104, 640, 1.5, 0.25], [976, 680, 1.5, 0.25],
    ];
    for (const [sx, sy, sr, sa] of stars) {
      ctx.fillStyle = `rgba(255, 248, 225, ${sa})`;
      ctx.beginPath();
      ctx.arc(sx, sy, sr, 0, Math.PI * 2);
      ctx.fill();
    }

    // 3. Гирлянда с тёплыми стеклянными лампами накаливания вверху открытки
    ctx.strokeStyle = 'rgba(130, 112, 88, 0.55)';
    ctx.lineWidth = 3;
    ctx.beginPath();
    ctx.moveTo(0, 28);
    for (let x = 0; x < W; x += 270) {
      ctx.quadraticCurveTo(x + 135, 72, x + 270, 28);
    }
    ctx.stroke();
    const edisonCols = [
      ['#fff4d6', '#f7dfa8', 'rgba(247,223,168,'],
      ['#ffe8b6', '#eab965', 'rgba(234,185,101,'],
      ['#fff9ea', '#fff1d0', 'rgba(255,241,208,'],
    ];
    for (let i = 0; i < 10; i++) {
      const bx = 54 + i * 108;
      const u = (bx % 270) / 270;
      const by = 28 + 4 * u * (1 - u) * 44;
      const [core, glow, halo] = edisonCols[i % edisonCols.length];

      const hGrad = ctx.createRadialGradient(bx, by + 22, 2, bx, by + 22, 42);
      hGrad.addColorStop(0, `${halo}0.38)`);
      hGrad.addColorStop(0.5, `${halo}0.12)`);
      hGrad.addColorStop(1, `${halo}0)`);
      ctx.fillStyle = hGrad;
      ctx.beginPath();
      ctx.arc(bx, by + 22, 42, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = '#382f28';
      ctx.fillRect(bx - 5, by - 1, 10, 9);

      ctx.beginPath();
      ctx.moveTo(bx - 4, by + 8);
      ctx.bezierCurveTo(bx - 6, by + 13, bx - 10, by + 18, bx - 9.5, by + 26);
      ctx.bezierCurveTo(bx - 9, by + 33, bx - 4, by + 37, bx, by + 37);
      ctx.bezierCurveTo(bx + 4, by + 37, bx + 9, by + 33, bx + 9.5, by + 26);
      ctx.bezierCurveTo(bx + 10, by + 18, bx + 6, by + 13, bx + 4, by + 8);
      ctx.closePath();
      const bGrad = ctx.createRadialGradient(bx - 2, by + 19, 1, bx, by + 23, 14);
      bGrad.addColorStop(0, core);
      bGrad.addColorStop(0.6, glow);
      bGrad.addColorStop(1, 'rgba(180,136,68,0.52)');
      ctx.fillStyle = bGrad;
      ctx.fill();

      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.moveTo(bx - 2.5, by + 13);
      ctx.lineTo(bx - 1.2, by + 24);
      ctx.lineTo(bx, by + 20);
      ctx.lineTo(bx + 1.2, by + 24);
      ctx.lineTo(bx + 2.5, by + 13);
      ctx.stroke();

      ctx.strokeStyle = 'rgba(255,255,255,0.62)';
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.moveTo(bx - 6, by + 17);
      ctx.quadraticCurveTo(bx - 7, by + 24, bx - 4.5, by + 30);
      ctx.stroke();
    }

    // 4. Внутренняя рамка открытки
    roundRect(ctx, 48, 108, W - 96, H - 156, 36);
    ctx.strokeStyle = ct.frame;
    ctx.lineWidth = 2;
    ctx.stroke();

    // 5. Золотой/ледяной бейдж года
    const badgeText = `ИТОГИ ${data.year} ГОДА · БЭКАП ЯНДЕКС.ДИСКА`;
    ctx.font = `700 22px ${fontBody}`;
    const bw = Math.min(W - 180, ctx.measureText(badgeText).width + 64);
    const bx0 = (W - bw) / 2;
    roundRect(ctx, bx0, 154, bw, 50, 25);
    const badgeGrad = ctx.createLinearGradient(bx0, 154, bx0 + bw, 204);
    badgeGrad.addColorStop(0, ct.badge[0]);
    badgeGrad.addColorStop(1, ct.badge[1]);
    ctx.fillStyle = badgeGrad;
    ctx.fill();
    ctx.fillStyle = ct.badge[2];
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(badgeText, W / 2, 180);

    // 6. Звание и подзаголовок
    const rank = data.rank || {};
    ctx.fillStyle = '#f4faf7';
    ctx.font = `700 56px ${fontDisp}`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    let nextY = wrapText(ctx, rank.title || 'Итоги вашего архива', W / 2, 240, W - 180, 66, 2);

    ctx.fillStyle = '#b4cbc4';
    ctx.font = `400 27px ${fontBody}`;
    nextY = wrapText(ctx, rank.subtitle || '', W / 2, nextY + 14, W - 200, 38, 2);

    // 7. Сетка 2×2 главных цифр
    const med = mediaCount(data);
    const fourth = fourthTileData(data);
    const tiles = [
      {
        label: 'Всего спасено',
        value: fmt.num(data.total_files || 0),
        sub: `${fmt.plural(data.total_files || 0, 'файл', 'файла', 'файлов')} на компьютере`,
        dot: '#34c77b',
      },
      {
        label: 'Объём архива',
        value: data.total_bytes_text || '0 Б',
        sub: 'Диск, Безлимит и ссылки',
        dot: '#fbbf24',
      },
      {
        label: 'Фото и видео',
        value: fmt.num(med.total),
        sub: med.total ? `${fmt.num(med.photos)} фото · ${fmt.num(med.videos)} видео` : 'медиафайлов пока нет',
        dot: '#38bdf8',
      },
      {
        label: fourth.label,
        value: fourth.value,
        sub: fourth.sub,
        dot: '#f472b6',
      },
    ];

    const gridTop = Math.max(410, nextY + 34);
    const gap = 24;
    const cardW = (W - 96 * 2 - gap) / 2;
    const cardH = 192;

    tiles.forEach((tile, idx) => {
      const col = idx % 2;
      const row = Math.floor(idx / 2);
      const cx = 96 + col * (cardW + gap);
      const cy = gridTop + row * (cardH + gap);

      roundRect(ctx, cx, cy, cardW, cardH, 24);
      ctx.fillStyle = ct.cardBg;
      ctx.fill();
      ctx.strokeStyle = ct.frame;
      ctx.lineWidth = 1.5;
      ctx.stroke();

      // Тонкий верхний блик грани внутри KPI-плитки
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.09)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(cx + 22, cy + 1.5);
      ctx.lineTo(cx + cardW - 22, cy + 1.5);
      ctx.stroke();

      ctx.fillStyle = tile.dot;
      ctx.beginPath();
      ctx.arc(cx + 34, cy + 40, 7, 0, Math.PI * 2);
      ctx.fill();

      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.fillStyle = ct.subText;
      ctx.font = `600 22px ${fontBody}`;
      ctx.fillText(tile.label, cx + 52, cy + 40);

      ctx.fillStyle = '#ffffff';
      ctx.font = `700 54px ${fontDisp}`;
      ctx.fillText(tile.value, cx + 28, cy + 104, cardW - 56);

      ctx.fillStyle = ct.subText;
      ctx.font = `400 22px ${fontBody}`;
      ctx.fillText(tile.sub, cx + 28, cy + 154, cardW - 56);
    });

    // 8. Состав архива по категориям
    const catTop = gridTop + cardH * 2 + gap + 30;
    const cats = (data.categories || []).slice(0, 5);
    if (cats.length) {
      roundRect(ctx, 96, catTop, W - 192, 160, 24);
      ctx.fillStyle = ct.catBg;
      ctx.fill();
      ctx.strokeStyle = ct.frame;
      ctx.lineWidth = 1.2;
      ctx.stroke();

      ctx.textAlign = 'left';
      ctx.textBaseline = 'top';
      ctx.fillStyle = '#d3e5e0';
      ctx.font = `600 23px ${fontBody}`;
      ctx.fillText('Состав архива по типам файлов', 124, catTop + 22);

      const barX = 124;
      const barY = catTop + 66;
      const barW = W - 248;
      const barH = 22;
      roundRect(ctx, barX, barY, barW, barH, 11);
      ctx.fillStyle = 'rgba(255,255,255,0.08)';
      ctx.fill();

      ctx.save();
      roundRect(ctx, barX, barY, barW, barH, 11);
      ctx.clip();
      let sx = barX;
      const sumFiles = cats.reduce((acc, c) => acc + (c.files || 0), 0) || 1;
      cats.forEach((c) => {
        const segW = Math.max(8, (barW * (c.files || 0)) / sumFiles);
        ctx.fillStyle = CAT_COLORS[c.key] || CAT_COLORS.other;
        ctx.fillRect(sx, barY, segW - 2, barH);
        sx += segW;
      });
      ctx.restore();

      // Легенда топ-4 категорий
      let lx = 124;
      const ly = catTop + 114;
      ctx.font = `500 21px ${fontBody}`;
      ctx.textBaseline = 'middle';
      for (const c of cats.slice(0, 4)) {
        const txt = `${c.label} ${c.pct}%`;
        const tw = ctx.measureText(txt).width;
        if (lx + tw + 36 > W - 110) break;
        ctx.fillStyle = CAT_COLORS[c.key] || CAT_COLORS.other;
        ctx.beginPath();
        ctx.arc(lx + 7, ly, 6.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = '#c5dbd5';
        ctx.fillText(txt, lx + 20, ly);
        lx += tw + 46;
      }
    }

    // 9. Интересные факты (пилюли)
    const hl = data.highlights || {};
    const pills = [];
    if (hl.busiest_month_label) pills.push(`Пик: ${hl.busiest_month_label}`);
    if (hl.oldest_photo_year) pills.push(`Снимки с ${hl.oldest_photo_year} года`);
    if (hl.largest_file_text) pills.push(`Макс. файл: ${hl.largest_file_text}`);
    if (pills.length) {
      const py = catTop + (cats.length ? 184 : 10);
      ctx.font = `600 21px ${fontBody}`;
      const maxRowW = W - 160;
      const fitted = [];
      let totalW = 0;
      for (const p of pills) {
        const pw = ctx.measureText(p).width + 40;
        const nextW = totalW + (fitted.length ? 16 : 0) + pw;
        if (nextW <= maxRowW || !fitted.length) {
          fitted.push([p, Math.min(pw, maxRowW)]);
          totalW = nextW;
        }
      }
      let px = (W - totalW) / 2;
      fitted.forEach(([text, pw]) => {
        roundRect(ctx, px, py, pw, 44, 22);
        ctx.fillStyle = ct.pillBg;
        ctx.fill();
        ctx.strokeStyle = ct.pillStroke;
        ctx.lineWidth = 1.5;
        ctx.stroke();
        ctx.fillStyle = ct.accentText;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(text, px + pw / 2, py + 23, pw - 24);
        px += pw + 16;
      });
    }

    // 10. Полярные слоистые волны горизонта, боке-блики и хрустальное сияние внизу открытки
    ctx.fillStyle = ct.hillBack;
    ctx.beginPath();
    ctx.moveTo(0, H - 154);
    ctx.bezierCurveTo(280, H - 196, 620, H - 142, W, H - 184);
    ctx.lineTo(W, H);
    ctx.lineTo(0, H);
    ctx.closePath();
    ctx.fill();

    const bokehDots = [
      [148, H - 138, 22, 'rgba(230,204,146,0.16)'],
      [272, H - 156, 12, 'rgba(186,230,253,0.18)'],
      [818, H - 150, 14, 'rgba(186,230,253,0.18)'],
      [932, H - 134, 24, 'rgba(230,204,146,0.16)'],
    ];
    for (const [bx, by, br, bc] of bokehDots) {
      ctx.fillStyle = bc;
      ctx.beginPath();
      ctx.arc(bx, by, br, 0, Math.PI * 2);
      ctx.fill();
    }
    drawCrystalStar(ctx, 148, H - 138, 18, 4.2, ct.accentText);
    drawCrystalStar(ctx, 932, H - 134, 20, 4.6, ct.accentText);

    ctx.fillStyle = ct.hillFront;
    ctx.beginPath();
    ctx.moveTo(0, H - 116);
    ctx.bezierCurveTo(320, H - 146, 720, H - 102, W, H - 126);
    ctx.lineTo(W, H);
    ctx.lineTo(0, H);
    ctx.closePath();
    ctx.fill();

    ctx.strokeStyle = ct.ridgeEdge;
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    ctx.moveTo(0, H - 116);
    ctx.bezierCurveTo(320, H - 146, 720, H - 102, W, H - 126);
    ctx.stroke();

    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = ct.accentText;
    ctx.font = `700 28px ${fontDisp}`;
    ctx.fillText(holidaySignoff(data, true), W / 2, H - 78);

    ctx.fillStyle = '#89a8a0';
    ctx.font = `400 19px ${fontBody}`;
    ctx.fillText('Копия на своём компьютере · Без личных путей и имён', W / 2, H - 40);
  }

  function buildShareText(data) {
    if (!data) return '';
    const med = mediaCount(data);
    const hl = data.highlights || {};
    const p = data.people || {};
    const lines = [
      `Итоги ${data.year} года моего архива (Бэкап Яндекс.Диска):`,
      `• Звание: ${(data.rank && data.rank.title) || 'Хранитель архива'}`,
      `• Спасено: ${fmt.files(data.total_files || 0)} (${data.total_bytes_text || '0 Б'})`,
    ];
    if (med.total) lines.push(`• Фото и видео: ${fmt.num(med.photos)} фото, ${fmt.num(med.videos)} видео`);
    if (p.named > 0) lines.push(`• Распознано людей: ${fmt.num(p.named)} (${fmt.num(p.faces || 0)} ${fmt.plural(p.faces || 0, 'лицо', 'лица', 'лиц')})`);
    if (hl.busiest_month_label) lines.push(`• Самый активный месяц: ${hl.busiest_month_label}`);
    if (hl.oldest_photo_year) lines.push(`• Самые ранние снимки: с ${hl.oldest_photo_year} года`);
    lines.push(holidaySignoff(data, false));
    return lines.join('\n');
  }

  function renderModalContent(data, error) {
    const body = byId('ys-modal-body');
    if (!body) return;
    if (error) {
      App.html(body, `<div class="empty-box"><span class="icon-box err">${icon('alert')}</span>
        <h2 id="ys-modal-title">Не удалось загрузить итоги года</h2>
        <p>${esc(error)}</p>
        <button type="button" class="small" data-action="year-summary-open">${icon('refresh')}Повторить</button></div>`);
      return;
    }
    if (!data) {
      App.html(body, `<div class="ys-loading"><h2 id="ys-modal-title">Итоги года вашего архива</h2>
        <div class="empty">${icon('hourglass')}Собираю итоги года вашего архива…</div></div>`);
      return;
    }
    const med = mediaCount(data);
    const fourth = fourthTileData(data);
    const hl = data.highlights || {};
    const cats = (data.categories || []).slice(0, 6);
    const rank = data.rank || {};

    const catBar = cats.length ? `<div class="ys-cats">
        <div class="ys-cats-head"><span>Состав архива</span><span class="tiny">только обезличенные счётчики</span></div>
        <div class="ys-cat-bar">${cats.map((c) =>
          `<span style="width:${Math.max(2, c.pct)}%;background:${CAT_COLORS[c.key] || CAT_COLORS.other}" title="${esc(`${c.label}: ${fmt.files(c.files)} (${c.pct}%)`)}"></span>`
        ).join('')}</div>
        <div class="ys-cat-legend">${cats.map((c) =>
          `<span><i style="background:${CAT_COLORS[c.key] || CAT_COLORS.other}"></i>${esc(c.label)} <b>${c.pct}%</b> <small>(${fmt.num(c.files)})</small></span>`
        ).join('')}</div>
      </div>` : '';

    const facts = [];
    if (hl.busiest_month_label) facts.push(`Пик сохранений: ${hl.busiest_month_label} (${fmt.files(hl.busiest_month_files || 0)})`);
    if (hl.oldest_photo_year) facts.push(`Снимки в архиве с ${hl.oldest_photo_year} года`);
    if (hl.largest_file_text) facts.push(`Крупнейший файл: ${hl.largest_file_text}`);
    if (hl.first_backup_date && hl.last_backup_date && hl.first_backup_date !== hl.last_backup_date) {
      // «14 февраля — 3 декабря 2026» вместо дат вида 2026-02-14: так пишут люди
      const day = (iso, withYear) => {
        const d = new Date(`${iso}T00:00:00`);
        if (Number.isNaN(d.getTime())) return iso;
        return d.toLocaleDateString('ru-RU', { day: 'numeric', month: 'long', ...(withYear ? { year: 'numeric' } : {}) }).replace(' г.', '');
      };
      const sameYear = hl.first_backup_date.slice(0, 4) === hl.last_backup_date.slice(0, 4);
      facts.push(`Период: ${day(hl.first_backup_date, !sameYear)} — ${day(hl.last_backup_date, true)}`);
    }
    const factsHtml = facts.length
      ? `<div class="ys-facts">${facts.map((f) => `<span class="ys-fact">${icon('sparkles')}${esc(f)}</span>`).join('')}</div>`
      : '';

    const emptyHint = !data.has_data
      ? '<p class="ys-empty-note">Пока нет скачанных файлов — запустите сохранение на Главной, и здесь появятся живые цифры вашего архива.</p>'
      : '';

    App.html(body, `<div class="ys-layout">
      <div class="ys-main">
        <div class="ys-badge">${icon('award')}Итоги ${esc(data.year)} года${data.demo ? ' · демо' : ''}</div>
        <h2 id="ys-modal-title">${esc(rank.title || 'Итоги вашего архива')}</h2>
        <p class="ys-sub">${esc(rank.subtitle || '')}</p>
        ${emptyHint}
        <div class="ys-grid">
          <div class="ys-kpi ok"><span class="ys-kpi-l">Всего спасено</span><b class="num">${fmt.num(data.total_files || 0)}</b><span class="tiny">${fmt.plural(data.total_files || 0, 'файл', 'файла', 'файлов')}</span></div>
          <div class="ys-kpi gold"><span class="ys-kpi-l">Объём архива</span><b class="num">${esc(data.total_bytes_text || '0 Б')}</b><span class="tiny">локально на диске</span></div>
          <div class="ys-kpi info"><span class="ys-kpi-l">Фото и видео</span><b class="num">${fmt.num(med.total)}</b><span class="tiny">${fmt.num(med.photos)} фото · ${fmt.num(med.videos)} видео</span></div>
          <div class="ys-kpi pink"><span class="ys-kpi-l">${esc(fourth.label)}</span><b class="num">${esc(fourth.value)}</b><span class="tiny">${esc(fourth.sub)}</span></div>
        </div>
        ${catBar}
        ${factsHtml}
        <div class="row ys-actions">
          <button type="button" class="primary" data-action="year-summary-download">${icon('download')}Скачать открытку (PNG)</button>
          <button type="button" data-action="year-summary-copy">${icon('copy')}Скопировать текст итогов</button>
          <button type="button" class="btn btn-festive-gold" data-action="year-summary-support">${icon('gift')}Поддержать к Новому году</button>
        </div>
        <p class="tiny ys-privacy">${icon('shield-check')}Открытка собирается прямо в браузере. Никакие имена файлов, пути папок и ссылки в неё не попадают.</p>
      </div>
      <div class="ys-preview-col">
        <div>
          <div class="ys-preview-frame">
            <canvas id="ys-canvas" class="ys-canvas" width="1080" height="1350" aria-label="Предпросмотр новогодней открытки итогов года"></canvas>
          </div>
          <div class="ys-theme-picker" role="group" aria-label="Стиль открытки">
            ${Object.entries(CARD_THEMES).map(([k, v]) =>
              `<button type="button" class="ys-theme-btn${cardTheme === k ? ' active' : ''}" aria-pressed="${cardTheme === k}" data-action="year-summary-theme" data-theme="${esc(k)}">${esc(v.label)}</button>`
            ).join('')}
          </div>
        </div>
      </div>
    </div>`);

    renderPostcardCanvas(byId('ys-canvas'), data);
  }

  function closeModal() {
    if (!isOpen) return;
    isOpen = false;
    const root = byId('year-summary-root');
    if (root) {
      root.classList.add('hidden');
      App.html(root, '');
    }
    if (releaseTrap) {
      releaseTrap();
      releaseTrap = null;
    }
  }

  async function openModal() {
    const root = byId('year-summary-root');
    if (!root) return;
    isOpen = true;
    root.classList.remove('hidden');
    App.html(root, `<div class="ys-backdrop" data-action="year-summary-close"></div>
      <div class="ys-modal" id="ys-modal-box" role="dialog" aria-modal="true" aria-labelledby="ys-modal-title">
        <button type="button" class="ys-close ghost small" data-action="year-summary-close" aria-label="Закрыть итоги года">${icon('x')}</button>
        <div id="ys-modal-body"></div>
      </div>`);
    if (releaseTrap) releaseTrap();
    if (App.trapFocus) releaseTrap = App.trapFocus(byId('ys-modal-box'), closeModal);
    renderModalContent(lastData, null);
    if (App.festive && App.festive.burst) App.festive.burst();

    const seq = ++reqSeq;
    const url = '/api/year_summary' + (App.demo ? `?demo=${encodeURIComponent(App.demo)}` : '');
    const res = await App.api.get(url);
    if (seq !== reqSeq || !isOpen) return;
    if (res.ok && res.data) {
      lastData = res.data;
      renderModalContent(lastData, null);
    } else {
      renderModalContent(null, res.error || 'Не получилось загрузить итоги года');
    }
  }

  function downloadPostcard() {
    if (!lastData) return;
    const canvas = byId('ys-canvas');
    if (!canvas || typeof canvas.toDataURL !== 'function') {
      App.toast('Браузер не смог собрать открытку', 'err');
      return;
    }
    renderPostcardCanvas(canvas, lastData);
    const filename = `yadisk-itogi-${lastData.year || '2026'}.png`;
    try {
      const url = canvas.toDataURL('image/png');
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      if (App.festive && App.festive.burst) App.festive.burst();
      App.toast(`Открытка ${filename} сохранена!`, 'ok');
    } catch (e) {
      App.toast('Не получилось скачать открытку', 'err');
    }
  }

  async function copySummaryText() {
    if (!lastData) return;
    const text = buildShareText(lastData);
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        App.toast('Текст итогов скопирован — можно поделиться!', 'ok');
        return;
      }
    } catch (e) { /* запасной путь */ }
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand('copy');
      App.toast('Текст итогов скопирован!', 'ok');
    } catch (e) {
      App.toast('Не получилось скопировать текст', 'err');
    } finally {
      ta.remove();
    }
  }

  App.yearSummary = {
    open: openModal,
    close: closeModal,
    buildShareText,
    renderPostcardCanvas,
    shouldAutoOpen: () => {
      try { return new URLSearchParams(location.search).get('summary') === '1'; } catch (e) { return false; }
    },
  };

  App.action('year-summary-open', () => openModal());
  App.action('year-summary-close', () => closeModal());
  App.action('year-summary-download', () => downloadPostcard());
  App.action('year-summary-copy', () => copySummaryText());
  App.action('year-summary-support', () => {
    closeModal();
    App.go('#/support');
  });
  App.action('year-summary-theme', (el) => {
    const next = el && el.dataset && el.dataset.theme;
    if (!next || !Object.prototype.hasOwnProperty.call(CARD_THEMES, next)) return;
    cardTheme = next;
    if (lastData) {
      renderModalContent(lastData, null);
      const body = byId('ys-modal-body');
      const activeBtn = body && typeof body.querySelector === 'function'
        ? body.querySelector(`.ys-theme-btn[data-theme="${next}"]`)
        : null;
      if (activeBtn && typeof activeBtn.focus === 'function') activeBtn.focus();
    }
  });
})();
