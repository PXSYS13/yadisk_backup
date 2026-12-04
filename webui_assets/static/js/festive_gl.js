/* Зимнее небо на #festive-canvas. Холст прозрачный: под ним видны --bg темы и пятна .festive-sky.
   Основной путь — WebGL-шейдер: завесы северного сияния, мерцающие звёзды, падающая звезда
   и шесть слоёв снега (от дальней пыли до крупных шестилучевых кристаллов) с ветром и порывами.
   Без WebGL то же самое проще рисует Canvas 2D. ~30 к/с по таймеру; в скрытой вкладке кадр стоит.
   В окне без фокуса снег идёт дальше: такое окно часто видно рядом или на втором мониторе. */
(function () {
  'use strict';
  const App = window.App;
  if (!App) return;

  const FRAME_MS = 100 / 3; // ~30 fps
  const GUST_SEC = 4.5;
  const WRAP = 512; // период узора снега в клетках: смещения можно сворачивать без скачка

  // Слои снега от дальнего к ближнему: клетка в CSS px и скорость падения в px/с, сила ветра
  const LAYERS = [
    { cell: 34, speed: 15, depth: 0.3 },
    { cell: 46, speed: 21, depth: 0.45 },
    { cell: 62, speed: 29, depth: 0.62 },
    { cell: 90, speed: 40, depth: 0.82 },
    { cell: 140, speed: 54, depth: 1.05 },
    { cell: 230, speed: 72, depth: 1.3 },
  ];

  const VERT = 'attribute vec2 a_pos;void main(){gl_Position=vec4(a_pos,0.0,1.0);}';

  const FRAG = `
precision highp float;
uniform vec2 u_res;
uniform float u_px;
uniform float u_time;
uniform float u_dark;
uniform float u_pulse;
uniform vec2 u_off[6];
uniform vec4 u_shoot;
uniform vec2 u_shootDir;

const float PI = 3.14159265;

float hash(vec2 p) {
  vec3 p3 = fract(vec3(p.xyx) * 0.1031);
  p3 += dot(p3, p3.yzx + 33.33);
  return fract((p3.x + p3.y) * p3.z);
}
vec2 hash2(vec2 p) {
  vec3 p3 = fract(vec3(p.xyx) * vec3(0.1031, 0.1030, 0.0973));
  p3 += dot(p3, p3.yzx + 33.33);
  return fract((p3.xx + p3.yz) * p3.zy);
}
float noise(vec2 p) {
  vec2 i = floor(p);
  vec2 f = fract(p);
  f = f * f * (3.0 - 2.0 * f);
  return mix(mix(hash(i), hash(i + vec2(1.0, 0.0)), f.x),
             mix(hash(i + vec2(0.0, 1.0)), hash(i + vec2(1.0, 1.0)), f.x), f.y);
}

// Одна снежинка на клетку. kind: 0 — точка, 1 — мягкий хлопок, 2 — шестилучевой кристалл
float snow(vec2 p, float cell, vec2 off, float r0, float r1, float kind, float seed) {
  vec2 q = p / cell;
  q.x += sin(p.y / cell * 1.3 + seed * 2.1 + u_time * 0.35) * 0.2;
  q -= off;
  vec2 id = mod(floor(q), ${WRAP}.0);
  vec2 rnd = hash2(id + seed * 17.0);
  if (rnd.x > 0.62) return 0.0;
  vec2 c = 0.5 + (hash2(id * 1.7 + seed * 5.0) - 0.5) * 0.56;
  vec2 d = (fract(q) - c) * cell;
  float r = mix(r0, r1, rnd.y);
  float dist = length(d);
  if (kind < 0.5) return 1.0 - smoothstep(r - 0.6, r + 0.6, dist);
  if (kind < 1.5) { float s = 1.0 - smoothstep(0.0, r, dist); return s * s; }
  if (dist > r + 1.5) return 0.0;
  float ang = atan(d.y, d.x) + rnd.y * 6.2832 + u_time * (rnd.x - 0.31) * 0.9;
  float a6 = mod(ang, PI / 3.0) - PI / 6.0;
  vec2 l = dist * vec2(cos(a6), abs(sin(a6)));
  float arm = (1.0 - smoothstep(0.35, 1.15, l.y)) * (1.0 - smoothstep(r - 1.0, r, l.x));
  vec2 b = vec2(l.x - r * 0.55, l.y);
  vec2 dir = vec2(0.5, 0.866);
  float t = clamp(dot(b, dir), 0.0, r * 0.3);
  float barb = 1.0 - smoothstep(0.3, 1.0, length(b - dir * t));
  float core = (1.0 - smoothstep(0.0, r * 0.9, dist)) * 0.35;
  return max(max(arm, barb), core);
}

void main() {
  vec2 R = u_res / u_px;
  vec2 p = gl_FragCoord.xy / u_px;
  p.y = R.y - p.y;
  vec2 uv = p / R;
  float aspect = R.x / max(R.y, 1.0);

  // Северное сияние: три завесы с ярким нижним краем и лучами вверх
  vec3 aur = vec3(0.0);
  float haze = 0.0;
  for (int i = 0; i < 3; i++) {
    float fi = float(i);
    float x = uv.x * aspect * (0.9 + fi * 0.35) + fi * 3.7;
    float edge = 0.17 + 0.075 * fi
      + 0.07 * sin(x * 1.3 + u_time * 0.11 + fi)
      + 0.035 * sin(x * 3.1 - u_time * 0.17);
    float d = uv.y - edge;
    float rays = 0.45 + 0.55 * noise(vec2(x * 9.0 + u_time * 0.22, fi * 7.0 + u_time * 0.06));
    float band = exp(-max(-d, 0.0) * 6.5) * exp(-max(d, 0.0) * 55.0) * rays;
    vec3 tint = mix(vec3(0.10, 0.95, 0.62), vec3(0.45, 0.32, 1.0), clamp(-d * 4.2 + fi * 0.18, 0.0, 1.0));
    aur += tint * band * (0.33 - 0.065 * fi);
    haze += band * (0.5 - 0.1 * fi);
  }
  aur *= 1.0 + u_pulse * 0.45;

  // Звёзды в верхней части неба
  vec2 sc = floor(p / 64.0);
  vec2 sr = hash2(sc + 91.0);
  float star = 0.0;
  if (sr.x < 0.36) {
    vec2 sp = (sc + 0.15 + 0.7 * hash2(sc * 3.1 + 7.0)) * 64.0;
    float tw = 0.55 + 0.45 * sin(u_time * (0.6 + sr.y * 1.6) + sr.x * 40.0);
    star = (1.0 - smoothstep(0.5, 1.5, length(p - sp))) * tw * (0.35 + 0.65 * sr.y);
    star *= 1.0 - smoothstep(0.4, 0.85, uv.y);
  }

  // Падающая звезда: голова u_shoot.xy и хвост против движения
  float shoot = 0.0;
  if (u_shoot.z > 0.0) {
    vec2 v = p - u_shoot.xy;
    float along = clamp(dot(v, -u_shootDir), 0.0, 140.0);
    float dl = length(v + u_shootDir * along);
    shoot = (1.0 - along / 140.0) * (1.0 - smoothstep(0.0, 1.8, dl)) * u_shoot.z;
  }

  // Снег: мелкая пыль, средние, мягкие хлопья и кристаллы
  float fine = snow(p, 34.0, u_off[0], 0.6, 1.0, 0.0, 1.0) * 0.32
             + snow(p, 46.0, u_off[1], 0.8, 1.4, 0.0, 2.0) * 0.4
             + snow(p, 62.0, u_off[2], 1.1, 1.9, 0.0, 3.0) * 0.52
             + snow(p, 90.0, u_off[3], 1.5, 2.7, 0.0, 4.0) * 0.6;
  float soft = snow(p, 140.0, u_off[4], 3.5, 6.0, 1.0, 5.0) * 0.5;
  float cryst = snow(p, 230.0, u_off[5], 7.0, 11.0, 2.0, 6.0) * 0.75;

  vec3 rgb;
  float a;
  if (u_dark > 0.5) {
    // Свет складывается с фоном: альфа ноль
    rgb = aur + vec3(0.86, 0.92, 1.0) * star + vec3(1.0) * shoot;
    a = 0.0;
    float fa = clamp(fine + soft + cryst, 0.0, 1.0);
    rgb = rgb * (1.0 - fa) + vec3(0.95, 0.97, 1.0) * fa;
    a = fa;
  } else {
    // На светлом фоне сияние — пастельная дымка и снег голубой
    float ha = clamp(haze * 0.42, 0.0, 0.4);
    vec3 pastel = mix(vec3(0.55, 0.86, 0.95), vec3(0.83, 0.72, 0.98), clamp(uv.x * 1.1 - 0.05 + 0.2 * sin(u_time * 0.05), 0.0, 1.0));
    rgb = pastel * ha;
    a = ha;
    float fa = clamp(fine * 0.95 + soft * 0.8 + cryst, 0.0, 1.0);
    rgb = rgb * (1.0 - fa) + vec3(0.47, 0.61, 0.84) * fa;
    a = a * (1.0 - fa) + fa;
  }
  gl_FragColor = vec4(rgb, a);
}`;

  let canvas = null;
  let mode = ''; // 'gl' | '2d'
  let gl = null;
  let glProgram = null;
  let glUniforms = null;
  let glLost = false;
  let ctx = null;

  let activeState = false;
  let darkState = true;
  let pausedState = false;
  let w = 0;
  let h = 0;
  let dpr = 1;
  let simTime = 1.6;
  let fall = 0;
  let windPx = 0;
  let pulse = 0;
  const pointer = { x: 0.5 };
  const pointerGoal = { x: 0.5 };
  let shoot = null;
  let shootAt = 6 + Math.random() * 10;
  let gustAt = 5 + Math.random() * 6;
  let gustStart = -100;
  let gustPower = 0;
  let raf = 0;
  let timer = 0;
  let lastTs = 0;
  const offsets = new Float32Array(LAYERS.length * 2);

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

  // ── Общая «погода»: ветер, порывы, падающая звезда ──
  function advanceWeather(dt) {
    simTime += dt;
    pointer.x += (pointerGoal.x - pointer.x) * 0.06;
    pulse *= Math.exp(-dt * 3.2);

    // Порыв ветра раз в 12–26 секунд: плавно нарастает и стихает
    if (simTime > gustAt) {
      gustStart = simTime;
      gustPower = (34 + Math.random() * 46) * (Math.random() < 0.5 ? -1 : 1);
      gustAt = simTime + 12 + Math.random() * 14;
    }
    const gp = (simTime - gustStart) / GUST_SEC;
    const gustShape = gp > 0 && gp < 1 ? Math.sin(Math.PI * gp) : 0;
    const gust = gustShape * gustShape * gustPower;
    const wind =
      (Math.sin(simTime * 0.075) * 14 + Math.sin(simTime * 0.027 + 1.7) * 7) * 0.5 +
      (pointer.x - 0.5) * 22 + gust;
    windPx += wind * dt;
    fall += dt * (1 + Math.abs(gust) * 0.004);

    if (shoot) {
      shoot.x += shoot.nx * shoot.speed * dt;
      shoot.y += shoot.ny * shoot.speed * dt;
      shoot.life -= dt;
      if (shoot.life <= 0) {
        shoot = null;
        shootAt = simTime + 22 + Math.random() * 36;
      }
    } else if (darkState && simTime > shootAt) {
      const angle = 0.3 + Math.random() * 0.3;
      const dir = Math.random() < 0.5 ? -1 : 1;
      shoot = {
        x: w * (dir > 0 ? 0.1 + Math.random() * 0.5 : 0.4 + Math.random() * 0.5),
        y: h * (0.03 + Math.random() * 0.2),
        nx: Math.cos(angle) * dir,
        ny: Math.sin(angle),
        speed: 540,
        life: 0.9,
        max: 0.9,
      };
    }
    return wind;
  }

  // ── WebGL ──
  function compile(type, source) {
    const shader = gl.createShader(type);
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
      const log = gl.getShaderInfoLog(shader);
      gl.deleteShader(shader);
      throw new Error(log || 'shader');
    }
    return shader;
  }

  function buildGl() {
    const program = gl.createProgram();
    gl.attachShader(program, compile(gl.VERTEX_SHADER, VERT));
    gl.attachShader(program, compile(gl.FRAGMENT_SHADER, FRAG));
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(program) || 'link');
    const buffer = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
    const loc = gl.getAttribLocation(program, 'a_pos');
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
    gl.useProgram(program);
    gl.disable(gl.DEPTH_TEST);
    gl.disable(gl.BLEND);
    glProgram = program;
    glUniforms = {};
    for (const name of ['u_res', 'u_px', 'u_time', 'u_dark', 'u_pulse', 'u_off', 'u_shoot', 'u_shootDir']) {
      glUniforms[name] = gl.getUniformLocation(program, name);
    }
    if (canvas && canvas.width > 0 && canvas.height > 0) gl.viewport(0, 0, canvas.width, canvas.height);
  }

  function tryGl(el) {
    const opts = {
      alpha: true, premultipliedAlpha: true, antialias: false, depth: false, stencil: false,
      powerPreference: 'low-power', preserveDrawingBuffer: false,
    };
    let context = null;
    try { context = el.getContext('webgl2', opts) || el.getContext('webgl', opts); } catch { context = null; }
    if (!context || typeof context.createShader !== 'function') return false;
    gl = context;
    try {
      buildGl();
    } catch {
      gl = null;
      glProgram = null;
      return false;
    }
    if (typeof el.addEventListener === 'function') {
      el.addEventListener('webglcontextlost', (e) => {
        e.preventDefault();
        glLost = true;
        haltLoop();
      });
      el.addEventListener('webglcontextrestored', () => {
        glLost = false;
        try { buildGl(); } catch { return; }
        if (activeState) sync(true, darkState, pausedState);
      });
    }
    return true;
  }

  function drawGl() {
    if (!gl || glLost || !glProgram) return;
    for (let i = 0; i < LAYERS.length; i++) {
      const L = LAYERS[i];
      const ox = (windPx * L.depth) / L.cell;
      const oy = (fall * L.speed) / L.cell;
      offsets[i * 2] = ((ox % WRAP) + WRAP) % WRAP;
      offsets[i * 2 + 1] = oy % WRAP;
    }
    gl.uniform2f(glUniforms.u_res, canvas.width, canvas.height);
    gl.uniform1f(glUniforms.u_px, dpr);
    gl.uniform1f(glUniforms.u_time, simTime);
    gl.uniform1f(glUniforms.u_dark, darkState ? 1 : 0);
    gl.uniform1f(glUniforms.u_pulse, pulse);
    gl.uniform2fv(glUniforms.u_off, offsets);
    if (shoot) {
      const k = 1 - shoot.life / shoot.max;
      gl.uniform4f(glUniforms.u_shoot, shoot.x, shoot.y, Math.sin(Math.PI * k), 0);
      gl.uniform2f(glUniforms.u_shootDir, shoot.nx, shoot.ny);
    } else {
      gl.uniform4f(glUniforms.u_shoot, 0, 0, 0, 0);
      gl.uniform2f(glUniforms.u_shootDir, 1, 0);
    }
    gl.drawArrays(gl.TRIANGLES, 0, 3);
  }

  // ── Canvas 2D: запасной вариант без шейдера ──
  const MAX_FLAKES = 1800;
  const MAX_STARS = 90;
  const DEPTH_2D = [0.35, 0.7, 1.15];
  let flakes = [];
  let stars = [];
  let flakeColor = '#f3f8ff';
  let sprite = null;
  let paletteKey = '';

  function makeFlake(width, height) {
    const depth = Math.random();
    const layer = depth < 0.42 ? 0 : depth < 0.8 ? 1 : 2;
    return {
      x: Math.random() * width,
      y: Math.random() * height,
      layer,
      radius: [0.5, 1.15, 3.4][layer] + Math.random() * [0.5, 0.9, 2.4][layer],
      alpha: [0.2, 0.34, 0.36][layer] + Math.random() * 0.16,
      speed: [9, 19, 34][layer] + Math.random() * [5, 9, 14][layer],
      phase: Math.random() * Math.PI * 2,
      frequency: 0.22 + Math.random() * 0.28,
      rotation: Math.random() * Math.PI * 2,
      spin: (Math.random() - 0.5) * 0.3,
      crystal: layer === 2 && Math.random() < 0.4,
    };
  }

  function makeStar(width, height) {
    return {
      x: Math.random() * width,
      y: Math.random() * height * 0.72,
      size: Math.random() < 0.18 ? 1.8 : 1.1,
      alpha: 0.25 + Math.random() * 0.5,
      speed: 0.5 + Math.random() * 1.4,
      phase: Math.random() * Math.PI * 2,
      warm: Math.random() < 0.25,
    };
  }

  // Передние хлопья — готовая картинка: ночью светлый мягкий шарик, днём голубоватый
  function makeSoftSprite(dark, pixelRatio) {
    if (typeof document.createElement !== 'function') return null;
    const c = document.createElement('canvas');
    if (!c || typeof c.getContext !== 'function') return null;
    const size = Math.max(4, Math.round(32 * pixelRatio));
    c.width = size;
    c.height = size;
    const sctx = c.getContext('2d');
    if (!sctx) return null;
    const radius = size / 2;
    const light = sctx.createRadialGradient(radius, radius, 0, radius, radius, radius);
    if (dark) {
      light.addColorStop(0, 'rgba(243,248,255,1)');
      light.addColorStop(0.22, 'rgba(243,248,255,.9)');
      light.addColorStop(1, 'rgba(243,248,255,0)');
    } else {
      light.addColorStop(0, 'rgba(146,180,226,.95)');
      light.addColorStop(0.3, 'rgba(146,180,226,.7)');
      light.addColorStop(1, 'rgba(146,180,226,0)');
    }
    sctx.fillStyle = light;
    sctx.fillRect(0, 0, size, size);
    return c;
  }

  function readPalette() {
    const key = `${darkState ? 'd' : 'l'}@${dpr}`;
    if (paletteKey === key && sprite) return;
    paletteKey = key;
    flakeColor = darkState ? '#f3f8ff' : '#7fa3d6';
    sprite = makeSoftSprite(darkState, dpr);
  }

  function drawCrystal(c, x, y, radius, rotation) {
    c.save();
    c.translate(x, y);
    c.rotate(rotation);
    c.lineWidth = 0.8;
    c.lineCap = 'round';
    c.beginPath();
    for (let ray = 0; ray < 6; ray++) {
      const angle = (ray * Math.PI) / 3;
      const cos = Math.cos(angle);
      const sin = Math.sin(angle);
      c.moveTo(0, 0);
      c.lineTo(cos * radius, sin * radius);
      for (const side of [-1, 1]) {
        const branchAngle = angle + (side * Math.PI) / 3;
        const bx = cos * radius * 0.56;
        const by = sin * radius * 0.56;
        c.moveTo(bx, by);
        c.lineTo(bx + Math.cos(branchAngle) * radius * 0.26, by + Math.sin(branchAngle) * radius * 0.26);
      }
    }
    c.stroke();
    c.restore();
  }

  function draw2d() {
    if (!ctx || w <= 0 || h <= 0) return;
    ctx.clearRect(0, 0, w, h);
    if (darkState) {
      for (const warm of [false, true]) {
        ctx.fillStyle = warm ? '#ffe6bd' : '#dce9ff';
        for (let i = 0; i < stars.length; i++) {
          const s = stars[i];
          if (s.warm !== warm) continue;
          ctx.globalAlpha = s.alpha * (0.55 + 0.45 * Math.sin(simTime * s.speed + s.phase));
          ctx.fillRect(s.x, s.y, s.size, s.size);
        }
      }
      if (shoot) {
        const fade = Math.sin(Math.PI * (1 - shoot.life / shoot.max));
        ctx.strokeStyle = '#ffffff';
        ctx.lineCap = 'round';
        for (let s = 0; s < 8; s++) {
          const a0 = s / 8;
          const a1 = (s + 1) / 8;
          ctx.globalAlpha = fade * (1 - a0) * 0.85;
          ctx.lineWidth = 1.7 * (1 - a0) + 0.3;
          ctx.beginPath();
          ctx.moveTo(shoot.x - shoot.nx * 130 * a0, shoot.y - shoot.ny * 130 * a0);
          ctx.lineTo(shoot.x - shoot.nx * 130 * a1, shoot.y - shoot.ny * 130 * a1);
          ctx.stroke();
        }
      }
    }
    ctx.fillStyle = flakeColor;
    ctx.strokeStyle = flakeColor;
    const nearScale = darkState ? 1 : 1.25;
    const farScale = darkState ? 1 : 0.85;
    for (let i = 0; i < flakes.length; i++) {
      const f = flakes[i];
      if (f.crystal) {
        ctx.globalAlpha = Math.min(1, f.alpha * 1.5);
        drawCrystal(ctx, f.x, f.y, f.radius * 1.25, f.rotation);
      } else if (f.layer === 2 && sprite) {
        const r = f.radius * 2.1;
        ctx.globalAlpha = Math.min(1, f.alpha * nearScale);
        ctx.drawImage(sprite, f.x - r, f.y - r, r * 2, r * 2);
      } else {
        ctx.globalAlpha = f.alpha * farScale;
        ctx.beginPath();
        ctx.arc(f.x, f.y, f.radius, 0, Math.PI * 2);
        ctx.fill();
      }
    }
    ctx.globalAlpha = 1;
  }

  function advance2d(dt, wind) {
    for (let i = 0; i < flakes.length; i++) {
      const f = flakes[i];
      const depth = DEPTH_2D[f.layer];
      f.y += f.speed * dt;
      f.x += (wind * depth + Math.sin(simTime * f.frequency + f.phase) * (2 + 3 * depth)) * dt;
      f.rotation += dt * f.spin;
      if (f.y > h + f.radius * 3) {
        f.y = -f.radius * 3;
        f.x = Math.random() * w;
      }
      if (f.x > w + 16) f.x = -16;
      if (f.x < -16) f.x = w + 16;
    }
  }

  // ── Общее ──
  function resize() {
    if (!canvas || !mode) return;
    const nextW = Math.max(1, window.innerWidth || 1280);
    const nextH = Math.max(1, window.innerHeight || 800);
    const nextDpr = Math.min(1.5, window.devicePixelRatio || 1);
    const pw = Math.max(1, Math.round(nextW * nextDpr));
    const ph = Math.max(1, Math.round(nextH * nextDpr));
    if (nextW === w && nextH === h && nextDpr === dpr && canvas.width === pw && canvas.height === ph) {
      if (mode === '2d') readPalette();
      return;
    }
    const oldW = w || nextW;
    const oldH = h || nextH;
    w = nextW;
    h = nextH;
    dpr = nextDpr;
    canvas.width = pw;
    canvas.height = ph;
    shoot = null;
    if (mode === 'gl') {
      if (gl && !glLost) gl.viewport(0, 0, pw, ph);
      return;
    }
    if (typeof ctx.setTransform === 'function') ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    for (let i = 0; i < flakes.length; i++) {
      flakes[i].x *= w / oldW;
      flakes[i].y *= h / oldH;
    }
    const count = Math.min(MAX_FLAKES, Math.round((w * h * 13) / 100000));
    if (flakes.length > count) {
      const kept = [];
      const step = flakes.length / count;
      for (let i = 0; i < count; i++) kept.push(flakes[Math.floor(i * step)]);
      flakes = kept;
    }
    while (flakes.length < count) flakes.push(makeFlake(w, h));
    flakes.sort((a, b) => a.layer - b.layer);
    stars = Array.from({ length: Math.min(MAX_STARS, Math.round((w * h) / 22000)) }, () => makeStar(w, h));
    paletteKey = '';
    readPalette();
  }

  function ensureInit() {
    if (mode) return true;
    let el = App.byId('festive-canvas');
    if (!el || typeof el.getContext !== 'function') return false;
    if (tryGl(el)) {
      canvas = el;
      mode = 'gl';
      return true;
    }
    let c = null;
    try { c = el.getContext('2d'); } catch { c = null; }
    if (!c && typeof el.cloneNode === 'function' && el.parentNode) {
      // Холст уже отдал WebGL-контекст и не даст 2D: берём чистую копию
      const fresh = el.cloneNode(false);
      el.parentNode.replaceChild(fresh, el);
      el = fresh;
      try { c = el.getContext('2d'); } catch { c = null; }
    }
    if (!c) return false;
    canvas = el;
    ctx = c;
    mode = '2d';
    return true;
  }

  function draw() {
    if (mode === 'gl') drawGl();
    else if (mode === '2d') draw2d();
  }

  function frame(ts) {
    raf = 0;
    if (!activeState || pausedState || document.hidden || !mode || glLost) return;
    timer = setTimeout(() => {
      timer = 0;
      if (!raf && activeState && !pausedState && !document.hidden) {
        raf = requestAnimationFrame(frame);
      }
    }, gridDelay());
    const dt = lastTs ? Math.min(0.05, Math.max(0.001, (ts - lastTs) / 1000)) : 0.016;
    lastTs = ts;
    const wind = advanceWeather(dt);
    if (mode === '2d') advance2d(dt, wind);
    draw();
  }

  function haltLoop() {
    if (raf && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(raf);
    clearTimeout(timer);
    raf = 0;
    timer = 0;
    lastTs = 0;
  }

  function stop() {
    haltLoop();
    activeState = false;
    if (mode === '2d' && ctx && w > 0 && h > 0) ctx.clearRect(0, 0, w, h);
    if (mode === 'gl' && gl && !glLost) {
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
    }
  }

  // paused — оставить один неподвижный кадр. Праздничный слой паузу не просит: снег идёт и в окне без фокуса
  function sync(active, dark, paused) {
    darkState = !!dark;
    pausedState = !!paused;
    if (!active) {
      stop();
      return;
    }
    if (!ensureInit()) return;
    activeState = true;
    resize();
    draw();
    if (pausedState || document.hidden || glLost) {
      haltLoop();
      return;
    }
    if (!raf && !timer && typeof requestAnimationFrame === 'function') {
      lastTs = 0;
      raf = requestAnimationFrame(frame);
    }
  }

  function setPointer(x) {
    pointerGoal.x = 0.5 + (Math.max(0, Math.min(1, x)) - 0.5) * 0.5;
  }

  App.festiveGL = {
    sync,
    stop,
    resize,
    setPointer,
    // Гирлянда сообщает о ноте или ударе: сияние на миг разгорается
    pulse: (v) => { pulse = Math.max(pulse, Math.max(0, Math.min(1, Number(v) || 0))); },
    isWebGL: () => mode === 'gl',
  };
})();
