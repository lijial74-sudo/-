(() => {
  'use strict';

  let running = false;
  const qs = (sel) => document.querySelector(sel);
  const qsa = (sel) => Array.from(document.querySelectorAll(sel));
  const assets = '/assets/';
  const verQuery = typeof ASSET_VER_QUERY === 'string' ? ASSET_VER_QUERY : '';

  const BEATS = [
    [0, 0], [5.8, 1.28], [7.45, 1.86], [9.5, 2.8], [12.4, 4.22],
    [14.15, 5.3], [16.05, 5.68], [18.4, 6.88], [20.6, 7.86], [22.9, 8.88],
    [23.52, 9.17], [26.1, 10.56], [28, 11.64], [35.6, 14.32], [39.82, 16.35], [43, 17],
  ];
  const FIREWORK_TIMES = [
    25.84, 26.05, 26.53, 27.91, 28.52, 29.86,
    30.1, 30.64, 31.7, 32.94, 33.72, 34.46,
  ];
  const PALETTE = ['#ffce59', '#fff5c1', '#61e4ff', '#ff8ba9', '#86f6cf'];
  const TILE_BG = ['#c2ebff', '#fff2c1', '#d2fff0', '#ffce67'];
  const TILE_INK = ['#1057ba', '#e27219', '#087d75', '#943314'];
  const CLIP_LEAD = 2.5;
  const CLIP_FIRST_AT = {
    click_wave: 0,
    click_jump: 0,
    move_run: 7.45,
    move_crab: 9.5,
    impact_dizzy: 14.15,
    work_celebrate: 28.0,
  };

  function stageTime(elapsed) {
    for (let i = 1; i < BEATS.length; i++) {
      const [a, b] = BEATS[i - 1];
      const [c, d] = BEATS[i];
      if (elapsed <= c) return b + (d - b) * (elapsed - a) / (c - a);
    }
    return 17;
  }

  function showInvite() {
    if (running || qs('#new-year-invite')) return;
    const toast = document.createElement('aside');
    toast.id = 'new-year-invite';
    toast.setAttribute('role', 'status');
    toast.innerHTML = (
      '<strong>新年快乐！</strong>'
      + '<span>大肥鱼给你准备了 43 秒的小惊喜</span>'
      + '<button type="button" class="btn btn-primary" data-ny-action="play">有声播放</button>'
      + '<button type="button" class="btn btn-secondary" data-ny-action="skip">跳过</button>'
    );
    document.body.append(toast);
    toast.querySelector('[data-ny-action="play"]')?.addEventListener('click', play);
    toast.querySelector('[data-ny-action="skip"]')?.addEventListener('click', () => toast.remove());
  }

  function play() {
    if (running) return;
    running = true;
    qs('#new-year-invite')?.remove();

    const oldTab = state.activeTab;
    const oldY = window.scrollY;
    const prevFocus = document.activeElement;
    const ctl = new AbortController();
    const options = { signal: ctl.signal };

    if (oldTab !== 'overview') switchTab('overview', { updateHash: false });
    window.scrollTo(0, 0);
    document.documentElement.classList.add('new-year-playing');

    document.body.insertAdjacentHTML(
      'beforeend',
      '<div id="magic">'
        + '<div id="veil"></div>'
        + '<canvas id="pyro"></canvas>'
        + '<div id="goods"></div>'
        + '<div id="newtitle" hidden><small>HAPPY NEW YEAR</small>新年快乐</div>'
        + '<div id="shadowfish"></div>'
        + `<div id="starpet"><img alt="" src="${assets}mascot_front.png${verQuery}"></div>`
        + '<div id="talk" hidden></div>'
        + '<canvas id="spray"></canvas>'
        + '<div id="demoNotice" hidden></div>'
        + '<div id="desk">'
          + '<button id="pause" type="button">暂停</button>'
          + '<input id="scrub" type="range" min="0" max="43" step="0.01" value="0" aria-label="进度">'
          + '<button id="skip" type="button">跳过</button>'
        + '</div>'
      + '</div>',
    );

    const pet = qs('#starpet');
    const petImg = qs('#starpet img');
    const bubble = qs('#talk');
    const veil = qs('#veil');
    const goods = qs('#goods');
    const notice = qs('#demoNotice');
    const title = qs('#newtitle');
    const shadow = qs('#shadowfish');
    const bar = qs('#scrub');
    const pauseBtn = qs('#pause');
    const skipBtn = qs('#skip');
    const fx = qs('#pyro').getContext('2d');
    const front = qs('#spray').getContext('2d');

    const vids = {};
    let active = null;
    let elapsed = 0;
    let paused = false;
    let time = 0;
    let clock = 0;
    let pt = null;
    let bursts = [];
    let raf = 0;

    // Layout & canvas caches to avoid per-frame forced reflows and redundant redraws
    let W = window.innerWidth;
    let H = window.innerHeight;
    let P = 120;
    let D = 140;
    let G = 16;
    let reducedMotion = false;
    let lowPower = false;
    let rayCount = 44;
    let confettiCount = 64;
    let starCanvas = null;
    let accentStars = [];
    let titleH = 72;
    let bubbleText = '';
    let bubbleW = 0;
    let bubbleH = 0;
    let lastVeilOpacity = 0;
    let pyroDirty = false;
    let frontDirty = false;
    let lastPyroDraw = -1;

    let tank, ride, rail, home, slots = [], r = [];
    const moving = new Map();

    const labels = [
      '#btn-quick-nav', '#btn-theme-cycle',
      '.kpi-card.tone-1', '.kpi-card.tone-2', '.kpi-card.tone-3', '#btn-edit-spacetime',
      '.kpi-card.tone-0', '.logotype', '#btn-refresh-quota', '.nav-item.active',
    ];
    const targets = labels.map(qs);
    const nav = qsa('#sidebar .nav-item');
    const rest = qsa('.quota-section,.stat-sheet,.overview-bento-top > :last-child');

    const pi = Math.PI;
    const C = (x, a = 0, b = 1) => Math.max(a, Math.min(b, x));
    const L = (a, b, x) => a + (b - a) * x;
    const sm = (x) => x * x * (3 - 2 * x);
    const q = (a, b) => C((time - a) / (b - a));
    const s = (a, b) => sm(q(a, b));
    const pulse = (a, b) => Math.sin(pi * q(a, b));
    const pos = (x, y) => ({ x, y });
    const travel = (a, b, t, h = 0) => pos(L(a.x, b.x, t), L(a.y, b.y, t) - 4 * h * t * (1 - t));
    const at = (el, x, y, tr = '') => {
      el.style.transform = 'translate3d(' + x + 'px,' + y + 'px,0)' + (tr ? ' ' + tr : '');
    };

    function ensureClip(key) {
      if (vids[key]) return vids[key];
      const v = document.createElement('video');
      v.muted = true;
      v.playsInline = true;
      v.preload = 'auto';
      v.loop = true;
      v.hidden = true;
      v.src = assets + 'pet/' + key + '.webm' + verQuery;
      pet.append(v);
      vids[key] = v;
      return v;
    }

    function preloadUpcoming(curElapsed) {
      for (const [key, firstAt] of Object.entries(CLIP_FIRST_AT)) {
        if (!vids[key] && curElapsed >= firstAt - CLIP_LEAD) {
          ensureClip(key);
        }
      }
    }

    // Start only opening clips immediately; later clips load ~2.5s before first appearance
    preloadUpcoming(0);

    const music = new Audio('/api/new-year/music');
    const run = () => music.play().catch(() => {
      if (!ctl.signal.aborted && !paused) {
        notice.hidden = false;
        notice.textContent = '声音加载失败，请跳过后重试';
      }
    });

    function clipFrame(key) {
      const e = elapsed;
      if (key === 'click_wave') return e < 6 ? 2.15 + e : 2.35 + e - 39.82;
      if (key === 'work_celebrate') return 0.55 + e - 28;
      if (key === 'impact_dizzy') return 0.24 + e - 14.15;
      if (key === 'click_jump') {
        const starts = [5.8, 12.4, 16.05, 18.4, 26.1].filter((v) => v <= e + 0.001);
        return 3.52 + e - (starts.length ? starts[starts.length - 1] : 5.8);
      }
      if (key === 'move_crab') return 1 + e - 9.5;
      if (key === 'move_run') {
        const starts = [7.45, 16.05, 22.9, 35.6].filter((v) => v <= e + 0.001);
        return 0.8 + e - (starts.length ? starts[starts.length - 1] : 0);
      }
      return 0;
    }

    function pose(key) {
      const v = ensureClip(key);
      if (active !== v) {
        if (active) {
          active.pause();
          active.hidden = true;
        }
        active = v;
        const wanted = clipFrame(key);
        if (v.readyState >= 1 && Number.isFinite(wanted)) {
          try { v.currentTime = Math.max(0, wanted); } catch {}
        }
      } else if (v.readyState >= 2 && !v.seeking) {
        const wanted = clipFrame(key);
        if (Number.isFinite(wanted) && Math.abs(v.currentTime - wanted) > (paused ? 0.045 : 0.22)) {
          try { v.currentTime = Math.max(0, wanted); } catch {}
        }
      }
      const hideVideo = !!v.error || v.readyState === 0;
      if (v.hidden !== hideVideo) v.hidden = hideVideo;
      if (petImg && petImg.hidden !== !hideVideo) petImg.hidden = !hideVideo;
      if (!paused && v.paused && !v.error) v.play().catch(() => {});
      else if (paused && !v.paused) v.pause();
    }

    function rect(el, fallback) {
      if (el && el.isConnected) {
        const b = el.getBoundingClientRect();
        if (b.width > 1 && b.height > 1) {
          return { x: b.left + b.width / 2, y: b.top + b.height / 2, w: b.width, h: b.height, valid: true };
        }
      }
      const fxPos = fallback ? fallback.x : W * 0.5;
      const fyPos = fallback ? fallback.y : H * 0.42;
      return { x: fxPos, y: fyPos, w: fallback?.w || 96, h: fallback?.h || 44, valid: false };
    }

    function buildStarfield(dpr) {
      if (!starCanvas) starCanvas = document.createElement('canvas');
      starCanvas.width = Math.max(1, Math.round(W * dpr));
      starCanvas.height = Math.max(1, Math.round(H * dpr));
      const sc = starCanvas.getContext('2d');
      sc.setTransform(dpr, 0, 0, dpr, 0, 0);
      sc.clearRect(0, 0, W, H);
      accentStars = [];
      const totalStars = reducedMotion ? 60 : (lowPower ? 95 : 135);
      const accentStep = Math.max(1, Math.floor(totalStars / 18));
      for (let i = 0; i < totalStars; i++) {
        const x = ((i * 73) % 137) / 137 * W;
        const y = ((i * i * 37) % 167) / 167 * H;
        const gold = (i % 4) === 0;
        if (accentStars.length < 18 && (i % accentStep) === 0) {
          accentStars.push({ x, y, p: i, gold });
          continue;
        }
        const k = 1.05 + 0.55 * Math.sin(i);
        sc.fillStyle = gold ? '#ffdf90' : '#fff';
        sc.fillRect(x - k * 1.4, y - 0.55, k * 2.8, 1.1);
        sc.fillRect(x - 0.55, y - k * 1.4, 1.1, k * 2.8);
      }
    }

    function measure() {
      W = Math.max(280, window.innerWidth);
      H = Math.max(320, window.innerHeight);
      P = Math.min(154, W * 0.27, H * 0.194);
      D = Math.min(W * 0.196, H * 0.211, 182);
      G = Math.min(20, W * 0.023);

      reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      lowPower = reducedMotion || W < 768 || (navigator.hardwareConcurrency || 4) <= 4;
      rayCount = reducedMotion ? 18 : (lowPower ? 28 : 44);
      confettiCount = reducedMotion ? 20 : (lowPower ? 36 : 64);

      const dpr = Math.min(window.devicePixelRatio || 1, lowPower ? 1.15 : 1.5);
      for (const c of [fx, front]) {
        c.canvas.width = Math.max(1, Math.round(W * dpr));
        c.canvas.height = Math.max(1, Math.round(H * dpr));
        c.setTransform(dpr, 0, 0, dpr, 0, 0);
      }
      buildStarfield(dpr);

      pet.style.width = pet.style.height = P + 'px';
      shadow.style.width = (P * 0.68) + 'px';

      const defaultTargetPositions = [
        { x: W * 0.5, y: 28, w: 180, h: 36 },
        { x: W - 76, y: 28, w: 36, h: 36 },
        { x: W * 0.25, y: H * 0.42, w: 140, h: 96 },
        { x: W * 0.45, y: H * 0.42, w: 140, h: 96 },
        { x: W * 0.65, y: H * 0.42, w: 140, h: 96 },
        { x: W * 0.8, y: H * 0.36, w: 110, h: 36 },
        { x: W * 0.25, y: H * 0.32, w: 180, h: 96 },
        { x: 96, y: 28, w: 120, h: 36 },
        { x: W * 0.82, y: H * 0.65, w: 96, h: 36 },
        { x: 96, y: 120, w: 140, h: 40 },
      ];
      r = targets.map((el, i) => rect(el, defaultTargetPositions[i]));
      tank = rect(qs('#hero-stool-anchor'), { x: W * 0.78, y: Math.max(P * 0.9, 130), w: 140, h: 110 });
      home = pos(tank.x, tank.y + 22);
      rail = pos(W * 0.22, H * 0.44);
      ride = pos(W * 0.58, Math.max(P * 1.26, H * 0.25));
      slots = Array.from({ length: 4 }, (_, i) => pos(W / 2 + (i - 1.5) * (D + G), H * 0.459));

      // Cache title height once per resize; invalidate cached bubble size
      const wasHidden = title.hidden;
      if (wasHidden) {
        title.style.visibility = 'hidden';
        title.hidden = false;
      }
      titleH = title.offsetHeight || 72;
      if (wasHidden) {
        title.hidden = true;
        title.style.visibility = '';
      }
      bubbleW = 0;
      bubbleH = 0;
      lastPyroDraw = -1;
    }

    function lift(e) {
      if (!e) return null;
      if (moving.has(e)) return moving.get(e);
      const b = rect(e);
      if (!b.valid) return null;
      const ph = document.createElement('div');
      const sty = getComputedStyle(e);
      ph.className = e.className;
      ph.setAttribute('aria-hidden', 'true');
      Object.assign(ph.style, {
        width: b.w + 'px',
        height: b.h + 'px',
        minWidth: '0',
        visibility: 'hidden',
        flex: sty.flex,
        gridArea: sty.gridArea,
        pointerEvents: 'none',
      });
      const backup = { b, ph, style: e.getAttribute('style'), cls: e.className };
      for (const k of [
        'display', 'alignItems', 'justifyContent', 'backgroundColor', 'borderRadius',
        'padding', 'fontSize', 'color', 'gap', 'border', 'flexDirection', 'boxSizing',
      ]) {
        e.style[k] = sty[k];
      }
      e.replaceWith(ph);
      goods.append(e);
      e.classList.add('moving');
      e.style.width = b.w + 'px';
      e.style.height = b.h + 'px';
      moving.set(e, backup);
      return backup;
    }

    function drop(e) {
      if (!e) return;
      const m = moving.get(e);
      if (!m) return;
      m.ph.replaceWith(e);
      e.className = m.cls;
      if (m.style === null) e.removeAttribute('style');
      else e.setAttribute('style', m.style);
      delete e.dataset.digit;
      moving.delete(e);
    }

    function move(e, xy, deg = 0, scale = 1, face = -1, f = 0) {
      const lifted = lift(e);
      if (!lifted) return;
      const { b } = lifted;
      const w = face < 0 ? b.w : L(b.w, D, f);
      const h = face < 0 ? b.h : L(b.h, D * 1.13, f);
      e.style.width = w + 'px';
      e.style.height = h + 'px';
      if (face >= 0) {
        e.classList.add('yearTile');
        e.dataset.digit = '2027'[face];
        e.style.setProperty('--sz', (D * 0.80) + 'px');
        e.style.setProperty('--tile', TILE_BG[face]);
        e.style.setProperty('--ink', TILE_INK[face]);
        e.style.setProperty('--flip', C((f - 0.32) * 2));
        e.style.borderRadius = L(16, D * 0.21, f) + 'px';
      }
      at(e, xy.x - w * 0.5, xy.y - h * 0.5, 'rotate(' + deg + 'deg) scale(' + scale + ')');
    }

    function paintPet(xy, key, phrase, angle = 0, sz = 1, h = 0) {
      pt = pos(C(xy.x, P * 0.41, W - P * 0.41), C(xy.y, P * 0.80, H - 44));
      const x = pt.x;
      const y = pt.y;
      pose(key);
      at(pet, x - P * 0.5, y - P, 'rotate(' + angle + 'deg) scale(' + sz + ')');
      at(shadow, x - 0.34 * P, y - 3, 'scale(' + (sz * (1 - C(h / 230) * 0.8)) + ')');
      shadow.style.opacity = h > 20 ? 0.25 : 0.75;

      const hideBubble = !phrase;
      if (bubble.hidden !== hideBubble) bubble.hidden = hideBubble;
      if (hideBubble) return;
      if (phrase !== bubbleText || !bubbleW) {
        bubbleText = phrase;
        if (bubble.textContent !== phrase) bubble.textContent = phrase;
        bubbleW = bubble.offsetWidth || 120;
        bubbleH = bubble.offsetHeight || 40;
      }
      let bx = C(x - bubbleW / 2, 10, W - bubbleW - 10);
      let by = y - P * sz - bubbleH - 7;
      if (by < 8) {
        bx = x > W / 2 ? x - P * sz * 0.45 - bubbleW : x + P * sz * 0.45;
        bx = C(bx, 8, W - bubbleW - 8);
        by = Math.max(9, y - P * sz * 0.65);
      }
      bubble.style.setProperty('--pt', C(x - bx, 12, Math.max(12, bubbleW - 19)) + 'px');
      at(bubble, bx, by);
    }

    function restore() {
      for (const e of [...moving.keys()]) drop(e);
      for (const el of [...rest, ...nav]) {
        if (el) el.style.removeProperty('transform');
      }
      veil.style.opacity = 0;
      lastVeilOpacity = 0;
      title.hidden = true;
      fx.clearRect(0, 0, W, H);
      front.clearRect(0, 0, W, H);
      pyroDirty = false;
      frontDirty = false;
      lastPyroDraw = -1;
      bursts = [];
    }

    function burst(c, x, y, a, n, small = false) {
      if (a < 0 || a >= 1.45) return;
      const u = a / 1.45;
      const R = Math.min(H * 0.27, W * 0.28) * (small ? 0.46 : 1);
      const rays = small ? Math.min(rayCount, 24) : rayCount;
      c.globalAlpha = 1 - u * u;
      c.lineWidth = (small ? 2.6 : 4) * (1 - u * 0.8);
      c.lineCap = 'round';
      for (let j = 0; j < rays; j++) {
        const th = j * 2.39996 + n;
        const rad = R * (0.44 + 0.08 * (j % 8)) * (1 - (1 - u) ** 4);
        const dx = Math.cos(th);
        const dy = Math.sin(th);
        const X = x + rad * dx;
        const Y = y + rad * dy + 72 * u * u;
        c.strokeStyle = PALETTE[(n + j) % 5];
        c.beginPath();
        c.moveTo(X, Y);
        c.lineTo(X - dx * (1 - u) * R * 0.14, Y - dy * (1 - u) * R * 0.14 - 8 * u);
        c.stroke();
      }
      c.globalAlpha = 1;
    }

    function night(a, nowMs, forceCanvas) {
      const nextVeil = a <= 0 ? 0 : a * 0.955;
      if (nextVeil !== lastVeilOpacity) {
        veil.style.opacity = nextVeil;
        lastVeilOpacity = nextVeil;
      }
      const hideTitle = a < 0.03;
      if (title.hidden !== hideTitle) title.hidden = hideTitle;
      if (a <= 0) {
        if (pyroDirty) {
          fx.clearRect(0, 0, W, H);
          pyroDirty = false;
          lastPyroDraw = -1;
        }
        return;
      }

      const titleIn = s(10.45, 11.1);
      title.style.opacity = titleIn * (1 - s(14, 14.6));
      at(title, 0, H * 0.46 - D * 0.58 - titleH - 24 + 18 * (1 - titleIn));

      if (lowPower && !forceCanvas && lastPyroDraw >= 0 && (nowMs - lastPyroDraw) < 33) {
        return;
      }
      lastPyroDraw = nowMs;
      pyroDirty = true;
      fx.clearRect(0, 0, W, H);

      if (starCanvas) {
        fx.globalAlpha = a * 0.72;
        fx.drawImage(starCanvas, 0, 0, W, H);
      }
      fx.globalAlpha = a * 0.85;
      for (let i = 0; i < accentStars.length; i++) {
        const st = accentStars[i];
        const k = 1.15 + Math.sin(st.p + time * 3.1);
        fx.fillStyle = st.gold ? '#ffdf90' : '#fff';
        fx.fillRect(st.x - k * 1.5, st.y - 0.55, k * 3, 1.1);
        fx.fillRect(st.x - 0.55, st.y - k * 1.5, 1.1, k * 3);
      }
      fx.globalAlpha = 1;

      for (let i = 0; i < 12; i++) {
        burst(
          fx,
          W * [0.12, 0.89, 0.32, 0.73, 0.48][i % 5],
          H * [0.23, 0.26, 0.63, 0.16, 0.7][i % 5],
          (elapsed - FIREWORK_TIMES[i]) * 0.79,
          i,
          false,
        );
      }

      for (let i = 0; i < confettiCount; i++) {
        const k = (i * 0.067 + time * 0.24) % 1;
        fx.save();
        fx.translate(((i * 133) % 79) / 79 * W + 12 * Math.sin(i + time * 3), H * k);
        fx.rotate(i + time * 4);
        fx.globalAlpha = a * 0.8;
        fx.fillStyle = PALETTE[i % 5];
        fx.fillRect(-3, -6, 6, 12 * Math.cos(time * 3 + i));
        fx.restore();
      }
      fx.globalAlpha = 1;
    }

    function story(nowMs = performance.now(), forceCanvas = false) {
      const t = time;
      let x = home;
      let anim = 'click_wave';
      let words = '主人，借我用一下后台！';
      let tilt = 0;
      let jump = 0;
      let scale = 0.78;

      const a = s(7.2, 10.5) * (1 - s(14.5, 16.2));
      night(a, nowMs, forceCanvas);

      const button = r[1];
      const pick = pos(button.x - P * 0.37, P * 0.84);
      const board = r[0];
      const ridePoint = travel(ride, rail, s(2.8, 4.2), -H * 0.055);
      const surf = pos(ridePoint.x, ridePoint.y - 17);

      if (t > 1.28 && t < 2.8) {
        const d = s(1.28, 1.86);
        x = travel(home, pick, d, 15);
        anim = 'click_jump';
        words = '';
        tilt = -12 * pulse(1.3, 1.9);
        if (t > 1.86) {
          const j = s(1.86, 2.8);
          x = travel(pick, pos(ride.x, ride.y - 17), j, 26);
          anim = 'move_run';
          words = '出发！';
          tilt = -7;
        }
      }

      if (t > 1.86 && t < 6.3) {
        const on = s(1.86, 2.34);
        const off = s(5.15, 6.3);
        let l = travel(button, pos(C(x.x + P * 0.42, 25, W - 24), x.y - P * 0.56), on);
        if (t >= 2.8) l = pos(ridePoint.x + P * 0.42, ridePoint.y - 17 - P * 0.56);
        if (t > 4.42) l = travel(pos(rail.x + P * 0.42, rail.y - P * 0.60), pos(W * 0.15, H * 0.69), s(4.42, 5.16), H * 0.31);
        move(targets[1], travel(l, button, off, 40), s(1.86, 6.3) * 1080, 1 + 0.5 * pulse(1.86, 6.3));
      } else {
        drop(targets[1]);
      }

      if (t > 1.86 && t < 5.85) {
        const u = s(1.86, 2.8);
        const v = s(4.25, 5.85);
        const angle = 11 * pulse(1.86, 2.8) - 10 * pulse(2.8, 4.22) + 17 * pulse(4.25, 5.85);
        const center = travel(travel(board, ridePoint, u), board, v, 70);
        move(targets[0], center, angle, 1 - 0.25 * u * (1 - v));
        if (targets[0] && moving.has(targets[0]) && board.w < 100) {
          const extra = Math.min(154, W * 0.36) * u * (1 - v);
          targets[0].style.width = (board.w + extra) + 'px';
          at(targets[0], center.x - (board.w + extra) / 2, center.y - board.h * 0.5, 'rotate(' + angle + 'deg)');
          targets[0].style.background = '#d4e8ff';
        }
      } else {
        drop(targets[0]);
      }

      if (t >= 2.8 && t < 4.22) {
        x = surf;
        anim = 'move_crab';
        words = '搜索框，变滑板！';
        tilt = -12 * pulse(2.8, 4.22);
      }

      const first = pos(r[2].x, r[2].y - r[2].h * 0.44);
      if (t >= 4.22 && t < 5.68) {
        const j = s(4.22, 5.3);
        x = travel(pos(rail.x, rail.y - 17), first, j, H * 0.205);
        jump = H * 0.19 * pulse(4.22, 5.3);
        tilt = 15 * Math.sin(j * pi * 2);
        anim = t < 5.3 ? 'click_jump' : 'impact_dizzy';
        words = t < 5.25 ? '' : '哎哟！';
      }

      for (let i = 0; i < nav.length; i++) {
        const el = nav[i];
        const h = pulse(3.85 + i * 0.058, 4.65 + i * 0.058);
        el.style.transform = h > 0 ? 'translateX(' + (h * 38) + 'px) rotate(' + (h * 7) + 'deg)' : '';
      }
      for (let i = 0; i < rest.length; i++) {
        const el = rest[i];
        const h = pulse(5.16 + i * 0.09, 5.66 + i * 0.09);
        el.style.transform = h > 0 ? 'translateY(' + (h * 16) + 'px) rotate(' + (h * (i === 1 ? 1.3 : -1.3)) + 'deg)' : '';
      }

      const baseY = H * 0.46 + D * 0.58;
      const above = H * 0.46 - D * 0.58;
      const trip = [first, ...slots.slice(0, 3).map((v) => pos(v.x, above + 8)), pos(r[5].x, r[5].y + 10)];

      for (let i = 0; i < 4; i++) {
        const e = targets[2 + i];
        const b = r[2 + i];
        const st = [5.64, 6.88, 7.86, 9.17][i];
        const fin = [6.88, 7.86, 8.88, 10.56][i];
        const u = s(st, fin);
        const restoreAt = 14.32 + (3 - i) * 0.20;
        const v = s(restoreAt, restoreAt + 1.18);
        if (t > st && v < 1) {
          const dest = slots[i];
          const lifted = travel(b, dest, u, i === 3 ? H * 0.11 : Math.min(H * 0.11, 80));
          const wobble = pulse(fin, fin + 0.37);
          const point = travel(lifted, b, v, H * 0.15);
          point.y += 9 * wobble;
          const flip = s(st + 0.24, fin) * (1 - v);
          const rot = ((-1) ** i) * (pulse(st, fin) * 16 + wobble * 4 + v * 360);
          move(e, point, rot, 1 - 0.1 * wobble, i, flip);
        } else {
          drop(e);
        }
      }

      if (t >= 5.68 && t < 6.88) {
        const u = s(5.68, 6.88);
        x = travel(first, trip[1], u, Math.min(H * 0.11, 80));
        anim = 'move_run';
        words = '这块也借我一下！';
        tilt = -10 * pulse(5.68, 6.88);
      }
      if (t >= 6.88 && t < 8.88) {
        const i = t < 7.86 ? 1 : 2;
        const u = i === 1 ? s(6.88, 7.86) : s(7.86, 8.88);
        x = travel(trip[i], trip[i + 1], u, Math.min(H * 0.12, 70));
        anim = 'click_jump';
        jump = 70 * Math.sin(u * pi);
        words = i === 1 ? '再来一个 0！' : '还有一个 2！';
        tilt = 12 * Math.sin(u * pi * 2);
      }
      if (t >= 8.88 && t < 10.56) {
        const goal = pos(slots[3].x, above + 5);
        x = t < 9.25
          ? travel(trip[3], trip[4], s(8.88, 9.25), H * 0.12)
          : travel(trip[4], goal, s(9.25, 10.56), H * 0.135);
        anim = 'move_run';
        words = '还缺一个 7！';
        tilt = -7;
      }

      const bottom = pos(W * 0.5, Math.min(H - 78, baseY + P * 1.20 + (W < 560 ? 47 : 0)));
      if (t >= 10.56 && t < 11.64) {
        const u = s(10.56, 11.64);
        x = travel(pos(slots[3].x, above + 5), bottom, u, 60);
        anim = 'click_jump';
        tilt = 360 * u;
        words = '';
        jump = 60;
      }
      if (t >= 11.64 && t < 14.32) {
        x = bottom;
        words = t < 12.25 ? '' : '今年也要一起摸鱼呀！';
        anim = 'work_celebrate';
        tilt = 0;
      }
      if (t >= 14.32) {
        const u = s(14.32, 16.52);
        x = travel(bottom, home, u, H * 0.14);
        anim = t < 16.35 ? 'move_run' : 'click_wave';
        words = t < 15.9 ? '还给你，没弄坏！' : '嘿嘿～';
        tilt = 11 * pulse(14.32, 16.42);
      }

      scale = 0.78 + 0.22 * s(2, 3) * (1 - s(14.6, 16.4));
      if (anim === 'move_run') x = pos(x.x, x.y - 6 * Math.abs(Math.sin(t * 17)));
      paintPet(x, anim, words, tilt, scale, jump);

      if (t >= 11.64 && t < 14.32 && words) {
        const w = bubbleW || 160;
        at(bubble, C(W * 0.5 + P * 0.37, 9, W - w - 9), bottom.y - P * 0.78);
        if (W < 560) at(bubble, (W - w) * 0.5, baseY + 6);
      }
      bar.value = elapsed;
    }

    function renderFront() {
      const trailA = pulse(2.8, 4.3);
      const trailB = pulse(5.17, 5.79);
      bursts = bursts.filter((b) => clock - b.z < 1.5);
      const isActive = bursts.length > 0 || trailA > 0 || (trailB > 0 && r[2]?.valid);
      if (!isActive) {
        if (frontDirty) {
          front.clearRect(0, 0, W, H);
          frontDirty = false;
        }
        return;
      }
      front.clearRect(0, 0, W, H);
      frontDirty = true;

      for (const b of bursts) burst(front, b.x, b.y, clock - b.z, 3, true);

      if (trailA > 0 && pt) {
        const count = lowPower ? 14 : 24;
        for (let i = 1; i <= count; i++) {
          const k = (time * 2 + i * 0.299) % 1;
          const xx = pt.x + P * 0.38 + k * P * 1.55;
          const yy = pt.y - 6 - Math.sin(k * pi) * ((i % 7) * 13 - 8);
          front.fillStyle = (i % 3) ? '#389df3' : '#ffc450';
          front.globalAlpha = trailA * (1 - k);
          front.beginPath();
          front.arc(xx, yy, 2 + (i % 4), 0, pi * 2);
          front.fill();
        }
      }
      if (trailB > 0 && r[2]?.valid) {
        front.strokeStyle = '#4ea4ff';
        front.globalAlpha = trailB;
        front.lineWidth = 4;
        front.beginPath();
        front.ellipse(r[2].x, r[2].y - r[2].h * 0.45, 160 * q(5.17, 5.79), 42 * q(5.17, 5.79), 0, 0, pi * 2);
        front.stroke();
      }
      front.globalAlpha = 1;
    }

    function finish() {
      if (ctl.signal.aborted) return;
      ctl.abort();
      cancelAnimationFrame(raf);
      music.pause();
      music.removeAttribute('src');
      music.load();
      for (const v of Object.values(vids)) {
        v.pause();
        v.removeAttribute('src');
        v.load();
      }
      restore();
      qs('#magic')?.remove();
      document.documentElement.classList.remove('new-year-playing');
      running = false;
      if (state.activeTab === 'overview' && oldTab !== 'overview') {
        switchTab(oldTab, { updateHash: false });
      }
      window.scrollTo(0, oldY);
      if (prevFocus && typeof prevFocus.focus === 'function' && prevFocus.isConnected) {
        prevFocus.focus({ preventScroll: true });
      }
    }

    function frame(nowMs) {
      if (ctl.signal.aborted) return;
      if (!qs('#tab-overview')?.classList.contains('active')) return finish();
      try {
        clock = nowMs * 0.001;
        elapsed = music.currentTime;
        time = stageTime(elapsed);
        preloadUpcoming(elapsed);
        if (!paused && !music.paused && music.readyState >= 2) {
          story(nowMs, false);
          renderFront();
        }
        raf = requestAnimationFrame(frame);
      } catch (e) {
        finish();
        console.error(e);
      }
    }

    function toggle() {
      paused = !paused;
      pauseBtn.textContent = paused ? '继续' : '暂停';
      if (paused) {
        music.pause();
        active?.pause();
      } else {
        run();
      }
    }

    function onScrub() {
      const next = Number(bar.value) || 0;
      if (Number.isFinite(music.duration) && music.duration > 0) {
        music.currentTime = Math.min(next, music.duration);
      } else {
        try { music.currentTime = next; } catch {}
      }
      elapsed = next;
      time = stageTime(elapsed);
      preloadUpcoming(elapsed);
      story(performance.now(), true);
      renderFront();
    }

    skipBtn.addEventListener('click', finish, options);
    pauseBtn.addEventListener('click', toggle, options);
    bar.addEventListener('input', onScrub, options);
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') finish();
    }, options);
    document.addEventListener('visibilitychange', () => {
      if (document.hidden && !paused) toggle();
    }, options);
    window.addEventListener('resize', () => {
      restore();
      measure();
      story(performance.now(), true);
      renderFront();
    }, options);
    window.addEventListener('hashchange', () => {
      const h = location.hash.slice(1) || 'overview';
      if (h !== 'overview') finish();
    }, options);
    window.addEventListener('pagehide', finish, options);
    music.addEventListener('ended', finish, options);

    try {
      measure();
      story(performance.now(), true);
      renderFront();
      run();
      skipBtn.focus({ preventScroll: true });
      raf = requestAnimationFrame(frame);
    } catch (e) {
      finish();
      console.error(e);
    }
  }

  const runtime = {
    showInvite,
    play,
    isRunning: () => running,
  };

  if (window.NewYear2027 && typeof window.NewYear2027._register === 'function') {
    window.NewYear2027._register(runtime);
  } else {
    window.NewYear2027 = runtime;
  }
})();
