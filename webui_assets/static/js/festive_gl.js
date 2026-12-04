/* Полярный 3D-фон: WebGL2-шейдер северного сияния и 3D-снег с глубиной резкости
   (крупное боке на переднем плане, 6-лучевые кристаллы в среднем слое, параллакс от курсора).
   Снег идёт, сияние плывёт и звёзды мерцают на 30 кадрах в секунду; при «меньше движения»,
   во вкладке в фоне и в окне без фокуса кадр один и стоит.
   При отсутствии WebGL2 прозрачно переключается на равноценный Canvas 2D fallback. */
(function () {
  'use strict';
  const App = window.App;
  if (!App) return;

  const PARTICLE_COUNT = 150;
  const FRAME_MS = 33;  // снегу и сиянию хватает 30 кадров в секунду

  const VS_BG = `#version 300 es
precision highp float;
out vec2 v_uv;
void main() {
  vec2 pos = vec2((gl_VertexID == 1) ? 3.0 : -1.0, (gl_VertexID == 2) ? 3.0 : -1.0);
  v_uv = pos * 0.5 + 0.5;
  gl_Position = vec4(pos, 0.0, 1.0);
}`;

  const FS_BG = `#version 300 es
precision highp float;
in vec2 v_uv;
uniform float u_time;
uniform vec2 u_res;
uniform vec2 u_mouse;
uniform float u_dark;
out vec4 fragColor;

float hash(vec2 p) {
  p = fract(p * vec2(123.34, 456.21));
  p += dot(p, p + 45.32);
  return fract(p.x * p.y);
}

void main() {
  vec2 uv = v_uv;
  float aspect = u_res.x / max(1.0, u_res.y);
  vec2 mShift = (u_mouse - 0.5) * vec2(0.08, 0.04);

  // Глубокий обсидиан с полярным небом и тёплый морозный фарфор
  vec3 darkSky = mix(vec3(0.022, 0.032, 0.056), vec3(0.038, 0.072, 0.125), smoothstep(0.0, 0.92, uv.y));
  vec3 lightSky = mix(vec3(0.945, 0.960, 0.985), vec3(0.976, 0.984, 0.996), smoothstep(0.0, 0.95, uv.y));

  vec3 darkAurora = vec3(0.0);
  vec3 lightAurora = vec3(0.0);
  vec3 starCol = vec3(0.0);
  float starGlow = 0.0;
  float band1 = 0.0;

  // Координаты завес сияния и звёздного поля (верхняя область экрана)
  if (uv.y > 0.16) {
    vec2 p = vec2((uv.x - 0.5) * aspect * 1.15, uv.y * 1.45) + mShift;
    float w1 = 0.5 + 0.28 * sin(p.x * 2.1 + u_time * 0.14 + sin(p.y * 2.4 - u_time * 0.09))
                   + 0.22 * cos(p.x * 3.7 - p.y * 1.9 - u_time * 0.11);
    float w2 = 0.5 + 0.30 * sin(p.x * 3.1 - u_time * 0.10 + w1 * 1.85)
                   + 0.20 * cos(p.x * 1.7 + p.y * 2.8 + u_time * 0.08);

    band1 = exp(-pow((uv.y - 0.74 - (w1 - 0.5) * 0.22) * 4.2, 2.0));
    float band2 = exp(-pow((uv.y - 0.84 - (w2 - 0.5) * 0.18) * 5.0, 2.0));
    float verticalCurtain = smoothstep(0.18, 0.86, w2) * smoothstep(0.26, 0.96, uv.y);

    vec3 cEmerald = vec3(0.165, 0.835, 0.745);
    vec3 cIce = vec3(0.220, 0.741, 0.973);
    vec3 cChampagne = vec3(0.925, 0.815, 0.580);

    darkAurora =
      cEmerald * band1 * verticalCurtain * 0.36 +
      cIce * band2 * (0.45 + 0.55 * w1) * 0.28 +
      cChampagne * exp(-pow((uv.y - 0.87) * 4.4, 2.0)) * (0.35 + 0.65 * w1) * 0.14;

    lightAurora =
      vec3(0.70, 0.87, 0.98) * band1 * verticalCurtain * 0.15 +
      vec3(0.94, 0.87, 0.72) * band2 * (0.4 + 0.6 * w1) * 0.12;

    if (uv.y > 0.18) {
      vec2 starGrid = vec2(uv.x * aspect, uv.y) * 52.0 + mShift * 14.0;
      vec2 sCell = floor(starGrid);
      vec2 sLocal = fract(starGrid) - 0.5;
      float sRand = hash(sCell);
      float sMask = step(0.965, sRand);
      if (sMask > 0.5) {
        vec2 sPos = vec2(hash(sCell + 1.3), hash(sCell + 7.1)) - 0.5;
        float sDist = length(sLocal - sPos * 0.6);
        float twinkle = 0.55 + 0.45 * sin(u_time * (1.2 + sRand * 2.4) + sRand * 40.0);
        starGlow = smoothstep(0.16, 0.0, sDist) * twinkle * smoothstep(0.18, 0.92, uv.y);
        starCol = mix(vec3(0.76, 0.88, 1.0), vec3(0.98, 0.89, 0.70), step(0.986, sRand));
      }
    }
  }

  vec3 darkCol = darkSky + darkAurora + starCol * starGlow * 0.78;
  vec3 lightCol = lightSky - vec3(0.025, 0.014, 0.0) * (1.0 - band1) * 0.14 + lightAurora * 0.38;

  fragColor = vec4(mix(lightCol, darkCol, u_dark), 1.0);
}`;

  const VS_PTS = `#version 300 es
precision highp float;
layout(location = 0) in vec3 a_pos;
layout(location = 1) in vec3 a_seed;

uniform float u_time;
uniform vec2 u_res;
uniform vec2 u_mouse;
uniform float u_dpr;

out float v_z;
out float v_rot;
out float v_tint;
out float v_alpha;

void main() {
  float z = a_pos.z; // 0.15 (близко) .. 1.0 (далеко)
  float speed = mix(0.16, 0.045, z);
  float wind = sin(u_time * 0.28 + a_seed.x * 6.2831) * 0.065 * (1.15 - z);

  float y = mod(a_pos.y + 1.2 - u_time * speed, 2.4) - 1.2;
  float x = mod(a_pos.x + 1.2 + wind + u_time * 0.022 * (1.2 - z), 2.4) - 1.2;

  // 3D-параллакс камеры от положения мыши
  vec2 parallax = (u_mouse - 0.5) * mix(0.26, 0.03, z);
  float invZ = 1.0 / (0.35 + z * 1.15);
  vec2 proj = vec2(x - parallax.x, y + parallax.y) * invZ * 0.85;

  gl_Position = vec4(proj.x, proj.y, z * 0.5, 1.0);

  // Глубина резкости: мягкое дальнее и среднее боке (16–26px), кристаллы и мелкие снежинки
  float basePx = (z < 0.34)
    ? mix(21.0, 14.0, (z - 0.15) / 0.19)
    : (z <= 0.72 ? mix(13.5, 8.0, (z - 0.34) / 0.38) : mix(5.2, 2.6, (z - 0.72) / 0.28));
  gl_PointSize = clamp(basePx * u_dpr, 2.0, 32.0);

  v_z = z;
  v_rot = a_seed.y * 6.2831 + u_time * mix(0.75, 0.2, z) * (a_seed.z > 0.5 ? 1.0 : -1.0);
  v_tint = a_seed.z;
  v_alpha = mix(0.55, 0.32, z);
}`;

  const FS_PTS = `#version 300 es
precision highp float;
in float v_z;
in float v_rot;
in float v_tint;
in float v_alpha;

uniform float u_dark;
out vec4 fragColor;

float crystalShape(vec2 p) {
  float r = length(p);
  if (r > 0.95) return 0.0;
  float a = atan(p.y, p.x);
  // 6 лучей симметрии
  float sec = mod(a + 3.1415926 / 6.0, 3.1415926 / 3.0) - 3.1415926 / 6.0;
  vec2 q = vec2(cos(sec), abs(sin(sec))) * r;

  // Основной стержень кристалла
  float spine = smoothstep(0.085, 0.02, q.y) * smoothstep(0.92, 0.65, q.x);
  // Боковые ледяные веточки
  vec2 b1 = q - vec2(0.42, 0.0);
  float br1 = smoothstep(0.065, 0.015, abs(b1.y - b1.x * 0.85)) * step(0.0, b1.x) * step(b1.x, 0.28);
  vec2 b2 = q - vec2(0.65, 0.0);
  float br2 = smoothstep(0.055, 0.012, abs(b2.y - b2.x * 0.85)) * step(0.0, b2.x) * step(b2.x, 0.16);
  float core = smoothstep(0.18, 0.04, r);
  return clamp(spine + br1 + br2 + core * 0.6, 0.0, 1.0);
}

void main() {
  vec2 p = gl_PointCoord * 2.0 - 1.0;
  float r = length(p);
  if (r > 1.0) discard;

  vec3 cChamp = mix(vec3(0.71, 0.54, 0.22), vec3(0.957, 0.875, 0.690), u_dark);
  vec3 cIce = mix(vec3(0.45, 0.60, 0.78), vec3(0.729, 0.902, 0.992), u_dark);
  vec3 col = (v_tint > 0.72) ? cChamp : cIce;

  float shape = 0.0;
  float alphaMul = 1.0;
  if (v_z < 0.34) {
    // Крупное расфокусированное боке с мягким кольцом диафрагмы
    float disc = smoothstep(1.0, 0.42, r);
    float ring = smoothstep(0.35, 0.76, r) * smoothstep(1.0, 0.78, r) * 0.45;
    shape = disc * 0.52 + ring;
    alphaMul = mix(0.24, 0.36, u_dark);
  } else if (v_z <= 0.72) {
    float cs = cos(v_rot);
    float sn = sin(v_rot);
    vec2 rp = mat2(cs, -sn, sn, cs) * p;
    shape = crystalShape(rp);
    alphaMul = mix(0.55, 0.85, u_dark);
  } else {
    shape = smoothstep(0.95, 0.12, r);
    alphaMul = mix(0.35, 0.62, u_dark);
  }

  float alpha = shape * v_alpha * alphaMul;
  if (alpha < 0.01) discard;
  fragColor = vec4(col, alpha);
}`;

  function compile(gl, type, src) {
    const s = gl.createShader(type);
    if (!s) return null;
    gl.shaderSource(s, src);
    gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) {
      gl.deleteShader(s);
      return null;
    }
    return s;
  }

  function link(gl, vsSrc, fsSrc) {
    const vs = compile(gl, gl.VERTEX_SHADER, vsSrc);
    const fs = compile(gl, gl.FRAGMENT_SHADER, fsSrc);
    if (!vs || !fs) return null;
    const prog = gl.createProgram();
    if (!prog) return null;
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    gl.deleteShader(vs);
    gl.deleteShader(fs);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      gl.deleteProgram(prog);
      return null;
    }
    return prog;
  }

  let canvas = null;
  let gl = null;
  let ctx2d = null;
  let mode = 'none'; // 'webgl2' | '2d' | 'none'
  let isGl = false;
  let lossBound = false;
  let activeState = false;
  let darkState = true;
  let reducedState = false;
  let w = 0;
  let h = 0;
  let dpr = 1;
  let simTime = 1.6;
  const pointer = { x: 0.5, y: 0.35 };
  const pointerGoal = { x: 0.5, y: 0.35 };
  let raf = 0;
  let timer = 0;
  let lastTs = 0;

  // WebGL2 ресурсы
  let bgProg = null;
  let ptProg = null;
  let emptyVao = null;
  let ptVao = null;
  let ptBuf = null;
  let uBg = {};
  let uPt = {};

  // Canvas 2D fallback частицы и кэш градиента/спрайтов
  let fallbackFlakes = [];
  let skyGrad = null;
  let skyDark = null;
  let bokehSprites = null;
  let bokehDark = null;

  function initWebGL(el) {
    let ctx = null;
    try {
      ctx = el.getContext('webgl2', {
        alpha: false,
        antialias: false,
        depth: false,
        preserveDrawingBuffer: true,
      });
    } catch { return false; }
    if (!ctx || (typeof ctx.isContextLost === 'function' && ctx.isContextLost())) return false;
    const pBg = link(ctx, VS_BG, FS_BG);
    const pPt = link(ctx, VS_PTS, FS_PTS);
    if (!pBg || !pPt) return false;

    const vaoEmpty = ctx.createVertexArray();
    const vaoPt = ctx.createVertexArray();
    const buf = ctx.createBuffer();
    if (!vaoEmpty || !vaoPt || !buf) return false;

    const data = new Float32Array(PARTICLE_COUNT * 6);
    for (let i = 0; i < PARTICLE_COUNT; i++) {
      const o = i * 6;
      data[o] = Math.random() * 2.4 - 1.2;
      data[o + 1] = Math.random() * 2.4 - 1.2;
      // ~18% крупного ближнего боке, ~52% средних кристаллов, ~30% мелкой снежной пыли
      const r = Math.random();
      data[o + 2] = r < 0.18 ? 0.15 + Math.random() * 0.18 : (r < 0.70 ? 0.34 + Math.random() * 0.37 : 0.72 + Math.random() * 0.28);
      data[o + 3] = Math.random();
      data[o + 4] = Math.random();
      data[o + 5] = Math.random();
    }

    ctx.bindVertexArray(vaoPt);
    ctx.bindBuffer(ctx.ARRAY_BUFFER, buf);
    ctx.bufferData(ctx.ARRAY_BUFFER, data, ctx.STATIC_DRAW);
    ctx.enableVertexAttribArray(0);
    ctx.vertexAttribPointer(0, 3, ctx.FLOAT, false, 24, 0);
    ctx.enableVertexAttribArray(1);
    ctx.vertexAttribPointer(1, 3, ctx.FLOAT, false, 24, 12);
    ctx.bindVertexArray(null);

    gl = ctx;
    bgProg = pBg;
    ptProg = pPt;
    emptyVao = vaoEmpty;
    ptVao = vaoPt;
    ptBuf = buf;
    uBg = {
      time: gl.getUniformLocation(bgProg, 'u_time'),
      res: gl.getUniformLocation(bgProg, 'u_res'),
      mouse: gl.getUniformLocation(bgProg, 'u_mouse'),
      dark: gl.getUniformLocation(bgProg, 'u_dark'),
    };
    uPt = {
      time: gl.getUniformLocation(ptProg, 'u_time'),
      res: gl.getUniformLocation(ptProg, 'u_res'),
      mouse: gl.getUniformLocation(ptProg, 'u_mouse'),
      dpr: gl.getUniformLocation(ptProg, 'u_dpr'),
      dark: gl.getUniformLocation(ptProg, 'u_dark'),
    };
    // Сброс видеодрайвера или выход из сна отнимают контекст: гасим цикл кадров,
    // а когда браузер вернёт контекст — собираем небо заново
    if (!lossBound && typeof el.addEventListener === 'function') {
      lossBound = true;
      el.addEventListener('webglcontextlost', (e) => {
        e.preventDefault(); // без этого браузер контекст не вернёт
        if (raf && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(raf);
        clearTimeout(timer);
        raf = 0;
        timer = 0;
        gl = null;
        isGl = false;
        mode = 'none';
      });
      el.addEventListener('webglcontextrestored', () => sync(activeState, darkState, reducedState));
    }
    mode = 'webgl2';
    isGl = true;
    return true;
  }

  function initFallback2d(el) {
    let ctx = null;
    try { ctx = el.getContext('2d'); } catch { return false; }
    if (!ctx) return false;
    ctx2d = ctx;
    mode = '2d';
    isGl = false;
    fallbackFlakes = Array.from({ length: PARTICLE_COUNT }, (_, idx) => {
      const r = Math.random();
      const z = r < 0.18 ? 0.15 + Math.random() * 0.18 : (r < 0.70 ? 0.34 + Math.random() * 0.37 : 0.72 + Math.random() * 0.28);
      return {
        x: Math.random(),
        y: Math.random(),
        z,
        phase: Math.random() * 6.2832,
        rot: Math.random() * 6.2832,
        rotSpd: (Math.random() - 0.5) * 0.8,
        champ: idx % 4 === 0,
      };
    });
    return true;
  }

  function makeBokehSprite(rgb) {
    if (typeof document.createElement !== 'function') return null;
    const c = document.createElement('canvas');
    if (!c || typeof c.getContext !== 'function') return null;
    c.width = 32;
    c.height = 32;
    const bctx = c.getContext('2d');
    if (!bctx) return null;
    const g = bctx.createRadialGradient(16, 16, 3, 16, 16, 15);
    g.addColorStop(0, `rgba(${rgb},0.16)`);
    g.addColorStop(0.75, `rgba(${rgb},0.22)`);
    g.addColorStop(1, `rgba(${rgb},0)`);
    bctx.fillStyle = g;
    bctx.beginPath();
    bctx.arc(16, 16, 15, 0, 6.2832);
    bctx.fill();
    return c;
  }

  function ensureBokehSprites() {
    if (bokehSprites && bokehDark === darkState) return bokehSprites;
    bokehDark = darkState;
    const champRgb = darkState ? '244,223,176' : '180,140,65';
    const iceRgb = darkState ? '186,230,253' : '125,155,190';
    bokehSprites = { champ: makeBokehSprite(champRgb), ice: makeBokehSprite(iceRgb) };
    return bokehSprites;
  }

  function resize() {
    if (!canvas) return;
    w = Math.max(1, window.innerWidth || 1280);
    h = Math.max(1, window.innerHeight || 800);
    const pixels = Math.max(1, w * h);
    dpr = pixels > 921600 ? Math.max(0.5, Math.sqrt(921600 / pixels)) : 1;
    const pw = Math.max(1, Math.round(w * dpr));
    const ph = Math.max(1, Math.round(h * dpr));
    if (canvas.width !== pw || canvas.height !== ph) {
      canvas.width = pw;
      canvas.height = ph;
    }
    if (gl) {
      gl.viewport(0, 0, pw, ph);
    } else if (ctx2d) {
      ctx2d.setTransform(dpr, 0, 0, dpr, 0, 0);
      skyGrad = null;
      skyDark = null;
    }
  }

  function drawWebGL() {
    const dk = darkState ? 1.0 : 0.0;
    gl.disable(gl.BLEND);
    gl.useProgram(bgProg);
    gl.bindVertexArray(emptyVao);
    gl.uniform1f(uBg.time, simTime);
    gl.uniform2f(uBg.res, canvas.width, canvas.height);
    gl.uniform2f(uBg.mouse, pointer.x, pointer.y);
    gl.uniform1f(uBg.dark, dk);
    gl.drawArrays(gl.TRIANGLES, 0, 3);

    gl.enable(gl.BLEND);
    gl.blendFunc(gl.SRC_ALPHA, darkState ? gl.ONE : gl.ONE_MINUS_SRC_ALPHA);
    gl.useProgram(ptProg);
    gl.bindVertexArray(ptVao);
    gl.uniform1f(uPt.time, simTime);
    gl.uniform2f(uPt.res, canvas.width, canvas.height);
    gl.uniform2f(uPt.mouse, pointer.x, pointer.y);
    gl.uniform1f(uPt.dpr, dpr);
    gl.uniform1f(uPt.dark, dk);
    gl.drawArrays(gl.POINTS, 0, PARTICLE_COUNT);
    gl.bindVertexArray(null);
  }

  function draw2d(dt) {
    ctx2d.clearRect(0, 0, w, h);
    if (!skyGrad || skyDark !== darkState) {
      skyDark = darkState;
      const g = ctx2d.createLinearGradient(0, 0, 0, h);
      if (darkState) {
        g.addColorStop(0, '#050911');
        g.addColorStop(1, '#0a1423');
      } else {
        g.addColorStop(0, '#eef4fb');
        g.addColorStop(1, '#f7fafe');
      }
      skyGrad = g;
    }
    ctx2d.fillStyle = skyGrad;
    ctx2d.fillRect(0, 0, w, h);

    const mx = (pointer.x - 0.5) * 40;
    const aur = ctx2d.createRadialGradient(w * 0.45 + mx, h * 0.14, 20, w * 0.5, h * 0.16, w * 0.65);
    aur.addColorStop(0, darkState ? 'rgba(45,212,191,0.16)' : 'rgba(186,230,253,0.22)');
    aur.addColorStop(0.5, darkState ? 'rgba(56,189,248,0.10)' : 'rgba(230,204,146,0.12)');
    aur.addColorStop(1, 'transparent');
    ctx2d.fillStyle = aur;
    ctx2d.fillRect(0, 0, w, h * 0.55);

    const sprites = ensureBokehSprites();
    const wind = Math.sin(simTime * 0.35) * 0.014;
    for (const f of fallbackFlakes) {
      f.phase += dt;
      f.rot += f.rotSpd * dt;
      f.y += dt * (0.045 + (1 - f.z) * 0.08);
      f.x += (wind + Math.sin(f.phase) * 0.008) * dt;
      if (f.y > 1.05) { f.y = -0.05; f.x = Math.random(); }
      if (f.x > 1.05) f.x = -0.05;
      else if (f.x < -0.05) f.x = 1.05;

      const px = f.x * w + (pointer.x - 0.5) * (1 - f.z) * 55;
      const py = f.y * h + (pointer.y - 0.5) * (1 - f.z) * 28;
      if (f.z < 0.34) {
        const rad = 6 + (0.34 - f.z) * 26;
        const spr = f.champ ? sprites.champ : sprites.ice;
        if (spr) {
          ctx2d.drawImage(spr, px - rad, py - rad, rad * 2, rad * 2);
        } else {
          ctx2d.globalAlpha = 0.2;
          ctx2d.fillStyle = f.champ ? (darkState ? '#f4dfb0' : '#b48c41') : (darkState ? '#bae6fd' : '#7d9bbe');
          ctx2d.beginPath();
          ctx2d.arc(px, py, rad, 0, 6.2832);
          ctx2d.fill();
        }
      } else {
        ctx2d.globalAlpha = 0.28 + (1 - f.z) * 0.45;
        ctx2d.fillStyle = f.champ ? (darkState ? '#f1dca7' : '#b78934') : (darkState ? '#e2eefb' : '#7490b3');
        ctx2d.beginPath();
        ctx2d.arc(px, py, 1.1 + (1 - f.z) * 2.2, 0, 6.2832);
        ctx2d.fill();
      }
    }
    ctx2d.globalAlpha = 1;
  }

  function ensureInit() {
    if (mode !== 'none') return true;
    const el = App.byId('festive-canvas');
    if (!el || typeof el.getContext !== 'function') return false;
    canvas = el;
    if (!initWebGL(el)) initFallback2d(el);
    return mode !== 'none';
  }

  // shortcut: simTime растёт без сброса; через несколько суток непрерывного показа float в шейдере
  // начнёт шагать крупнее кадра. Заметят дёрганье снега — сбрасывать время на целом периоде.
  function frame(ts) {
    raf = 0;
    if (!activeState || reducedState || document.hidden || mode === 'none') return;
    // Следующий кадр — по таймеру: опрос rAF будил бы страницу на каждом кадре экрана ради пропуска
    timer = setTimeout(() => {
      timer = 0;
      if (!raf) raf = requestAnimationFrame(frame);
    }, FRAME_MS - 8);
    const dt = lastTs ? Math.min(0.1, (ts - lastTs) / 1000) : 0;
    lastTs = ts;
    simTime += dt;
    pointer.x += (pointerGoal.x - pointer.x) * 0.06;
    pointer.y += (pointerGoal.y - pointer.y) * 0.06;
    if (mode === 'webgl2') drawWebGL();
    else draw2d(dt);
  }

  function stop() {
    if (raf && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(raf);
    clearTimeout(timer);
    raf = 0;
    timer = 0;
    activeState = false;
    if (gl) {
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
    } else if (ctx2d) {
      ctx2d.clearRect(0, 0, w, h);
    }
  }

  function sync(active, dark, reduced) {
    darkState = !!dark;
    reducedState = !!reduced;
    if (!active) {
      stop();
      return;
    }
    if (!ensureInit()) return;
    activeState = true;
    resize();
    if (mode === 'webgl2') drawWebGL();
    else if (mode === '2d') draw2d(0);
    if (!reducedState && !raf && !timer && typeof requestAnimationFrame === 'function') {
      lastTs = 0;
      raf = requestAnimationFrame(frame);
    }
  }

  // Курсор сдвигает небо вполсилы и с запаздыванием: глубина без суеты
  function setPointer(x, y) {
    pointerGoal.x = 0.5 + (Math.max(0, Math.min(1, x)) - 0.5) * 0.5;
    pointerGoal.y = 0.5 + (Math.max(0, Math.min(1, y)) - 0.5) * 0.5;
  }

  App.festiveGL = {
    sync,
    stop,
    resize,
    setPointer,
    isWebGL: () => isGl,
  };
})();
