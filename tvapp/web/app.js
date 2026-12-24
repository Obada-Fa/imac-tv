(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  // The games that come with the TV and use phones as controllers (tvapp/game_kits.py).
  const PARTY_ICONS = {
    'tower-tumble': '<path d="M6 20V6h2.5v2.5h2V6h3v2.5h2V6H18v14z"/><path d="M10 20v-4a2 2 0 0 1 4 0v4"/>',
    'nexus-play': '<path d="M12 2.8 20 7.4v9.2l-8 4.6-8-4.6V7.4z"/><path d="M10 8.8v6.4l5.2-3.2z"/>',
  };
  function privateGameUrl(raw) {
    if (typeof raw !== 'string') return '';
    try {
      const u = new URL(raw);
      if (u.protocol !== 'http:') return '';
      const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(u.hostname);
      if (!m) return '';
      const [a, b, c, d] = [Number(m[1]), Number(m[2]), Number(m[3]), Number(m[4])];
      if (a > 255 || b > 255 || c > 255 || d > 255) return '';
      const priv = a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168);
      return priv ? u.href : '';
    } catch (e) { return ''; }
  }
  const remote = $('remote'), pair = $('pair'), sheet = $('sheet'), browser = $('browser'), tabbar = $('tabbar');
  const keyboard = new TVKeyboard(send);
  let state = null, online = false, mode = 'dpad', sheetName = '', draggingSeek = false;
  let draggingBrightness = false, brightnessReason = '', updatePending = false;
  const phoneMedia = new TVMediaControls({button: $('phone-media'), send, message,
    readState: async () => {
      const s = await api('/api/state');
      render(s);
      return s;
    }});

  async function api(path, data) {
    const options = {credentials: 'same-origin'};
    if (data !== undefined) {
      options.method = 'POST';
      options.headers = {'Content-Type': 'application/json'};
      options.body = JSON.stringify(data);
    }
    const response = await fetch(path, options);
    const result = await response.json().catch(() => null);
    if (!response.ok || result === null) {
      const error = new Error(result?.error || 'Could not read the TV response');
      error.status = response.status;
      throw error;
    }
    return result;
  }

  let toastTimer = null, lastError = '';
  function message(text) {
    $('message').hidden = !text;
    $('message').textContent = text || '';
    clearTimeout(toastTimer);
    if (text) toastTimer = setTimeout(() => { if ($('message').textContent === text) message(''); }, 6000);
  }
  // ---- Haptics: the only place this page vibrates ----
  // Feedback belongs to the finger, never to the network: nothing here is called after a request settles.
  //   press  8 ms, once per press, at touch-down (pointerdown). The same tap's click is then swallowed.
  //          In lists that scroll (posters, settings rows, sheets) a touch-down may be the start of a scroll,
  //          so there the buzz waits for the click (the tap's release) instead. Keyboard presses buzz on click.
  //   tick   4 ms per hold-to-repeat step (directions, volume), never more than one per 170 ms.
  //   long   [12, 60, 22] once, when a long-press action fires (touchpad hold = right click).
  // Off in Settings › System; a no-op where navigator.vibrate is missing (iOS Safari, desktop).
  const HAPTIC = {press: 8, tick: 4, long: [12, 60, 22]};
  let haptics = true, hapticAt = -1e9, felt = null;
  try { haptics = localStorage.getItem('remote-haptics') !== 'off'; } catch (e) {}
  const canVibrate = typeof navigator.vibrate === 'function';
  function haptic(kind) {
    if (!haptics || !canVibrate) return false;
    const now = performance.now();
    if (kind === 'tick' && now - hapticAt < 170) return false;
    hapticAt = now;
    try { navigator.vibrate(HAPTIC[kind]); } catch (e) { return false; }
    return true;
  }
  const PRESSABLE = 'button, [role=switch], label.row, .ptile';
  const SCROLLS = '.pane, #sheet-content, .hrow, #settings-tabs';
  document.addEventListener('pointerdown', e => {
    felt = null;
    const el = e.target.closest(PRESSABLE);
    if (!el || el.disabled || el.closest(SCROLLS) || el.closest('#pad')) return;
    felt = el; haptic('press');
  }, true);
  document.addEventListener('click', e => {
    const el = e.target.closest(PRESSABLE);
    if (!el || el.disabled) return;
    if (felt === el) { felt = null; return; }      // already felt at touch-down
    felt = null;
    if (e.detail === 0 || el.closest(SCROLLS)) haptic('press');
  }, true);

  // ---- Shapes: Home's node shape (hexagon, or octagon when the TV says so) as SVG ----
  const SHAPES = {hexagon: [6, 0], octagon: [8, Math.PI / 8]};
  let nodeShape = 'hexagon';
  try { if (localStorage.getItem('node-shape') === 'octagon') nodeShape = 'octagon'; } catch (e) {}
  function polyPts(r, cx = 0, cy = 0) {
    const [n, rot] = SHAPES[nodeShape];
    return Array.from({length: n}, (_, i) => [cx + r * Math.cos(rot + 2 * Math.PI * i / n), cy + r * Math.sin(rot + 2 * Math.PI * i / n)]);
  }
  const ptsAttr = pts => pts.map(([x, y]) => `${+x.toFixed(2)},${+y.toFixed(2)}`).join(' ');
  const shapeBox = () => nodeShape === 'octagon' ? [Math.cos(Math.PI / 8), Math.cos(Math.PI / 8)] : [1, Math.sqrt(3) / 2];
  // One node image: optional tinted radial body (Home's RoundNode fill), hairline, and an inner mark.
  function nodeUri({base = 0, tint = '158,204,255', a0 = 0, a1 = 0, line = 0, solid = false, core = '', inset = 0.955}) {
    const [ex, ey] = shapeBox(), poly = ptsAttr(polyPts(inset)), [r, g, b] = tint.split(',');
    const c = `rgb(${r},${g},${b})`, dark = `rgb(${Math.round(r * .6)},${Math.round(g * .6)},${Math.round(b * .7)})`;
    let s = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${-ex} ${-ey} ${2 * ex} ${2 * ey}"><defs>` +
      `<radialGradient id="r" cx="30%" cy="25%" r="85%"><stop offset="0" stop-color="${c}" stop-opacity="${a0}"/><stop offset="1" stop-color="${c}" stop-opacity="${a1}"/></radialGradient>` +
      `<linearGradient id="l" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="${c}" stop-opacity=".95"/><stop offset="1" stop-color="${dark}" stop-opacity=".9"/></linearGradient></defs>`;
    if (base) s += `<polygon points="${poly}" fill="#fff" fill-opacity="${base}"/>`;
    if (a0) s += `<polygon points="${poly}" fill="url(#r)"/>`;
    if (solid) s += `<polygon points="${poly}" fill="url(#l)"/>`;
    if (line) s += `<polygon points="${poly}" fill="none" stroke="#fff" stroke-opacity="${line}" stroke-width="1" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>`;
    s += core + '</svg>';
    return `url("data:image/svg+xml,${encodeURIComponent(s)}")`;
  }
  const TINTS = {appearance: '158,107,214', ambient: '92,133,219', display: '71,168,158', playback: '219,143,82',
    connections: '77,158,214', system: '128,143,168'};
  function applyShape(shape) {
    nodeShape = shape === 'octagon' ? 'octagon' : 'hexagon';
    try { localStorage.setItem('node-shape', nodeShape); } catch (e) {}
    const [ex, ey] = shapeBox(), root = document.documentElement.style;
    const coreDot = `<polygon points="${ptsAttr(polyPts(0.34))}" fill="#fff" fill-opacity=".92"/>`;
    const check = '<path d="M-.4 .02-.12 .3.42-.28" fill="none" stroke="#fff" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>';
    const plus = '<path d="M0-.36V.36M-.36 0H.36" fill="none" stroke="#fff" stroke-opacity=".85" stroke-width="1.5" stroke-linecap="round" vector-effect="non-scaling-stroke"/>';
    root.setProperty('--hx-ar', (ex / ey).toFixed(4));
    root.setProperty('--hx', nodeUri({base: .07, a0: .2, a1: .035, line: .26}));
    root.setProperty('--hx-press', nodeUri({base: .13, tint: '185,219,255', a0: .55, a1: .2, line: .9}));
    root.setProperty('--hx-lit', nodeUri({base: .08, a0: .46, a1: .12, line: .5}));
    root.setProperty('--hx-on', nodeUri({solid: true, line: .75, core: coreDot}));
    root.setProperty('--hx-off', nodeUri({line: .4}));
    root.setProperty('--hx-mark', nodeUri({line: .6, inset: .9}));
    root.setProperty('--hx-check', nodeUri({solid: true, line: .8, core: check}));
    root.setProperty('--hx-plus', nodeUri({base: .07, a0: .2, a1: .035, line: .4, core: plus}));
    document.querySelectorAll('#settings-tabs [role=tab]').forEach(paintBadge);
    buildHive();
    if (setState) renderSettings();
  }
  function paintBadge(b) {
    const tint = TINTS[b.id.replace('category-', '')] || '158,204,255', badge = b.querySelector('.badge');
    badge.style.setProperty('--tint', tint);
    badge.style.setProperty('--badge', nodeUri({base: .08, tint, a0: .2, a1: .04, line: .26}));
    badge.style.setProperty('--badge-lit', nodeUri({base: .1, tint, a0: .7, a1: .22, line: .55}));
  }

  // ---- Backdrop: a quiet navy gradient and blurred photo; drawn once per size ----
  let skyPhoto = null, skySize = '';
  function drawSky(force) {
    const c = $('sky'), w = innerWidth, h = Math.max(innerHeight, c.clientHeight || 0);
    const size = w + 'x' + Math.round(h / 120);
    if (!force && size === skySize) return;
    skySize = size;
    const dpr = Math.min(2, devicePixelRatio || 1), ctx = c.getContext('2d');
    c.width = Math.round(w * dpr); c.height = Math.round(h * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const navy = ctx.createLinearGradient(0, 0, 0, h);
    navy.addColorStop(0, 'rgb(13,18,31)'); navy.addColorStop(0.55, 'rgb(18,23,38)'); navy.addColorStop(1, 'rgb(5,8,15)');
    ctx.fillStyle = navy; ctx.fillRect(0, 0, w, h);
    if (skyPhoto) {
      const iw = skyPhoto.naturalWidth, ih = skyPhoto.naturalHeight, k = Math.max(w / iw, h / ih) * 1.15;
      const dw = iw * k, dh = ih * k, dx = (w - dw) / 2, dy = (h - dh) / 2;
      ctx.globalAlpha = 0.8;
      if ('filter' in ctx) { ctx.filter = 'blur(26px) saturate(1.1)'; ctx.drawImage(skyPhoto, dx, dy, dw, dh); ctx.filter = 'none'; }
      else {   // no canvas filters: a tiny copy scaled back up is a blur too
        const t = document.createElement('canvas'); t.width = 18; t.height = Math.max(8, Math.round(18 * ih / iw));
        t.getContext('2d').drawImage(skyPhoto, 0, 0, t.width, t.height);
        ctx.imageSmoothingQuality = 'high'; ctx.drawImage(t, dx, dy, dw, dh);
      }
      ctx.globalAlpha = 1;
      const dim = ctx.createLinearGradient(0, 0, 0, h);
      dim.addColorStop(0, 'rgba(8,12,22,.42)'); dim.addColorStop(0.6, 'rgba(8,12,22,.58)'); dim.addColorStop(1, 'rgba(4,6,12,.84)');
      ctx.fillStyle = dim; ctx.fillRect(0, 0, w, h);
    }
  }
  let requestedSky = null;
  function setSkyPhoto(src) {
    if (!src || src === requestedSky) return;
    requestedSky = src;
    const img = new Image();
    img.onload = () => { if (src === requestedSky) { skyPhoto = img; drawSky(true); } };
    img.onerror = () => { if (src === requestedSky) requestedSky = null; };
    img.src = src;
  }
  let skyTimer = 0;
  window.addEventListener('resize', () => { clearTimeout(skyTimer); skyTimer = setTimeout(() => { drawSky(); }, 150); });

  // ---- The honeycomb: OK node, a ring of four directions around it, four satellite nodes on its diagonal edges ----
  // A hexagon has six sides at 60°, a D-pad needs four at 90°, so the ring around OK is cut into four:
  // Up/Down are its flat top and bottom, Left/Right the chevrons that point their way. The satellites sit
  // edge to edge on the ring's four diagonal sides, as cells of one honeycomb. Units are CSS px at full size.
  const HIVE = {ro: 124, ri: 58, gap: 5, rs: 34, sgap: 6, pad: 4};
  const ICONS = {
    back: '<path d="M10 6 4 12l6 6M4.5 12H15a5 5 0 0 1 5 5v1"/>',
    home: '<path d="M4 11 12 4.5 20 11M6.5 9.5V19.5h4v-5h3v5h4V9.5"/>',
    type: '<rect x="3" y="6.5" width="18" height="11" rx="2"/><path d="M7 10.5h.01M10.3 10.5h.01M13.7 10.5h.01M17 10.5h.01M8 14h8"/>',
    search: '<circle cx="11" cy="11" r="6"/><path d="m15.5 15.5 4.5 4.5"/>',
    more: '<circle cx="6" cy="12" r=".9"/><circle cx="12" cy="12" r=".9"/><circle cx="18" cy="12" r=".9"/>',
  };
  function rayHit(o, u, poly) {
    let best = Infinity;
    for (let i = 0; i < poly.length; i++) {
      const [ax, ay] = poly[i], [bx, by] = poly[(i + 1) % poly.length], ex = bx - ax, ey = by - ay;
      const den = u[0] * ey - u[1] * ex;
      if (Math.abs(den) < 1e-9) continue;
      const t = ((ax - o[0]) * ey - (ay - o[1]) * ex) / den, s = ((ax - o[0]) * u[1] - (ay - o[1]) * u[0]) / den;
      if (t > 0 && s >= -1e-6 && s <= 1 + 1e-6) best = Math.min(best, t);
    }
    return [o[0] + u[0] * best, o[1] + u[1] * best];
  }
  const deg = a => a * Math.PI / 180;
  function ringSegment(a0, a1, inner, outer, gap) {
    const side = (a, sign) => { const u = [Math.cos(deg(a)), Math.sin(deg(a))]; return [[-u[1] * gap / 2 * sign, u[0] * gap / 2 * sign], u]; };
    const [o0, u0] = side(a0, 1), [o1, u1] = side(a1, -1);
    const between = (poly, rev) => {
      const out = poly.map(p => [p, ((Math.atan2(p[1], p[0]) * 180 / Math.PI - a0) % 360 + 720) % 360])
        .filter(([, r]) => r > 0.5 && r < a1 - a0 - 0.5).sort((a, b) => a[1] - b[1]).map(([p]) => p);
      return rev ? out.reverse() : out;
    };
    return [rayHit(o0, u0, inner), rayHit(o0, u0, outer), ...between(outer), rayHit(o1, u1, outer), rayHit(o1, u1, inner), ...between(inner, true)];
  }
  function buildHive() {
    const hive = $('hive');
    if (!hive) return;
    const [n] = SHAPES[nodeShape], ca = Math.cos(Math.PI / n), {ro, ri, gap, rs, sgap, pad} = HIVE;
    const outer = polyPts(ro), inner = polyPts(ri + gap / ca), apO = ro * ca, apI = (ri + gap / ca) * ca;
    const hex = nodeShape === 'hexagon';
    const sectors = hex ? {right: [-60, 60], down: [60, 120], left: [120, 240], up: [240, 300]}
      : {right: [-45, 45], down: [45, 135], left: [135, 225], up: [225, 315]};
    const satAngles = hex ? [210, 330, 150, 30] : [225, 315, 135, 45];
    const cells = [];   // {el, poly, glyph:[x,y], icon|arrow|label}
    for (const [dir, [a0, a1]] of Object.entries(sectors)) {
      const mid = deg((a0 + a1) / 2), r = (apI + apO) / 2;
      cells.push({el: hive.querySelector(`#dpad [data-action=${dir}]`), poly: ringSegment(a0, a1, inner, outer, gap),
        glyph: [Math.cos(mid) * r, Math.sin(mid) * r], arrow: mid});
    }
    cells.push({el: hive.querySelector('#dpad [data-action=ok]'), poly: polyPts(ri), glyph: [0, 0], label: 'OK'});
    const sats = [hive.querySelector('.sat[data-action=back]'), hive.querySelector('.sat[data-action=home]'), $('search-open'), $('more-open')];
    const satIcons = ['back', 'home', 'type', 'more'], d = apO + sgap + rs * ca;
    const satCentres = satAngles.map(a => [Math.cos(deg(a)) * d, Math.sin(deg(a)) * d]);
    sats.forEach((el, i) => cells.push({el, poly: polyPts(rs, ...satCentres[i]), glyph: satCentres[i], icon: satIcons[i]}));
    const all = cells.flatMap(c => c.poly), X0 = Math.min(...all.map(p => p[0])) - pad, Y0 = Math.min(...all.map(p => p[1])) - pad;
    const W = Math.max(...all.map(p => p[0])) + pad - X0, H = Math.max(...all.map(p => p[1])) + pad - Y0;
    hive.style.setProperty('--hive-w', W.toFixed(1) + 'px');
    hive.style.setProperty('--hive-ar', (W / H).toFixed(4));
    const place = (el, x0, y0, x1, y1) => {
      el.style.left = ((x0 - X0) / W * 100).toFixed(3) + '%'; el.style.top = ((y0 - Y0) / H * 100).toFixed(3) + '%';
      el.style.width = ((x1 - x0) / W * 100).toFixed(3) + '%'; el.style.height = ((y1 - y0) / H * 100).toFixed(3) + '%';
    };
    for (const c of cells) {
      const xs = c.poly.map(p => p[0]), ys = c.poly.map(p => p[1]);
      const x0 = Math.min(...xs), y0 = Math.min(...ys), x1 = Math.max(...xs), y1 = Math.max(...ys);
      place(c.el, x0, y0, x1, y1);
      c.el.style.setProperty('--ox', ((c.glyph[0] - x0) / (x1 - x0) * 100).toFixed(1) + '%');
      c.el.style.setProperty('--oy', ((c.glyph[1] - y0) / (y1 - y0) * 100).toFixed(1) + '%');
      const [gx, gy] = c.glyph;
      let mark = '';
      if (c.arrow !== undefined) {
        const s = 7.5, ux = Math.cos(c.arrow), uy = Math.sin(c.arrow);
        const tip = [gx + ux * s * 0.55, gy + uy * s * 0.55], back = [gx - ux * s * 0.45, gy - uy * s * 0.45];
        mark = `<g class="g"><path d="M${(back[0] - uy * s).toFixed(2)} ${(back[1] + ux * s).toFixed(2)}L${tip[0].toFixed(2)} ${tip[1].toFixed(2)}L${(back[0] + uy * s).toFixed(2)} ${(back[1] - ux * s).toFixed(2)}"/></g>`;
      } else if (c.label) {
        mark = `<text class="label" x="${gx}" y="${gy}">${c.label}</text>`;
      } else {
        const k = rs * 0.66 / 24;
        mark = `<g class="g" transform="translate(${(gx - 12 * k).toFixed(2)} ${(gy - 12 * k).toFixed(2)}) scale(${k.toFixed(4)})">${ICONS[c.icon]}</g>`;
      }
      const keep = c.el.querySelector('.sr');
      c.el.innerHTML = `<svg viewBox="${x0} ${y0} ${x1 - x0} ${y1 - y0}" aria-hidden="true" focusable="false"><polygon class="base" points="${ptsAttr(c.poly)}"/><polygon class="face" points="${ptsAttr(c.poly)}"/>${mark}</svg>`;
      if (keep) c.el.append(keep);
    }
    // Pointer mode: the touchpad takes the ring's place, in the ring's shape.
    const padEl = $('pad'), ox = outer.map(p => p[0]), oy = outer.map(p => p[1]);
    const px0 = Math.min(...ox), py0 = Math.min(...oy), px1 = Math.max(...ox), py1 = Math.max(...oy);
    place(padEl, px0, py0, px1, py1);
    padEl.style.clipPath = `polygon(${outer.map(([x, y]) => `${((x - px0) / (px1 - px0) * 100).toFixed(2)}% ${((y - py0) / (py1 - py0) * 100).toFixed(2)}%`).join(',')})`;
    const face = padEl.querySelector('.pad-face');
    face.setAttribute('viewBox', `${px0} ${py0} ${px1 - px0} ${py1 - py0}`);
    face.innerHTML = `<polygon points="${ptsAttr(polyPts(ro - 0.5))}"/>`;
  }

  // Pause bars while playing, a play triangle while paused; drawn, so no emoji font gets a say.
  function playGlyph(b, playing) {
    const v = playing ? '1' : '0';
    if (b.dataset.playing === v) return;
    b.dataset.playing = v;
    b.innerHTML = playing ? '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 6.5v11M15 6.5v11"/></svg>'
      : '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8.5 6.2v11.6L18 12z"/></svg>';
  }
  const fillRange = input => {
    const min = Number(input.min) || 0, max = Number(input.max) || 100, v = Number(input.value) || 0;
    input.style.setProperty('--fill', (max > min ? Math.max(0, Math.min(100, (v - min) / (max - min) * 100)) : 0).toFixed(1) + '%');
  };

  function connected(value, label) {
    const was = online;
    online = value;
    if (!value) { keyboard.observe(null, null, false); phoneMedia.disconnect(); }
    if (was !== value && setState) renderConnections();
    $('connection').title = label; $('connection').setAttribute('aria-label', label);
    $('connection').classList.toggle('off', !value);
    document.body.classList.toggle('offline', !value);
    $('remote-meta').textContent = label.replace(/^●\s*/, '');
    document.querySelectorAll('#controls button, #playback-help button, footer button, .apps button, #tabbar button, .pane button, #sheet-content .tsheet button').forEach(b => { if (b.disabled !== !value) b.disabled = !value; });
    document.querySelectorAll('#imac-apps .app-row').forEach(r => fillApp(r, r.app));   // Close stays off for apps that aren't running
    renderUpdateStatus();
  }

  // An unpaired phone asks the TV to put its code on screen (the TV rate-limits this too).
  // A code in the address (the TV's QR) pairs by itself, so the automatic ask waits for it to fail;
  // a tap on "Show the code on the TV again" always asks, and says what happened.
  let pairAsked = 0, urlCode = /[?&](pair|code)=\d{6}/.test(window.location.search);
  async function askTvForCode(force) {
    if (!force && (urlCode || Date.now() - pairAsked < 20000)) return;
    pairAsked = Date.now();
    if (force) $('pair-note').textContent = 'Asking the TV…';
    let shown = false;
    try { shown = (await api('/api/pair-request', {})).shown; } catch (err) {
      if (force) $('pair-note').textContent = "Couldn't reach the TV.";
      return;
    }
    if (force) $('pair-note').textContent = shown ? 'The code is on the TV now.'
      : 'The TV showed it a moment ago. Look at the TV, or tap again in a few seconds.';
  }

  function showPair() {
    const wasHidden = pair.hidden;
    $('connection').hidden = true; pair.hidden = false; remote.hidden = true; browser.hidden = true; sheet.hidden = true; sheetName = '';
    connected(false, 'Pair this phone');
    updateTabbar();
    if (wasHidden) askTvForCode(false);
  }

  function fmt(seconds) {
    seconds = Math.max(0, Math.floor(Number(seconds) || 0));
    const m = Math.floor(seconds / 60), s = String(seconds % 60).padStart(2, '0');
    return `${m}:${s}`;
  }

  function render(s) {
    renderTorboxRow('set-torbox-row', s.torbox);
    renderArabicRow(s.arabic);
    if (!state && window.NexusTv) window.NexusTv.postMessage(JSON.stringify({action: 'share'}));
    state = s;
    $('show-on-tv').hidden = !s.sharing?.media && !s.sharing?.airplay;
    $('show-on-tv').querySelector('span').textContent = s.sharing?.source ? 'Sharing' : 'Stream';
    $('show-on-tv').classList.toggle('selected', Boolean(s.sharing?.source));
    if (!setState && !settingsAsked) { settingsAsked = true; loadSettings(); }   // node shape + Home's photo
    pair.hidden = true; $('connection').hidden = false;
    connected(Boolean(s.gui), s.gui ? '● Connected' : '● TV starting');
    if (s.gui) phoneMedia.update(s);
    applyTab();
    const pb = s.playback || {}, name = (s.media && s.media.name) || pb.title;
    const desktop = String(s.app || '').startsWith('desktop:');   // an app from the PC, not one of the TV's own
    const notice = s.thermal_warning ? '⚠ TV is running hot' : s.phase === 'opening' ? 'Opening…' : !s.gui ? 'Waiting for TV screen' :
      desktop && s.app_name ? 'Controlling ' + s.app_name : '';
    $('notice').textContent = notice; $('notice').hidden = !notice;
    $('notice').classList.toggle('warn', Boolean(s.thermal_warning));
    renderView(s, pb, name);
    document.querySelectorAll('.apps button[data-app]').forEach(b => b.classList.toggle('selected', b.dataset.app === s.app));
    $('apps-open').classList.toggle('selected', desktop);
    if (s.apps_rev !== undefined && s.apps_rev !== appsRev) {
      appsRev = s.apps_rev;
      if (sheetName === 'others') loadOthers();
      if (tab === 'settings' && shortcutsLoaded) loadShortcuts();
    }
    const vol = s.volume == null ? 'Volume' : `${s.muted ? 'Muted · ' : ''}${s.volume}%`;
    $('volume-label').textContent = vol; $('np-volume-label').textContent = vol;
    const light = s.brightness;
    const off = Boolean(s.screen_off);
    // An HDMI or DisplayPort screen sets its own brightness: only the screen-off button stays.
    const external = Boolean(light && light.external);
    $('brightness').parentElement.classList.toggle('external', external);
    $('brightness').hidden = external;
    $('brightness-level').hidden = external;
    const reason = external ? '' : light === undefined ? 'Restart the TV controller to update' :
      light.level == null ? 'This display has no adjustable backlight' :
      light.available === false ? 'Run setup-privileges.sh on the TV to allow brightness control' : '';
    const power = $('screen-off');
    power.classList.toggle('off', off);
    $('light-open').classList.toggle('off', off);
    power.setAttribute('aria-pressed', String(off));
    power.setAttribute('aria-label', off ? 'Turn the TV screen back on' : 'Turn the TV screen off');
    $('brightness-level').classList.toggle('off', off);
    // The slider stays live while the screen is blank: DPMS hides the output and
    // leaves the backlight alone, so the level set now is the one seen on wake.
    $('brightness').disabled = Boolean(reason);
    $('brightness').title = off ? 'The screen is off; audio keeps playing' : reason || 'TV screen brightness';
    if (off) {
      $('brightness-level').textContent = 'Off';
    } else if (!reason && !external && !draggingBrightness) {
      $('brightness').value = light.level;
      $('brightness-level').textContent = `${light.level}%`;
      fillRange($('brightness'));
    }
    if (reason && reason !== brightnessReason) {
      brightnessReason = reason;
      message(reason);
    } else if (!reason) {
      brightnessReason = '';
    }
    $('fullscreen').classList.toggle('active', Boolean(s.fullscreen));
    $('fullscreen').setAttribute('aria-pressed', String(Boolean(s.fullscreen)));
    if (s.error) { if (s.error !== lastError) { lastError = s.error; message(s.error); } }
    else {
      lastError = '';
      if ($('message').textContent === 'Reconnecting to the TV…') message('');
    }
    // Discord: a big touchpad by default, and the phone mic's mute within thumb reach.
    const discord = Boolean(s.discord) || s.app === 'discord', phoneAudio = s.phone_audio || {};
    const bigpad = discord || desktop;   // desktop apps want the pointer first, like Discord
    const party = s.game && s.game.active && PARTY_ICONS[s.game.name] ? s.game : null;   // Tower Tumble or Nexus Play
    const inSnake = Boolean(s.game && s.game.active && !party && s.app === 'home');
    const inGame = inSnake || Boolean(party);
    $('hive').classList.toggle('discord', bigpad && !inGame);
    $('hive').classList.toggle('game-on', inGame);
    $('remote').classList.toggle('game-on', inGame);
    $('swipepad').hidden = !inSnake;
    $('game-join').hidden = !party;
    $('game-back').hidden = !inGame;
    // Nexus Play has menus of its own: Back opens and closes its pause menu, so leaving is a button of its own.
    const ownMenus = Boolean(party && party.keys);
    $('game-back').textContent = ownMenus ? 'Back' : 'Back to Home';
    $('game-home').hidden = $('game-keys').hidden = !ownMenus;
    if (party) {
      if ($('game-join').dataset.game !== party.name) {
        $('game-join').dataset.game = party.name;
        $('game-join-icon').innerHTML = '<svg viewBox="0 0 24 24">' + PARTY_ICONS[party.name] + '</svg>';
      }
      $('game-join-title').textContent = party.title || 'Party game';
      $('game-join-wall').hidden = !party.firewall;
      const joinUrl = privateGameUrl(party.join_url);
      const link = $('game-join-link');
      if (joinUrl) {
        link.href = joinUrl;
        link.hidden = false;
        $('game-join-note').textContent = 'Tap below to use this phone as your controller.';
        $('game-join-addr').textContent = joinUrl;
      } else {
        link.removeAttribute('href');
        link.hidden = true;
        $('game-join-note').textContent = 'Connect the TV to Wi-Fi to join from this phone.';
        $('game-join-addr').textContent = '';
      }
    }
    renderWeb(s);
    const micMute = $('mic-mute');
    micMute.hidden = !discord;
    micMute.disabled = !phoneAudio.mic;
    micMute.classList.toggle('muted', Boolean(phoneAudio.mic_muted));
    micMute.setAttribute('aria-pressed', String(Boolean(phoneAudio.mic_muted)));
    micMute.textContent = !phoneAudio.mic ? 'Phone mic not connected' :
      phoneAudio.mic_muted ? 'Phone mic muted · Tap to unmute' : 'Phone mic on · Tap to mute';
    if (inGame) {
      $('dpad').hidden = true;
      $('pad').hidden = true;
    } else {
      const preferred = bigpad ? 'pointer' : 'dpad';
      const remembered = sessionStorage.getItem('mode-' + (discord ? 'discord' : s.app));
      if (mode !== (remembered || preferred) && !sheetName && !keyboard.session) setMode(remembered || preferred);
      else {
        $('dpad').hidden = mode === 'pointer';
        $('pad').hidden = mode !== 'pointer';
      }
    }
    if (sheetName === 'more') renderMoreDynamic();
    if (sheetName === 'sharing') renderSharing();
    if (tab === 'settings' && setState) {
      for (const [key, , , , , network] of setState.fields || []) {
        const control = $('setting-' + key);
        if (control && network) control.disabled = !online || setState.values.style === 'bubbles';
      }
    }
  }

  const LANG = {ara: 'Arabic', ar: 'Arabic', dut: 'Dutch', nld: 'Dutch', nl: 'Dutch', eng: 'English', en: 'English',
    bul: 'Bulgarian', chi: 'Chinese', zho: 'Chinese', zh: 'Chinese', hrv: 'Croatian', cze: 'Czech', ces: 'Czech', dan: 'Danish',
    fin: 'Finnish', fre: 'French', fra: 'French', fr: 'French', ger: 'German', deu: 'German', de: 'German', gre: 'Greek', ell: 'Greek',
    heb: 'Hebrew', hun: 'Hungarian', ind: 'Indonesian', ita: 'Italian', it: 'Italian', jpn: 'Japanese', ja: 'Japanese', kor: 'Korean',
    nor: 'Norwegian', nob: 'Norwegian', per: 'Persian', fas: 'Persian', pol: 'Polish', pl: 'Polish', por: 'Portuguese', pt: 'Portuguese',
    pob: 'Portuguese (BR)', rum: 'Romanian', ron: 'Romanian', rus: 'Russian', ru: 'Russian', spa: 'Spanish', es: 'Spanish',
    swe: 'Swedish', sv: 'Swedish', tha: 'Thai', tur: 'Turkish', tr: 'Turkish', ukr: 'Ukrainian', vie: 'Vietnamese', hin: 'Hindi'};
  const LANGUAGE_OPTIONS = [...new Map(Object.entries(LANG).reverse().map(([code, name]) => [name, code])).entries()]
    .map(([name, code]) => ({name, code})).sort((a, b) => a.name.localeCompare(b.name));
  const PREFERRED = ['Arabic', 'Dutch', 'English'];
  // Language first ("English · Surround 5.1"): audio titles are often just the channel layout.
  const langName = t => {
    const code = String(t.lang || '').toLowerCase(), title = String(t.title || '').trim();
    const lang = code && code !== 'und' ? (LANG[code] || code.toUpperCase()) : '';
    if (lang && title.toLowerCase().startsWith(lang.toLowerCase())) return title;  // "Chinese (Traditional)"
    const detail = title && title.toLowerCase() !== code ? title : '';
    return [lang, detail].filter(Boolean).join(' · ') || `Track ${t.id}`;
  };
  const isPreferred = t => PREFERRED.includes(LANG[String(t.lang || '').toLowerCase()]);
  let sigs = {}, subDelay = 0, delayTouched = 0, delayWanted = null, delaySending = false;

  function chip(label, on, fn) {
    const b = document.createElement('button');
    b.type = 'button'; b.textContent = label; b.classList.toggle('on', on); b.onclick = () => { fn(); };
    return b;
  }
  function labelled(tracks) {
    const seen = {};
    return tracks.map(t => { const n = langName(t); seen[n] = (seen[n] || 0) + 1; return [t, seen[n] > 1 ? `${n} ${seen[n]}` : n]; });
  }

  // Mini player for YouTube running behind TV Home. Hidden while our own mpv card is showing.
  let ytPending = 0, ytState = null, ytAt = 0, ytDragging = false;
  const clock = sec => { sec = Math.max(0, Math.round(sec)); const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), r = sec % 60; return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + String(r).padStart(2, '0'); };
  function ytPosition() {
    if (!ytState || ytState.position == null) return 0;
    const live = ytState.status === 'Playing' ? (Date.now() - ytAt) / 1000 : 0;
    return Math.min(ytState.length || Infinity, ytState.position + live);
  }
  function ytTick() {
    if (!ytState || ytDragging || $('yt').hidden) return;
    const pos = ytPosition(), len = ytState.length || 0;
    $('yt-range').value = pos; fillRange($('yt-range')); $('yt-pos').textContent = clock(pos); $('yt-dur').textContent = '-' + clock(len - pos);
  }
  setInterval(ytTick, 250);
  function renderYoutube(yt, view) {
    const bar = $('yt');
    bar.hidden = !yt || view === 'playing';
    ytState = bar.hidden ? null : yt; ytAt = Date.now();
    if (bar.hidden) return;
    const open = yt.status === 'Open';
    bar.classList.toggle('open', open);
    $('yt-title').textContent = open ? 'YouTube is open' : (yt.title || 'YouTube');
    $('yt-artist').textContent = open ? '' : (yt.artist || '');
    $('yt-artist').hidden = open || !yt.artist;
    const art = $('yt-art');
    if (yt.art && !open) { if (art.getAttribute('src') !== yt.art) art.src = yt.art; art.hidden = false; art.onerror = () => { art.hidden = true; }; }
    else { art.hidden = true; art.removeAttribute('src'); }
    document.querySelector('#yt .yt-ctl').hidden = open;
    $('yt-show').hidden = !open;
    const seekable = !open && yt.can_seek !== false && yt.length > 0 && yt.position != null;
    $('yt-seekrow').hidden = !seekable;
    $('yt-back').hidden = $('yt-fwd').hidden = !seekable;
    if (seekable) { $('yt-range').max = yt.length; ytTick(); }
    $('yt-prev').hidden = yt.can_prev === false;
    $('yt-next').hidden = yt.can_next === false;
    $('yt-play').hidden = yt.can_pause === false;
    if (Date.now() > ytPending) playGlyph($('yt-play'), yt.status === 'Playing');
    const mode = $('yt-mode'), known = !open && (yt.youtube_mode === 'music' || yt.youtube_mode === 'video');
    mode.hidden = !known;
    if (known) {
      mode.dataset.mode = yt.youtube_mode === 'music' ? 'video' : 'music';
      mode.textContent = yt.youtube_mode === 'music' ? 'Show video' : 'Show visualizer';
      const who = document.createElement('small');
      who.textContent = 'always, for this channel';
      mode.appendChild(who);
    }
  }
  async function ytSend(params, onFail) {
    try { const r = await send('youtube_media', params); if (r && r.result && !$('yt').hidden) renderYoutube(r.result.youtube_now, $('controls').dataset.view); }
    catch (e) { if (onFail) onFail(); }
  }
  document.querySelectorAll('#yt [data-yt]').forEach(b => b.onclick = async () => {
    
    const play = $('yt-play'), before = play.dataset.playing === '1';
    if (b === play) { playGlyph(play, !before); ytPending = Date.now() + 2500; }
    await ytSend({cmd: b.dataset.yt}, () => { if (b === play) playGlyph(play, before); });
    ytPending = 0;
  });
  [[$('yt-back'), -10], [$('yt-fwd'), 10]].forEach(([b, offset]) => b.onclick = () => {
    
    if (ytState && ytState.position != null) { ytState.position = Math.max(0, ytPosition() + offset); ytAt = Date.now(); ytTick(); }
    ytSend({cmd: 'seek', offset});
  });
  const yr = $('yt-range');
  yr.addEventListener('input', () => { ytDragging = true; fillRange(yr); $('yt-pos').textContent = clock(+yr.value); $('yt-dur').textContent = '-' + clock((ytState && ytState.length || 0) - yr.value); });
  yr.addEventListener('change', () => {
    const position = +yr.value;
    if (ytState) { ytState.position = position; ytAt = Date.now(); }
    ytSend({cmd: 'set_position', position}).then(() => { ytDragging = false; });
  });
  $('yt-mode').onclick = async () => {
    
    try { const r = await send('youtube_mode', {mode: $('yt-mode').dataset.mode}); if (r && r.result && !$('yt').hidden) renderYoutube(r.result.youtube_now, $('controls').dataset.view); }
    catch (e) {}
  };
  [$('yt-open'), $('yt-show')].forEach(b => b.onclick = () => { send('select', {app: 'youtube'}).catch(() => {}); });

  // Controls for audio cast from the YouTube and YouTube Music phone apps.
  let mcPending = 0, mcState = null, mcAt = 0, mcDragging = false;
  function mcPosition() {
    if (!mcState || mcState.position == null) return 0;
    const live = mcState.status === 'Playing' ? (Date.now() - mcAt) / 1000 : 0;
    return Math.min(mcState.duration || Infinity, mcState.position + live);
  }
  function mcTick() {
    if (!mcState || mcDragging || $('mc').hidden) return;
    const pos = mcPosition(), len = mcState.duration || 0;
    $('mc-range').value = pos; fillRange($('mc-range')); $('mc-pos').textContent = clock(pos); $('mc-dur').textContent = '-' + clock(len - pos);
  }
  setInterval(mcTick, 250);
  function renderMusic(mc, view) {
    const bar = $('mc');
    bar.hidden = !mc || (view === 'playing' && mc.status !== 'Playing');
    if (bar.hidden) { mcState = null; return; }
    // the receiver writes position every 5 s: count from when it was written, not from when we heard it
    mcState = mc; mcAt = mc.updated ? Math.min(Date.now(), mc.updated * 1000) : Date.now();
    $('mc-kick').textContent = mc.status === 'Playing' ? 'Music on the TV · from your phone' : 'Music on the TV · paused';
    $('mc-title').textContent = mc.title || 'Music';
    $('mc-artist').textContent = mc.artist || '';
    $('mc-artist').hidden = !mc.artist;
    const art = $('mc-art');
    if (mc.art) { if (art.getAttribute('src') !== mc.art) art.src = mc.art; art.hidden = false; art.onerror = () => { art.hidden = true; }; }
    else { art.hidden = true; art.removeAttribute('src'); }
    const seekable = mc.duration > 0 && mc.position != null;
    $('mc-seekrow').hidden = !seekable;
    if (seekable) { $('mc-range').max = mc.duration; mcTick(); }
    $('mc-prev').hidden = !mc.can_prev;
    $('mc-next').hidden = !mc.can_next;
    if (Date.now() > mcPending) playGlyph($('mc-play'), mc.status === 'Playing');
  }
  async function mcSend(params, onFail) {
    try { const r = await send('music_media', params); if (r && r.result && !$('mc').hidden) renderMusic(r.result.music_cast, $('controls').dataset.view); }
    catch (e) { if (onFail) onFail(); message(e && e.message ? e.message : 'The music did not answer'); }
  }
  document.querySelectorAll('#mc [data-mc]').forEach(b => b.onclick = async () => {
    const play = $('mc-play'), before = play.dataset.playing === '1';
    if (b === play) { playGlyph(play, !before); mcPending = Date.now() + 2500; }
    await mcSend({cmd: b.dataset.mc}, () => { if (b === play) playGlyph(play, before); });
    mcPending = 0;
  });
  const mr = $('mc-range');
  mr.addEventListener('input', () => { mcDragging = true; fillRange(mr); $('mc-pos').textContent = clock(+mr.value); $('mc-dur').textContent = '-' + clock((mcState && mcState.duration || 0) - mr.value); });
  mr.addEventListener('change', () => {
    const position = +mr.value;
    if (mcState) { mcState.position = position; mcAt = Date.now(); }
    mcSend({cmd: 'set_position', position}).then(() => { mcDragging = false; });
  });

  // Playback prompts: each button is one server action; the TV answers the same prompts with OK / Back.
  let playbackPromptId = null;
  for (const [id, choice] of [['ph-switch', 'switch'], ['ph-dismiss', 'dismiss']]) {
    $(id).onclick = async () => {
      if (!playbackPromptId) return;
      $('ph-switch').disabled = $('ph-dismiss').disabled = true;
      try { await send('playback_suggestion', {id: playbackPromptId, choice}); await refresh(); }
      catch (e) {} finally { $('ph-switch').disabled = $('ph-dismiss').disabled = false; }
    };
  }
  [['np-skip', 'skip_segment', {}], ['un-play', 'upnext', {choice: 'play'}], ['un-cancel', 'upnext', {choice: 'cancel'}],
   ['st-continue', 'still_watching', {choice: 'continue'}], ['st-stop', 'still_watching', {choice: 'stop'}]]
    .forEach(([id, action, params]) => $(id).onclick = () => { send(action, params).then(() => refresh()).catch(() => {}); });

  const VIZ_NAMES = {edgeflow: 'Edge flow', ridge: 'Ridge', constellation: 'Constellation', terrain: 'Terrain',
    prism: 'Prism', circuit: 'Circuit', aurora: 'Aurora'};
  function renderViz(viz, view) {
    const on = Boolean(viz && viz.active) && view !== 'playing';
    $('viz-next').hidden = !on;
    if (on) $('viz-mode').textContent = VIZ_NAMES[viz.mode] || viz.mode || '';
  }
  $('viz-next').onclick = () => { send('viz_next').then(() => setTimeout(refresh, 600)).catch(() => {}); };

  // Pad / Both / Player: while something plays, the phone shows the pad, the player, or a one-row player over
  // the pad. Movies and YouTube/music each keep their own choice. Nothing on the remote scrolls.
  const LAYOUTS = ['pad', 'both', 'player'], LAYOUT_DEFAULT = {movie: 'player', yt: 'both'};
  let layouts = {...LAYOUT_DEFAULT}, layoutView = 'browse';
  try { Object.assign(layouts, JSON.parse(localStorage.getItem('remote-layout') || '{}')); } catch (e) {}
  function applyLayout(view) {
    layoutView = view;
    const kind = view === 'playing' ? 'movie' : view === 'browse' && (!$('yt').hidden || !$('mc').hidden) ? 'yt' : '';
    const layout = kind ? (LAYOUTS.includes(layouts[kind]) ? layouts[kind] : LAYOUT_DEFAULT[kind]) : '';
    const r = $('remote');
    if (kind) { r.dataset.media = kind; r.dataset.layout = layout; } else { delete r.dataset.media; delete r.dataset.layout; }
    r.classList.toggle('media-first', view === 'buffering' || (kind === 'movie' && layout === 'player'));
    $('layout-pick').hidden = !kind;
    // "Show in phone media controls" lives in the player box that is showing (only in Player).
    const host = kind === 'movie' ? $('nowplaying') : !$('mc').hidden ? $('mc') : !$('yt').hidden ? $('yt') : null;
    if (host && $('phone-media').parentElement !== host) host.appendChild($('phone-media'));
    document.querySelectorAll('#layout-pick [data-layout]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.layout === layout)));
    return layout;
  }
  document.querySelectorAll('#layout-pick [data-layout]').forEach(b => b.onclick = () => {
    const kind = $('remote').dataset.media;
    if (!kind) return;
    layouts[kind] = b.dataset.layout;
    try { localStorage.setItem('remote-layout', JSON.stringify(layouts)); } catch (e) {}
    if (state) renderView(state, state.playback || {}, (state.media && state.media.name) || (state.playback || {}).title);
    else applyLayout(layoutView);
  });

  function renderView(s, pb, name) {
    const help = s.playback_suggestion;
    playbackPromptId = help ? help.id : null;
    $('playback-help').hidden = !help;
    if (help) {
      $('ph-title').textContent = help.title;
      $('ph-message').textContent = help.message;
      $('ph-current').textContent = `Current: ${help.current}`;
      $('ph-alternative').textContent = `Try: ${help.alternative}`;
      $('ph-dismiss').textContent = help.failed ? 'Not now' : 'Keep watching';
    }
    const view = pb.active ? 'playing' : s.phase === 'buffering' ? 'buffering' : 'browse';
    const c = $('controls');
    if (c.dataset.view !== view) {
      c.dataset.view = view;
      if (view !== 'browse') { keyboard.close(); showTab('remote'); }
      if (view !== 'playing') { subDelay = 0; sigs = {}; if (sheetName === 'subs' || sheetName === 'audio') closeSheet(); }
    }
    const source = youtubePlaybackSource(s.youtube_now, s.music_cast);
    renderYoutube(source === 'youtube' ? s.youtube_now : null, view);
    renderMusic(source === 'music' ? s.music_cast : null, view);
    renderViz(s.visualizer, view);
    const layout = applyLayout(view);
    $('apps').hidden = view === 'playing';
    $('browse').hidden = view === 'buffering' || layout === 'player';
    $('buffer').hidden = view !== 'buffering';
    $('nowplaying').hidden = view !== 'playing' || layout === 'pad';
    $('mode').hidden = $('browse').hidden;
    if (view === 'buffering') {
      const b = s.buffering || {};
      $('buf-name').textContent = name || 'Starting…';
      $('buf-source').textContent = [b.stage || 'Finding the best source…', b.source].filter(Boolean).join(' · ');
      $('buf-stats').textContent = b.source ? `${b.peers || 0} peers · ${((b.speed || 0) / 1048576).toFixed(1)} MB/s` : '';
    } else if (view === 'playing') {
      const m = s.media || {};
      const seg = s.segment, un = s.upnext, sw = s.still_watching;
      $('np-skip').hidden = !seg || Boolean(un || sw);
      if (seg) $('np-skip').textContent = seg.kind === 'recap' ? 'Skip recap' : 'Skip intro';
      $('np-upnext').hidden = !un;
      if (un) {
        $('un-sec').textContent = un.seconds_left;
        $('un-title').textContent = `S${String(un.season).padStart(2, '0')}E${String(un.episode).padStart(2, '0')} · ${un.name}`;
      }
      $('np-still').hidden = !sw;
      if (sw) $('st-sec').textContent = sw.seconds_left;
      $('np-title').textContent = name || 'Video';
      const ep = m.season != null && m.episode != null ? `S${String(m.season).padStart(2, '0')} · E${String(m.episode).padStart(2, '0')}` : '';
      const sub = [ep, m.episode_name || m.episode_title].filter(Boolean).join(' · ');
      $('np-sub').textContent = sub; $('np-sub').hidden = !sub;
      const poster = $('np-poster');
      if (m.poster) { if (poster.getAttribute('src') !== m.poster) poster.src = m.poster; poster.hidden = false; poster.onerror = () => { poster.hidden = true; }; }
      else poster.hidden = true;
      playGlyph($('np-play'), !pb.paused);
      if (!draggingSeek) {
        $('seek').max = Math.max(1, pb.duration || 1);
        $('seek').value = pb.position || 0;
        fillRange($('seek'));
        $('position').textContent = fmt(pb.position);
        $('duration').textContent = '-' + fmt((pb.duration || 0) - (pb.position || 0));
      }
      const nx = s.next || (s.media && s.media.next);
      $('np-next').hidden = !nx;
      if (nx) {
        $('np-next-label').textContent = `S${String(nx.season).padStart(2, '0')}E${String(nx.episode).padStart(2, '0')}`;
        $('np-next').title = nx.name || '';
      }
      const subs = pb.subtitles || [], audio = pb.audio || [];
      const subSel = labelled(subs).find(([t]) => t.selected);
      $('pick-sub-label').textContent = (subSel ? subSel[1] : 'Off') + ' ▾';
      const audSel = labelled(audio).find(([t]) => t.selected);
      $('pick-audio').hidden = audio.length < 2;
      $('pick-audio-label').textContent = (audSel ? audSel[1] : audio.length ? 'Auto' : '—') + ' ▾';
      if (Date.now() - delayTouched > 1500) subDelay = Number(pb.sub_delay) || 0;   // a poll must not undo a change still on its way
      showDelay();
      if (sheetName === 'subs' || sheetName === 'audio') renderTrackSheet();
    }
    syncKeyboard(s);
    $('search-open').classList.toggle('on', Boolean(keyboard.session));
    const yt = s.app === 'youtube', label = yt ? 'Search YouTube' : 'Type on TV';
    const sr = $('search-open').querySelector('.sr');
    if (sr) sr.textContent = label;
    $('search-open').setAttribute('aria-label', label);
  }

  // YouTube TV's search screen is its own on-screen keyboard: when it gets the focus, offer the phone's
  // search sheet once (a new token each time focus comes back to it; closing the sheet keeps it closed).
  let ytSearchSeen = null;
  function syncYoutubeSearch(s) {
    const token = (s.app === 'youtube' && s.youtube_search?.focus) || null;
    if (token === ytSearchSeen) return;
    ytSearchSeen = token;
    if (!token || !online || sheetName || document.hidden || tab !== 'remote') return;
    const field = document.activeElement;
    if (field?.matches('input:not([type=range]),textarea')) return;
    state.youtube_search = s.youtube_search;
    openSheet('ytsearch');
  }
  let checkingYoutube = false;
  setInterval(async () => {
    if (checkingYoutube || state?.app !== 'youtube' || sheetName || document.hidden || !online || tab !== 'remote') return;
    checkingYoutube = true;
    try {
      const s = await api('/api/text-focus');
      if (s.app === state?.app) syncYoutubeSearch(s);
    } catch { /* the regular state poll handles disconnects */ }
    finally { checkingYoutube = false; }
  }, 700);

  function syncKeyboard(s) {
    syncYoutubeSearch(s);
    const focus = s.text_focus || null;
    // Catalog search has its own text field and results. Release its IME if the TV leaves search.
    if (tab === 'search' && catalogKeyboard) {
      if (focus && s.app === catalogKeyboard.app && !catalogKeyboard.focus &&
          (s.app !== 'home' || focus.startsWith('search:'))) catalogKeyboard.focus = focus;
      if ((catalogKeyboard.focus && catalogKeyboard.focus !== focus) ||
          (!catalogKeyboard.focus && Date.now() > catalogKeyboard.deadline)) $('find-input').blur();
    }
    const localField = document.activeElement;
    const localTyping = localField !== keyboard.input && localField?.matches('input:not([type=range]),textarea');
    keyboard.observe(s.app, focus, online && $('controls').dataset.view === 'browse' && tab === 'remote' &&
      !sheetName && !document.hidden && !localTyping);
  }
  // The full TV state is relatively expensive. While typing, check just focus between state polls.
  let focusReadAt = 0, checkingFocus = false;
  async function checkTypingFocus() {
    if (checkingFocus || !keyboard.session || document.hidden || !online) return;
    checkingFocus = true;
    const at = performance.now(), session = keyboard.session;
    try {
      const s = await api('/api/text-focus');
      if (at < focusReadAt || session !== keyboard.session || s.app !== state?.app) return;
      focusReadAt = at;
      state.text_focus = s.text_focus;
      syncKeyboard(s);
    } catch { /* the regular state poll handles disconnects */ }
    finally { checkingFocus = false; }
  }
  setInterval(checkTypingFocus, 450);

  $('search-open').onclick = async () => {
    // YouTube's own search box loses phone typing (and its "s" shortcut types an s): send the whole query instead.
    if (state?.app === 'youtube') { openSheet('ytsearch'); return; }
    const target = 'home';
    // Focus during the tap (required on iOS). Hold early edits until the TV confirms its field.
    const session = keyboard.open(target, null, true);
    try {
      await send('open_search');
      session.ready = true;
      checkTypingFocus();
    } catch { if (keyboard.session === session) keyboard.close(); }
  };
  function manualKeyboard() {
    // YouTube has no text fields: its search box ignores Arabic keys and takes Backspace as Back.
    if (state?.app === 'youtube' && online) { openSheet('ytsearch'); return; }
    if (state && online) keyboard.open(state.app, state.text_focus || null);
  }
  document.querySelectorAll('[data-skip]').forEach(b => b.onclick = () => {
    const p = state && state.playback; if (!p || !p.active) return;
    fire('seek', {seconds: Math.max(0, Math.min(p.duration || 86400, (p.position || 0) + Number(b.dataset.skip)))});
  });
  function showDelay() {
    const label = $('np-delay'), range = $('delay-range');
    if (!label) return;
    label.textContent = `${subDelay > 0 ? '+' : ''}${subDelay.toFixed(1)} s`;
    range.value = subDelay;
    const at = (Number(range.value) + 10) * 5;   // the bar grows out of the centre, where 0 is
    range.style.setProperty('--from', Math.min(at, 50) + '%');
    range.style.setProperty('--to', Math.max(at, 50) + '%');
    $('delay-reset').disabled = subDelay === 0;
  }
  // One request at a time, always the newest value, so a drag can't queue up or land out of order.
  async function setDelay(seconds) {
    subDelay = Math.max(-60, Math.min(60, Math.round(seconds * 10) / 10));
    delayTouched = Date.now();
    showDelay();
    delayWanted = subDelay;
    if (delaySending) return;
    delaySending = true;
    while (delayWanted !== null) {
      const value = delayWanted;
      delayWanted = null;
      await send('subdelay', {seconds: value}).catch(() => {});
    }
    delaySending = false;
    delayTouched = Date.now();
  }
  $('np-next').onclick = () => { fire('next_episode'); };
  $('pick-sub').onclick = () => openSheet('subs');
  $('pick-audio').onclick = () => openSheet('audio');

  // Bottom-sheet track picker: Off + preferred languages first, the rest under "More languages".
  function renderTrackSheet() {
    const kind = sheetName, pb = (state && state.playback) || {};
    const tracks = kind === 'subs' ? pb.subtitles || [] : pb.audio || [];
    const sig = kind + JSON.stringify(tracks.map(t => [t.id, t.selected]));
    const content = $('sheet-content');
    if (content.dataset.sig === sig) return;
    content.dataset.sig = sig;
    const pick = t => { if (kind === 'subs') fire('subtitle', {id: t ? t.id : 'no'}); else fire('audio', {id: t.id}); };
    const row = (label, on, fn) => { const b = chip((on ? '✓ ' : '') + label, on, fn); return b; };
    const named = labelled(tracks);
    const top = [], more = [];
    for (const [t, l] of named) (isPreferred(t) ? top : more).push([t, l]);
    const rank = ([t]) => PREFERRED.indexOf(LANG[String(t.lang || '').toLowerCase()]);
    top.sort((a, b) => rank(a) - rank(b));
    const list = document.createElement('div'); list.className = 'tracklist';
    if (kind === 'subs') list.append(row('Off', !tracks.some(t => t.selected), () => pick(null)));
    for (const [t, l] of top) list.append(row(l, t.selected, () => pick(t)));
    if (more.length) {
      const h = document.createElement('h3'); h.textContent = 'More languages'; list.append(h);
      for (const [t, l] of more) list.append(row(l, t.selected, () => pick(t)));
    }
    if (!tracks.length) { const p = document.createElement('p'); p.textContent = 'No tracks in this video.'; list.append(p); }
    const parts = [list];
    if (kind === 'subs') {
      const d = document.createElement('div'); d.className = 'delay';
      d.innerHTML = `<div class="delay-head"><h3>Subtitle delay</h3><button type="button" id="delay-reset">Reset</button></div>
        <div class="delay-steps"><button type="button" data-step="-0.5">−0.5</button><button type="button" data-step="-0.1">−0.1</button><output id="np-delay"></output><button type="button" data-step="0.1">+0.1</button><button type="button" data-step="0.5">+0.5</button></div>
        <input id="delay-range" type="range" min="-10" max="10" step="0.1" value="0" aria-label="Subtitle delay in seconds">
        <div class="delay-ends"><span>Earlier</span><span>Later</span></div>`;
      d.querySelectorAll('[data-step]').forEach(b => b.onclick = () => setDelay(subDelay + Number(b.dataset.step)));
      d.querySelector('#delay-reset').onclick = () => setDelay(0);
      d.querySelector('#delay-range').addEventListener('input', e => setDelay(Number(e.target.value)));
      parts.unshift(d);
    }
    content.replaceChildren(...parts);
    showDelay();
  }

  let refreshId = 0, renderedId = 0;
  async function refresh() {
    const id = ++refreshId, started = performance.now();
    let s;
    try {
      s = await api('/api/state');
    } catch (err) {
      if (id < renderedId) return;
      renderedId = id;
      if (err.status === 401 || err.message.includes('Pair')) { showPair(); return; }
      if (!pair.hidden) return;
      if (err.status) { message(err.message); return; }
      connected(false, '● Reconnecting');
      message('Reconnecting to the TV…');
      return;
    }
    if (id < renderedId) return;
    renderedId = id;
    try {
      if (started < focusReadAt && state?.app === s.app) s.text_focus = state.text_focus;
      else focusReadAt = started;
      render(s);
    } catch (err) {
      console.error('Could not render the TV remote', err);
      message('Could not refresh the remote. Close and reopen it.');
    }
  }

  async function send(action, params = {}) {
    if (!online) return;
    try {
      const result = await api('/api/commands', {action, params});
      message('');
      
      if (['update_check', 'update_install', 'select', 'home', 'back', 'open_search', 'seek', 'subtitle', 'audio', 'play', 'set_paused', 'youtube_media', 'youtube_mode', 'play_twitch', 'app_open', 'skip_segment', 'upnext', 'still_watching', 'playback_suggestion', 'restart_app', 'recover', 'timer', 'poweroff', 'brightness', 'screen', 'fullscreen'].includes(action)) refresh();
      else if (action === 'ok' && state && state.app === 'home') setTimeout(refresh, 250);
      return result;
    } catch (err) {
      message(err.message);
      throw err;
    }
  }

  function fire(action, params) { send(action, params).catch(() => {}); }

  function setMode(which) {
    mode = which;
    $('dpad').hidden = which === 'pointer';
    $('pad').hidden = which !== 'pointer';
    $('mode').textContent = which === 'pointer' ? 'Directions' : 'Pointer';
    $('hive').classList.toggle('pointer', which === 'pointer');
    if (state) sessionStorage.setItem('mode-' + (state.discord || state.app === 'discord' ? 'discord' : state.app), which);
  }

  $('show-on-tv').onclick = () => openSheet('sharing');
  let upload = null;

  function renderSharing() {
    if (!$('sharing-state')) return;
    const sharing = state?.sharing || {};
    const item = sharing.item;
    $('sharing-state').textContent = item ? `${sharing.index + 1} / ${sharing.count} · ${item.name}` :
      sharing.source ? 'Screen mirroring' : sharing.error || '';
    $('sharing-queue').hidden = !item;
    $('sharing-video').hidden = item?.kind !== 'video';
    $('sharing-stop').hidden = !sharing.source && !upload;
    $('sharing-files').disabled = !!upload || !sharing.media;
    $('sharing-airplay').hidden = !sharing.airplay;
    $('sharing-airplay').textContent = sharing.airplay_ready ?
      'iPhone · Control Center → Screen Mirroring → Nexus TV' : 'AirPlay receiver unavailable';
    $('sharing-restart').hidden = !sharing.airplay;
    $('sharing-mirror').hidden = !window.NexusTv || !sharing.mirror;
  }

  async function shareFiles(files) {
    if (upload || !files.length) return;
    const job = upload = {request: null, cancelled: false};
    let id;
    let error;
    renderSharing();
    try {
      for (const [index, file] of files.entries()) {
        if (job.cancelled) break;
        const query = new URLSearchParams({name: file.name});
        if (id) query.set('id', id);
        try {
          const result = await new Promise((resolve, reject) => {
            const request = job.request = new XMLHttpRequest();
            request.open('POST', '/api/sharing/upload?' + query);
            request.responseType = 'json';
            request.upload.onprogress = event => {
              const percent = Math.floor(100 * event.loaded / file.size);
              const status = $('sharing-progress');
              if (status) status.textContent = `Sending ${index + 1} of ${files.length} · ${percent}%`;
            };
            request.onload = () => request.status === 200 ? resolve(request.response.result) :
              reject(new Error(request.response?.error || 'Could not send this file'));
            request.onerror = request.onabort = () => reject(new Error('Upload interrupted'));
            request.send(file);
          });
          id = result.id;
          if (state) state.sharing = result;
          if (sheetName === 'sharing') renderSharing();
        } catch (err) {
          error = err.message;
          if (id || job.cancelled) break;
        }
      }
    } finally {
      upload = null;
      if (sheetName === 'sharing') {
        $('sharing-progress').textContent = job.cancelled ? '' : error || '';
        renderSharing();
      }
      refresh();
    }
  }

  function openSheet(name) {
    keyboard.close();
    sheetName = name; sheet.hidden = false; updateTabbar();
    $('sheet-title').textContent = {sharing: 'Show on TV', web: 'Browser', more: 'Quick actions', off: 'Turn off', torbox: 'Connect TorBox', ytsearch: 'Search YouTube', arabic: 'ArabP2P sign in', tmdb: 'TMDB key', subdl: 'SubDL key', subsource: 'Subsource key', subs: 'Subtitles', audio: 'Audio', others: 'All apps', output: 'Sound output'}[name];
    const content = $('sheet-content');
    delete content.dataset.sig;
    if (name === 'subs' || name === 'audio') { renderTrackSheet(); return; }
    if (name === 'others') { renderOthersSheet(); return; }
    if (name === 'sharing') {
      content.innerHTML = `<p id="sharing-state" class="meta" role="status"></p>
        <div class="sheet-row"><button id="sharing-files" type="button">Choose photos or videos</button>
        <button id="sharing-mirror" type="button" hidden>Mirror screen</button></div>
        <input id="sharing-picker" type="file" accept="image/*,video/*" multiple hidden>
        <p id="sharing-progress" class="meta" role="status"></p><p id="sharing-airplay" class="meta"></p>
        <div id="sharing-queue" class="sheet-row" hidden><button data-share="previous">Previous</button><button data-share="next">Next</button></div>
        <div id="sharing-video" class="sheet-row" hidden><button data-share="rewind">−10s</button><button data-share="pause">Play / Pause</button><button data-share="forward">+10s</button></div>
        <div class="sheet-row"><button id="sharing-restart" data-share="restart_airplay">Restart AirPlay</button>
        <button id="sharing-stop" data-share="stop">Stop sharing</button></div>`;
      $('sharing-files').onclick = () => $('sharing-picker').click();
      $('sharing-picker').onchange = event => {
        const files = Array.from(event.target.files);
        event.target.value = '';
        shareFiles(files);
      };
      $('sharing-mirror').onclick = () => window.NexusTv.postMessage(JSON.stringify({action: 'mirror'}));
      content.querySelectorAll('[data-share]').forEach(button => {
        button.onclick = async () => {
          if (button.dataset.share === 'stop' && upload) {
            upload.cancelled = true;
            upload.request?.abort();
          }
          try { await send('sharing', {cmd: button.dataset.share}); }
          catch (_) { /* send displays the TV error */ }
          finally { refresh(); }
        };
      });
      renderSharing();
      return;
    } else if (name === 'web') { renderWebSheet(); return; }
    if (name === 'output') { renderOutputSheet(); return; }
    if (name === 'torbox') {
      renderTorbox(content);
    } else if (name === 'arabic' || name === 'tmdb' || name === 'subdl' || name === 'subsource') {
      renderArabicSheet(content, name);
    } else if (name === 'ytsearch') {
      content.innerHTML = `<form id="yt-form" autocomplete="off"><input id="yt-q" type="search" dir="auto" enterkeyhint="search" maxlength="200" autocomplete="off" placeholder="Search YouTube" aria-label="Search YouTube"><p class="yt-hint">Results show on the TV as you type</p><div class="sheet-row"><button type="submit" id="yt-go" class="primary">Search</button></div></form><p id="yt-error" class="tb-error" role="alert"></p>`;
      const q = $('yt-q'), start = (state?.youtube_search?.query || '').trim();
      // Typing replaces the last search; a tap places the cursor to edit it instead.
      q.value = start;
      q.focus();
      if (start) q.select();
      let sent = start, timer = 0;
      const live = () => {
        const query = q.value.trim();
        if (!query || query === sent || sheetName !== 'ytsearch') return;
        sent = query;
        send('youtube_search', {query, live: true})
          .then(() => { if ($('yt-error')) $('yt-error').textContent = ''; })
          .catch(ex => { if ($('yt-error')) $('yt-error').textContent = ex.message || 'Could not search'; });
      };
      q.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(live, 400); });
      $('yt-form').onsubmit = async e => {
        e.preventDefault();
        clearTimeout(timer);
        const query = q.value.trim();
        if (!query) return;
        try { await youtubeSearch(query); closeSheet(); }
        catch (ex) { $('yt-error').textContent = ex.message || 'Could not search'; }
      };
    } else if (name === 'off') {
      content.innerHTML = `<p>Full shutdown keeps the iMac cool. To start it again, press the physical power button.</p><div class="sheet-row"><button id="off-confirm" class="danger">Turn off iMac</button><button id="off-cancel">Cancel</button></div>`;
      $('off-confirm').onclick = () => fire('poweroff', {confirm: true});
      $('off-cancel').onclick = closeSheet;
    } else {
      content.innerHTML = `<label>Turn off after</label><div class="sheet-row"><button data-minutes="15">15m</button><button data-minutes="30">30m</button><button data-minutes="60">1h</button><button data-minutes="90">1h 30m</button></div><p id="timer-status">No timer set</p><div class="sheet-row"><button data-minutes="0">Cancel timer</button></div><label>Sound</label><div class="sheet-row"><button id="quick-output" type="button">Sound output</button></div><label>Playback</label><div class="sheet-row"><button id="quick-subtitles" type="button">Subtitles</button></div><div class="sheet-row"><button data-action="menu">Menu</button><button data-action="left">Rewind</button><button data-action="right">Forward</button></div><div class="sheet-row"><button id="turn-off" class="danger">Turn off iMac</button></div>`;
      $('turn-off').onclick = () => openSheet('off');
      $('quick-subtitles').onclick = () => openSheet('subs');
      $('quick-output').onclick = () => openSheet('output');
      content.querySelectorAll('[data-minutes]').forEach(b => b.onclick = () => {
        send('timer', {minutes: Number(b.dataset.minutes) || null}).then(refresh).catch(() => {});
      });
      renderMoreDynamic();
    }
  }

  async function renderOutputSheet(pick) {
    const content = $('sheet-content');
    if (!pick) content.innerHTML = '<p>Looking for sound outputs…</p>';
    let outputs = null;
    try {
      outputs = (await (pick ? send('audio_output', {id: pick}) : send('audio_outputs'))).result.outputs;
    } catch (e) {
      if (!pick) outputs = [];
    }
    if (sheetName !== 'output' || !outputs) return;
    const list = document.createElement('div'); list.className = 'tracklist';
    for (const o of outputs) list.append(chip((o.current ? '✓ ' : '') + o.name, o.current, () => { if (!o.current) renderOutputSheet(o.id); }));
    if (!outputs.length) { const p = document.createElement('p'); p.textContent = 'No sound outputs found on the TV.'; list.append(p); }
    content.replaceChildren(list);
  }

  function renderMoreDynamic() {
    if (!state || sheetName !== 'more') return;
    const timer = state.timer;
    $('timer-status').textContent = timer.active ? `Turns off at ${new Date(timer.deadline * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'})}` : 'No timer set';
    $('quick-subtitles').hidden = !state.capabilities.subtitles;
  }

  // ---- TorBox key: the value lives only in a local variable, for as long as the request takes ----
  let torboxDone = null;
  const skipGet = () => { try { return localStorage.getItem('torbox-skip') === '1'; } catch (e) { return false; } };
  const skipSet = on => { try { on ? localStorage.setItem('torbox-skip', '1') : localStorage.removeItem('torbox-skip'); } catch (e) {} };
  const needsTorbox = () => !!(state && state.torbox && state.torbox.configured === false && !skipGet());

  function openTorbox(done) {
    torboxDone = done || null;
    openSheet('torbox');
  }

  function renderTorbox(content) {
    const done = torboxDone; torboxDone = null;
    content.innerHTML = `<p>Cached movies start instantly. Find your key at torbox.app → Settings → API.</p><form id="tb-form" autocomplete="off"><div class="keyrow"><input type="password" id="tb-key" name="tb-key" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" enterkeyhint="done" maxlength="128" placeholder="Paste your TorBox API key" aria-label="TorBox API key"><button type="button" id="tb-eye" aria-label="Show key" aria-pressed="false">👁</button></div><div class="sheet-row"><button type="submit" id="tb-save" class="primary">${done ? 'Save &amp; play' : 'Save'}</button>${done ? '<button type="button" id="tb-skip">Use torrents instead</button>' : ''}</div></form><p id="tb-error" class="tb-error" role="alert"></p><p class="muted">Sent only to your TV, which checks it with TorBox and keeps it there. It's never shown again.</p>`;
    const input = $('tb-key'), err = $('tb-error'), save = $('tb-save'), skip = $('tb-skip');
    $('tb-eye').onclick = () => {
      const show = input.type === 'password';
      input.type = show ? 'text' : 'password';
      $('tb-eye').setAttribute('aria-pressed', String(show));
      $('tb-eye').setAttribute('aria-label', show ? 'Hide key' : 'Show key');
    };
    if (skip) skip.onclick = () => { skipSet(true); closeSheet(); if (done) done(); };
    $('tb-form').onsubmit = async e => {
      e.preventDefault();
      if (save.disabled) return;
      const key = input.value.trim();
      input.value = ''; input.type = 'password'; input.blur();
      $('tb-eye').setAttribute('aria-pressed', 'false');
      if (!key) { err.textContent = 'Paste your TorBox API key first'; return; }
      err.textContent = '';
      const label = save.textContent;
      save.disabled = true; if (skip) skip.disabled = true; $('tb-eye').disabled = true;
      save.textContent = 'Checking with TorBox…';
      try {
        await send('torbox_key', {key});
      } catch (ex) {
        if (sheetName !== 'torbox') return;
        err.textContent = ex.message || 'Could not save the key';
        save.textContent = label; save.disabled = false; if (skip) skip.disabled = false; $('tb-eye').disabled = false;
        return;
      }
      skipSet(false);
      if (state) state.torbox = {configured: true};
      renderTorboxRow('set-torbox-row', {configured: true});
      if (sheetName === 'torbox') closeSheet();
      if (done) done();
      refresh();
    };
  }

  // Small builders for the glass rows that Settings is made of.
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function rowText(title, sub) {
    const t = el('span', 'rt', title);
    if (sub) t.append(el('small', '', sub));
    return t;
  }
  function actionRow(title, sub, fn, cls) {
    const b = el('button', 'row' + (cls ? ' ' + cls : '')); b.type = 'button';
    b.append(rowText(title, sub), el('i', 'chev')); b.onclick = fn;
    return b;
  }
  // Settings is re-fetched on every state poll; a part is rebuilt only when what it shows changed.
  const drawn = new WeakMap();
  function changed(node, ...inputs) {
    const sig = JSON.stringify(inputs);
    if (drawn.get(node) === sig) return false;
    drawn.set(node, sig);
    return true;
  }
  function section(container, title) {
    container.append(el('h3', '', title));
    const card = el('div', 'glass rows'); container.append(card);
    return card;
  }

  function renderTorboxRow(id = 'torbox-row', torbox = state && state.torbox) {
    const row = $(id);
    if (!row || !torbox) return;
    const on = !!torbox.configured;
    if (row.dataset.on === String(on)) return;
    row.dataset.on = String(on);
    const status = el('div', 'row static');
    status.append(rowText(on ? 'Connected' : 'Not connected', on ? 'Cached movies start instantly' : 'Add an API key to stream cached movies'),
      el('span', 'rv', on ? 'TorBox' : ''));
    const parts = [status, actionRow(on ? 'Change API key' : 'Add API key', 'Checked with TorBox, kept on the TV', () => openTorbox(null))];
    if (on) {
      parts.push(actionRow('Remove key', '', async () => {
        if (!confirm('Remove the TorBox key from the TV?')) return;
        try {
          await send('torbox_remove');
          if (state) state.torbox = {configured: false};
          renderTorboxRow(); renderTorboxRow('set-torbox-row', {configured: false});
        }
        catch (e) { message(e.message); }
      }, 'danger'));
    }
    row.replaceChildren(...parts);
  }

  // ---- Arabic sources (ArabP2P login, optional TMDB key): values live only for the request ----
  function renderArabicRow(arabic) {
    const row = $('set-arabic-row');
    if (!row || !arabic) return;
    const sig = JSON.stringify(arabic);
    if (row.dataset.sig === sig) return;
    row.dataset.sig = sig;
    const status = el('div', 'row static');
    const sub = !arabic.arabp2p ? 'Sign up at arabp2p.net, then sign in here'
      : (arabic.ready ? 'Arabic dubs and Arabic titles show first in Sources' : 'Add a TorBox key to play them');
    status.append(rowText(arabic.arabp2p ? `Signed in as ${arabic.user}` : 'Not signed in', sub), el('span', 'rv', 'ArabP2P'));
    const parts = [status, actionRow(arabic.arabp2p ? 'Change login' : 'Sign in to ArabP2P', 'Checked with ArabP2P, kept on the TV', () => openSheet('arabic'))];
    if (arabic.arabp2p) parts.push(actionRow('Sign out', '', () => removeArabic('arabic_remove', 'Forget the ArabP2P login on the TV?'), 'danger'));
    parts.push(actionRow(arabic.tmdb ? 'Change TMDB key' : 'Add TMDB key', 'Optional: better Arabic titles', () => openSheet('tmdb')));
    if (arabic.tmdb) parts.push(actionRow('Remove TMDB key', '', () => removeArabic('tmdb_remove', 'Remove the TMDB key from the TV?'), 'danger'));
    for (const [p, n] of [['subdl', 'SubDL'], ['subsource', 'Subsource']]) {
      parts.push(actionRow(arabic[p] ? `Change ${n} key` : `Add ${n} key`, 'Optional: Arabic subtitles for normal releases', () => openSheet(p)));
      if (arabic[p]) parts.push(actionRow(`Remove ${n} key`, '', () => removeArabic('subtitle_key_remove', `Remove the ${n} key from the TV?`, {provider: p}), 'danger'));
    }
    row.replaceChildren(...parts);
  }

  async function removeArabic(action, question, params) {
    if (!confirm(question)) return;
    try { const r = await send(action, params); if (r && r.result && r.result.arabic) renderArabicRow(r.result.arabic); }
    catch (e) { message(e.message); }
  }

  function renderArabicSheet(content, name) {
    const login = name === 'arabic', subKey = name === 'subdl' || name === 'subsource';
    const site = name === 'subdl' ? 'SubDL' : 'Subsource';
    const attrs = 'autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false"';
    content.innerHTML = login
      ? `<p>Your ArabP2P account. Its releases play through TorBox, which seeds them back so your ratio stays fine.</p><form id="ar-form" autocomplete="off"><input id="ar-user" ${attrs} maxlength="64" placeholder="Username" aria-label="ArabP2P username"><input type="password" id="ar-pass" ${attrs} maxlength="128" placeholder="Password" aria-label="ArabP2P password"><div class="sheet-row"><button type="submit" id="ar-save" class="primary">Sign in</button></div></form><p id="ar-error" class="tb-error" role="alert"></p><p class="muted">Sent only to your TV, which keeps it there.</p>`
      : subKey
      ? `<p>Optional. A free ${site} API key (${name === 'subdl' ? 'subdl.com' : 'subsource.net'} → Account → API) adds the Arabic subtitles that best fit what's playing.</p><form id="ar-form" autocomplete="off"><input type="password" id="ar-pass" ${attrs} maxlength="200" placeholder="${site} API key" aria-label="${site} API key"><div class="sheet-row"><button type="submit" id="ar-save" class="primary">Save</button></div></form><p id="ar-error" class="tb-error" role="alert"></p>`
      : `<p>Optional. A free TMDB key gives better Arabic titles. Without it, Wikidata is used.</p><form id="ar-form" autocomplete="off"><input type="password" id="ar-pass" ${attrs} maxlength="400" placeholder="TMDB API key or read access token" aria-label="TMDB key"><div class="sheet-row"><button type="submit" id="ar-save" class="primary">Save</button></div></form><p id="ar-error" class="tb-error" role="alert"></p>`;
    const err = $('ar-error'), save = $('ar-save');
    $('ar-form').onsubmit = async e => {
      e.preventDefault();
      if (save.disabled) return;
      const user = login ? $('ar-user').value.trim() : '', secret = $('ar-pass').value;
      $('ar-pass').value = '';
      if ((login && !user) || !secret.trim()) { err.textContent = login ? 'Enter your username and password' : subKey ? 'Paste the API key first' : 'Paste your TMDB key first'; return; }
      err.textContent = ''; save.disabled = true;
      const label = save.textContent;
      save.textContent = login ? 'Signing in…' : subKey ? `Checking with ${site}…` : 'Checking with TMDB…';
      try {
        const r = await send(login ? 'arabic_login' : subKey ? 'subtitle_key' : 'tmdb_key',
          login ? {user, password: secret} : subKey ? {provider: name, key: secret.trim()} : {key: secret.trim()});
        if (r && r.result && r.result.arabic) renderArabicRow(r.result.arabic);
        if (sheetName === name) closeSheet();
      } catch (ex) {
        if (sheetName !== name) return;
        err.textContent = ex.message || 'Could not save';
        save.textContent = label; save.disabled = false;
      }
    };
  }

  function closeSheet() { sheet.hidden = true; sheetName = ''; titleToken++; updateTabbar(); }
  $('sheet-close').onclick = closeSheet;
  $('mode').onclick = () => setMode(mode === 'pointer' ? 'dpad' : 'pointer');
  $('mic-mute').onclick = () => send('mic_mute').then(r => {
    if (state && state.phone_audio) state.phone_audio.mic_muted = Boolean(r && r.muted);
    if (state) render(state);
  }).catch(() => {});
  // One request per drag: the readout follows the thumb, the TV changes on release.
  $('brightness').addEventListener('pointerdown', () => draggingBrightness = true);
  $('brightness').addEventListener('input', () => {
    draggingBrightness = true;
    $('brightness-level').textContent = `${$('brightness').value}%`;
    fillRange($('brightness'));
  });
  $('brightness').addEventListener('change', () => {
    draggingBrightness = false;
    send('brightness', {level: Number($('brightness').value)}).catch(() => {});
  });
  // A tap that lands on the thumb fires no change event, so release the latch here
  // or the slider would stop tracking the TV for the rest of the session.
  document.addEventListener('pointerup', () => draggingBrightness = false);
  document.addEventListener('pointercancel', () => draggingBrightness = false);

  $('type-open').onclick = manualKeyboard;
  $('more-open').onclick = () => openSheet('more');
  $('np-more-open').onclick = () => openSheet('more');
  // A plain toggle: the server reads the live X state, so a press always flips
  // the screen even if this phone is looking at a poll that is a second old.
  $('screen-off').onclick = () => fire('screen');
  // Brightness and screen off sit behind the sun button beside the volume, so they cost the pad no height.
  let lightTimer = 0;
  function showLight(open) {
    $('light-pop').hidden = !open;
    $('light-open').setAttribute('aria-expanded', String(open));
    $('light-open').classList.toggle('lit', open);
    clearTimeout(lightTimer);
    if (open) lightTimer = setTimeout(() => { if (!draggingBrightness) showLight(false); }, 6000);
  }
  $('light-open').onclick = () => showLight($('light-pop').hidden);
  $('light-pop').addEventListener('pointerdown', () => showLight(true));
  document.addEventListener('pointerdown', e => {
    if (!$('light-pop').hidden && !e.target.closest('#light-pop,#light-open')) showLight(false);
  });
  $('seek').addEventListener('pointerdown', () => draggingSeek = true);
  $('seek').addEventListener('input', () => {
    const v = Number($('seek').value), max = Number($('seek').max);
    $('position').textContent = fmt(v); $('duration').textContent = '-' + fmt(max - v);
    fillRange($('seek'));
  });
  $('seek').addEventListener('change', () => {
    fire('seek', {seconds: Number($('seek').value)}); draggingSeek = false;
  });
  document.querySelectorAll('.apps button[data-app]').forEach(b => b.onclick = () => fire('select', {app: b.dataset.app}));

  // One event path per press. A physical keyboard click has detail=0.
  const held = new Map();
  document.addEventListener('pointerdown', e => {
    const b = e.target.closest('[data-action]');
    if (!b || b.disabled) return;
    e.preventDefault();   // the touch-down buzz comes from the capture listener at the top
    b.classList.add('pressed');
    const action = b.dataset.action;
    const params = action === 'volume' ? {direction: Number(b.dataset.direction)} : {};
    fire(action, params);
    try { b.setPointerCapture(e.pointerId); } catch (x) {}
    if (['up', 'down', 'left', 'right', 'volume'].includes(action)) {
      const delay = setTimeout(() => {
        const interval = setInterval(() => { haptic('tick'); fire(action, params); }, 180);
        held.set(b, {interval});
      }, 450);
      held.set(b, {delay});
    }
  });
  function release(e) {
    const b = e.target.closest('[data-action]');
    if (!b) return;
    b.classList.remove('pressed');
    const h = held.get(b);
    if (h) { clearTimeout(h.delay); clearInterval(h.interval); held.delete(b); }
  }
  document.addEventListener('pointerup', release);
  document.addEventListener('pointercancel', release);
  document.addEventListener('lostpointercapture', release);
  function releaseAll() {
    for (const [button, timer] of held) {
      clearTimeout(timer.delay); clearInterval(timer.interval);
      button.classList.remove('pressed');
    }
    held.clear();
    document.querySelectorAll('.pressed').forEach(b => b.classList.remove('pressed'));
  }
  window.addEventListener('blur', releaseAll);
  document.addEventListener('visibilitychange', () => { if (document.hidden) { releaseAll(); keyboard.close(); } });
  document.addEventListener('click', e => {
    const b = e.target.closest('[data-action]');
    if (b && !b.disabled && e.detail === 0) {
      fire(b.dataset.action, b.dataset.action === 'volume' ? {direction: Number(b.dataset.direction)} : {});
    }
  });

  // ---- TV browser: address bar, page buttons and the Browser sheet (tabs and the rest of the toolbar) ----
  const webUrl = $('web-url'), padHint = $('pad').querySelector('small'), padHintText = padHint.textContent;
  const webTabs = s => (s && s.browser && s.browser.tabs) || [];
  const webFront = s => webTabs(s).find(t => t.active);
  const webDo = (doing, params) => send('browser', {do: doing, ...params}).then(() => refresh()).catch(() => {});
  function renderWeb(s) {
    $('webnav').hidden = !s.tv_browser;
    $('hive').classList.toggle('webnav-on', Boolean(s.tv_browser));
    $('remote').classList.toggle('web-on', Boolean(s.tv_browser));   // less around it, so the touchpad gets the room
    padHint.textContent = s.tv_browser ? 'Tap to click · hold for right click · slide the right edge to scroll' : padHintText;
    if (!s.tv_browser) { if (sheetName === 'web') closeSheet(); return; }
    const front = webFront(s);
    $('web-tab-count').textContent = webTabs(s).length || '–';
    webUrl.placeholder = (front && front.title) || 'Search or type a website';
    if (sheetName === 'web') renderWebSheet();
  }
  // Sites this phone opened from the address bar, offered while the bar is in use
  function recentSites() {
    try { return JSON.parse(localStorage.getItem('web-recent') || '[]'); } catch (x) { return []; }
  }
  function rememberSite(text) {
    if (!/^(https?:\/\/)?[\w-]+(\.[\w-]+)+([:/?#]\S*)?$/.test(text)) return;   // a search isn't a site
    const site = text.replace(/^https?:\/\/(www\.)?/, '');
    try { localStorage.setItem('web-recent', JSON.stringify([site, ...recentSites().filter(r => r !== site)].slice(0, 6))); } catch (x) {}
  }
  function drawRecent() {
    const box = $('web-recent'), sites = recentSites();
    box.textContent = '';
    box.hidden = !sites.length;
    for (const site of sites) {
      const b = el('button'); b.type = 'button'; b.textContent = site;
      b.addEventListener('pointerdown', e => e.preventDefault());   // keeps the bar focused until the tap lands
      b.onclick = () => { rememberSite(site); webDo('open', {text: site}); webUrl.blur(); };
      box.append(b);
    }
  }
  function renderWebSheet() {
    const content = $('sheet-content'), tabs = webTabs(state);
    const sig = JSON.stringify(tabs);
    if (content.dataset.sig === sig) return;
    content.dataset.sig = sig;
    content.textContent = '';
    const list = el('div', 'webtabs');
    for (const tab of tabs) {
      const row = el('div', 'webtab' + (tab.active ? ' on' : ''));
      const open = el('button', 'webtab-open'); open.type = 'button';
      const title = el('b'); title.textContent = tab.title || 'New tab';
      const url = el('small'); url.textContent = tab.url.replace(/^https?:\/\/(www\.)?/, '');
      open.append(title, url);
      open.onclick = () => { closeSheet(); webDo('tab', {id: tab.id}); };
      const close = el('button', 'webtab-close'); close.type = 'button'; close.textContent = '×';
      close.setAttribute('aria-label', 'Close ' + (tab.title || 'tab'));
      close.onclick = () => webDo('close_tab', {id: tab.id});
      row.append(open, close); list.append(row);
    }
    if (!tabs.length) { const none = el('p'); none.textContent = 'Brave isn’t answering yet.'; list.append(none); }
    const rowOf = (...items) => {
      const row = el('div', 'sheet-row');
      for (const [label, fn] of items) { const b = el('button'); b.type = 'button'; b.textContent = label; b.onclick = fn; row.append(b); }
      return row;
    };
    const go = page => () => { closeSheet(); webDo(page); };
    content.append(list, rowOf(['New tab', go('new_tab')]),
      rowOf(['Zoom −', () => webDo('zoom_out')], ['100%', () => webDo('zoom_reset')], ['Zoom +', () => webDo('zoom_in')]),
      rowOf(['Shields', go('shields')], ['Bookmarks', go('bookmarks')]),
      rowOf(['History', go('history')], ['Downloads', go('downloads')]),
      rowOf(['Settings', go('settings')], ['Menu on TV', () => { closeSheet(); fire('menu'); }]),
      rowOf(['Close Brave', () => { if (confirm('Close Brave on the TV?')) { closeSheet(); webDo('quit'); } }]));
  }
  document.querySelectorAll('[data-web]').forEach(b => b.onclick = () => webDo(b.dataset.web));
  $('web-tabs').onclick = () => openSheet('web');
  $('web-type').onclick = manualKeyboard;
  webUrl.onfocus = () => {     // like a phone browser: the current address, ready to be typed over
    const front = webFront(state);
    if (front && !webUrl.value) { webUrl.value = front.url; webUrl.select(); }
    drawRecent();
  };
  webUrl.onblur = () => { webUrl.value = ''; $('web-recent').hidden = true; };
  $('web-form').onsubmit = e => {
    e.preventDefault();
    const text = webUrl.value.trim();
    if (text) { rememberSite(text); webDo('open', {text}); }
    webUrl.blur();
  };

  // ---- Touchpad: quiet, coalesced per frame, one move request in flight ----
  const pad = $('pad');
  const quiet = (action, params) => online ? api('/api/commands', {action, params}).catch(() => {}) : Promise.resolve();
  const touches = new Map();   // pointerId -> {x, y, t}
  let gesture = null;          // {start, moved, right, multi, hold}
  let queue = [], remX = 0, remY = 0, moveBusy = false, rafId = 0, rafTimer = 0, scrollAcc = 0, scrollBusy = false;

  function takeSteps() {
    let q = queue; queue = [];
    if (q.length > 20) {   // squeeze into at most 20 pairs by summing neighbours
      const per = Math.ceil(q.length / 20), out = [];
      for (let i = 0; i < q.length; i += per) {
        let x = 0, y = 0;
        for (const [a, b] of q.slice(i, i + per)) { x += a; y += b; }
        out.push([x, y]);
      }
      q = out;
    }
    const c = v => Math.max(-300, Math.min(300, v));
    return q.map(([x, y]) => [c(x), c(y)]).filter(([x, y]) => x || y);
  }
  async function flushMove() {
    cancelAnimationFrame(rafId); clearTimeout(rafTimer); rafId = 0; rafTimer = 0;
    if (moveBusy || !queue.length) return;
    const steps = takeSteps();
    if (!steps.length) return;
    moveBusy = true;
    await quiet('move', steps.length === 1 ? {dx: steps[0][0], dy: steps[0][1]} : {steps});
    moveBusy = false;
    if (queue.length) scheduleMove();
  }
  // rAF coalesces per frame; the timeout covers webviews that pause rAF.
  const scheduleMove = () => { if (!rafId && !moveBusy) { rafId = requestAnimationFrame(flushMove); rafTimer = setTimeout(flushMove, 40); } };
  async function flushScroll() {
    if (scrollBusy) return;
    scrollBusy = true;
    while (Math.abs(scrollAcc) >= 24) {
      const down = scrollAcc < 0;     // finger up = page down
      scrollAcc += down ? 24 : -24;
      await quiet(down ? 'scrolldown' : 'scrollup', {});
    }
    scrollBusy = false;
  }
  // 1.5x for slow movement up to 3x for fast flicks (speed in px/ms).
  function gain(dx, dy, dt) {
    const v = Math.hypot(dx, dy) / Math.max(4, dt);
    return 1.5 + Math.min(1, Math.max(0, (v - 0.2) / 1.6)) * 1.5;
  }
  pad.addEventListener('contextmenu', e => e.preventDefault());
  pad.addEventListener('pointerdown', e => {
    if (!online) return;
    e.preventDefault(); try { pad.setPointerCapture(e.pointerId); } catch (x) {}
    touches.set(e.pointerId, {x: e.clientX, y: e.clientY, t: e.timeStamp});
    if (!gesture) {
      gesture = {sx: e.clientX, sy: e.clientY, moved: false, right: false, multi: false};
      // TV browser: the pad's right edge scrolls with one finger, so the phone works one-handed
      const box = pad.getBoundingClientRect();
      gesture.strip = Boolean(state && state.tv_browser) && e.clientX > box.right - 56;
      if (gesture.strip) return;
      gesture.hold = setTimeout(() => {
        if (gesture && !gesture.moved && !gesture.multi) { gesture.right = true; haptic('long'); quiet('rightclick', {}); }
      }, 550);
    } else {
      gesture.multi = true; gesture.strip = false; clearTimeout(gesture.hold);
      queue = []; remX = remY = 0;
    }
  });
  pad.addEventListener('pointermove', e => {
    const t = touches.get(e.pointerId);
    if (!t || !gesture) return;
    const dx = e.clientX - t.x, dy = e.clientY - t.y, dt = e.timeStamp - t.t;
    t.x = e.clientX; t.y = e.clientY; t.t = e.timeStamp;
    if (gesture.strip) {
      gesture.moved = true;
      scrollAcc += dy;
      flushScroll();
      return;
    }
    if (gesture.multi) {
      if (touches.size >= 2) scrollAcc += dy / touches.size;
      flushScroll();
      return;
    }
    if (!gesture.moved) {
      if (Math.abs(e.clientX - gesture.sx) + Math.abs(e.clientY - gesture.sy) <= 7) return;
      gesture.moved = true; clearTimeout(gesture.hold);
    }
    if (!dx && !dy) return;
    const g = gain(dx, dy, dt);
    remX += dx * g; remY += dy * g;
    const ix = Math.trunc(remX), iy = Math.trunc(remY);
    if (!ix && !iy) return;
    remX -= ix; remY -= iy;
    queue.push([ix, iy]);
    scheduleMove();
  });
  function endTouch(e, cancelled) {
    if (!touches.delete(e.pointerId) || !gesture) return;
    if (touches.size) return;
    clearTimeout(gesture.hold);
    if (!cancelled && !gesture.moved && !gesture.right && !gesture.multi && !gesture.strip) { quiet('click', {}); }
    gesture = null; scrollAcc = 0; remX = remY = 0;
  }
  pad.addEventListener('pointerup', e => endTouch(e, false));
  pad.addEventListener('pointercancel', e => endTouch(e, true));
  pad.addEventListener('wheel', e => {e.preventDefault(); quiet(e.deltaY > 0 ? 'scrolldown' : 'scrollup', {});}, {passive: false});

  // ---- Snake swipe pad: instant directional swipes on both mobile app WebView and web remote ----
  const swipepad = $('swipepad');
  const SWIPE_THRESHOLD = 24;
  let swipeState = null, flashTimers = {};
  function flashDir(dir) {
    const elDir = swipepad.querySelector('.sp-' + dir);
    if (!elDir) return;
    elDir.classList.add('lit');
    clearTimeout(flashTimers[dir]);
    flashTimers[dir] = setTimeout(() => elDir.classList.remove('lit'), 180);
  }
  swipepad.addEventListener('contextmenu', e => e.preventDefault());
  swipepad.addEventListener('pointerdown', e => {
    if (!online || swipeState) return;
    e.preventDefault();
    try { swipepad.setPointerCapture(e.pointerId); } catch (x) {}
    swipeState = {id: e.pointerId, x: e.clientX, y: e.clientY, swiped: false, moved: false};
  });
  swipepad.addEventListener('pointermove', e => {
    if (!swipeState || e.pointerId !== swipeState.id) return;
    e.preventDefault();
    const dx = e.clientX - swipeState.x, dy = e.clientY - swipeState.y;
    if (Math.hypot(dx, dy) > 10) swipeState.moved = true;
    if (Math.abs(dx) < SWIPE_THRESHOLD && Math.abs(dy) < SWIPE_THRESHOLD) return;
    const dir = Math.abs(dx) >= Math.abs(dy) ? (dx > 0 ? 'right' : 'left') : (dy > 0 ? 'down' : 'up');
    swipeState.x = e.clientX;
    swipeState.y = e.clientY;
    swipeState.swiped = true;
    haptic('press');
    flashDir(dir);
    fire(dir, {});
  });
  function endSwipe(e, cancelled) {
    if (!swipeState || e.pointerId !== swipeState.id) return;
    const wasTap = !cancelled && !swipeState.swiped && !swipeState.moved;
    swipeState = null;
    if (wasTap) {
      haptic('press');
      fire('ok', {});
    }
  }
  swipepad.addEventListener('pointerup', e => endSwipe(e, false));
  swipepad.addEventListener('pointercancel', e => endSwipe(e, true));

  $('pair-form').onsubmit = async e => {
    e.preventDefault();
    try {
      await api('/api/pair', {code: $('code').value});
      $('pair-error').textContent = '';
      refresh();
    } catch (err) { $('pair-error').textContent = err.message; }
  };

  $('pair-show').onclick = () => askTvForCode(true);

  async function checkAutoPair() {
    try {
      const params = new URLSearchParams(window.location.search);
      const code = params.get('pair') || params.get('code');
      if (code && /^[0-9]{6}$/.test(code)) {
        $('code').value = code;
        await api('/api/pair', {code});
        $('pair-error').textContent = '';
        urlCode = false;
        window.history.replaceState({}, '', window.location.pathname);
        refresh();
      }
    } catch (err) {
      $('pair-error').textContent = err.message;
      if (urlCode) {   // a stale code (an old QR, or the address from browser history): drop it, ask for the current one
        urlCode = false;
        $('code').value = '';
        const params = new URLSearchParams(window.location.search);
        params.delete('pair'); params.delete('code');
        const rest = params.toString();
        window.history.replaceState({}, '', window.location.pathname + (rest ? '?' + rest : ''));
        askTvForCode(false);
      }
    }
  }

  // ---- Tabs: Remote / Movies / Series / Search ----
  let tab = 'remote', titleToken = 0, findFocused = false, catalogKeyboard = null;
  try { const t = sessionStorage.getItem('tab'); if (['remote', 'movie', 'series', 'search', 'settings'].includes(t)) tab = t; } catch (e) {}
  const loaded = {movie: false, series: false}, busy = {};
  let continueItems = null;

  function updateTabbar() {
    tabbar.hidden = !pair.hidden || !sheet.hidden || findFocused;
  }
  function applyTab() {
    const settingsWasHidden = $('tab-settings').hidden;
    remote.hidden = tab !== 'remote';
    browser.hidden = tab === 'remote';
    for (const id of ['movie', 'series', 'search', 'settings']) $('tab-' + id).hidden = tab !== id;
    tabbar.querySelectorAll('button').forEach(b => b.classList.toggle('on', b.dataset.tab === tab));
    updateTabbar();
    if ((tab === 'movie' || tab === 'series') && online && !loaded[tab]) loadTab(tab);
    if (tab === 'search' && online && !twitchLoaded) loadTwitch();
    if (tab === 'settings' && online) {
      loadSettings();
      if (!shortcutsLoaded) loadShortcuts();
      if (settingsWasHidden) requestAnimationFrame(() => document.querySelector('#settings-tabs [aria-selected=true]')?.scrollIntoView({block: 'nearest', inline: 'nearest'}));
    } else stopTrialPoll();
  }
  function showTab(name) {
    if (name === tab) { applyTab(); return; }
    keyboard.close();
    tab = name;
    if ((name === 'movie' || name === 'series') && online && loaded[name]) refreshContinue();
    try { sessionStorage.setItem('tab', name); } catch (e) {}
    applyTab();
    window.scrollTo(0, 0);
  }
  // A tap on Movies/Series also puts the matching screen on the TV (fire-and-forget; the server ignores it while something is playing).
  const tvScreen = {movie: 'movies', series: 'series'};
  tabbar.querySelectorAll('button').forEach(b => b.onclick = () => {
    const changed = b.dataset.tab !== tab;
    showTab(b.dataset.tab);
    if (b.dataset.tab === 'search') {
      $('find-input').focus();   // the tap opens the phone keyboard; polling never steals focus
      if (state?.app !== 'youtube') {   // on YouTube nothing is pressed there: results offer "Search YouTube"
        catalogKeyboard = {app:'home', deadline:Date.now()+5000};
        send('open_search').catch(() => $('find-input').blur());
      }
    }
    if (changed && tvScreen[b.dataset.tab]) {
      try { Promise.resolve(send('show', {screen: tvScreen[b.dataset.tab]})).catch(() => {}); } catch (e) {}
    }
  });


  // ---- Settings tab: display modes (with a keep-or-revert trial) and the YouTube auto-close ----
  let setState = null, trialTimer = null, setBusy = false, settingsAsked = false;
  const rateText = r => (Math.round(r * 100) / 100) + ' Hz';
  const sizeText = m => m.replace('x', ' × ');
  const wideEnough = m => (parseInt(m, 10) || 0) >= 640;
  function stopTrialPoll() { clearInterval(trialTimer); trialTimer = null; }
  async function loadSettings() {
    try {
      setState = await api('/api/settings');
      $('set-error').textContent = setState.display_error || '';
      renderSettings();
      if (settingsCategory === 'network') loadNetwork();     // opening Settings on the Network page: read it afresh
    } catch (err) { $('set-error').textContent = err.message; }
  }
  function renderSettings() {
    renderTorboxRow('set-torbox-row', setState.torbox);
    const t = setState.trial || {active: false};
    $('trial').hidden = !t.active;
    if (t.active) {
      $('trial-mode').textContent = sizeText(t.mode) + ' · ' + rateText(t.rate);
      $('trial-sec').textContent = Math.max(0, Math.ceil(t.remaining));
      if (!trialTimer) trialTimer = setInterval(pollTrial, 1000);
    } else stopTrialPoll();
    const box = $('set-display');
    if (changed(box, setState.outputs, setState.display_error)) {
      box.replaceChildren();
      const outs = (setState.outputs || []).filter(o => o.connected);
      if (!outs.length) box.append(el('p', 'note', setState.display_error || 'No connected screen found'));
      for (const o of outs) {
        const cur = o.current, card = section(box, o.name);
        const now = el('div', 'row static');
        now.append(rowText('Now showing'), el('span', 'rv', cur ? `${sizeText(cur.mode)} · ${rateText(cur.rate)}` : 'Screen is off'));
        card.append(now);
        const modes = (o.modes || []).filter(m => wideEnough(m.mode) && !/i$/.test(m.mode));
        const res = el('div', 'chips pad-chips');
        for (const m of modes) {
          const b = el('button', '', sizeText(m.mode) + (o.preferred && o.preferred.mode === m.mode ? ' · Recommended' : '')); b.type = 'button';
          if (cur && cur.mode === m.mode) b.classList.add('cur', 'on');
          const t0 = (cur && cur.mode === m.mode && m.rates.includes(cur.rate)) ? cur.rate : m.rates[0];
          b.onclick = () => startTrial(o.name, m.mode, t0);
          res.append(b);
        }
        card.append(el('div', 'lbl', 'Resolution'), res);
        const curMode = cur && modes.find(m => m.mode === cur.mode);
        if (curMode && curMode.rates.length > 1) {
          const rates = el('div', 'chips pad-chips');
          for (const r of curMode.rates) {
            const b = el('button', '', rateText(r)); b.type = 'button';
            if (cur.rate === r) b.classList.add('cur', 'on');
            b.onclick = () => startTrial(o.name, curMode.mode, r);
            rates.append(b);
          }
          card.append(el('div', 'lbl', 'Refresh rate'), rates);
        }
      }
    }
    if ((setState.values || {}).node_shape && setState.values.node_shape !== nodeShape) { applyShape(setState.values.node_shape); return; }
    skyFromSettings();
    renderBackground();
    renderFields();
    renderHomeShortcuts();
    for (const [key, , , , , network] of setState.fields || []) {
      const control = $("setting-" + key);
      if (network && control) control.disabled = !online || setState.values.style === "bubbles";
    }
    const min = setState.youtube_close_after_paused_min || 0;
    document.querySelectorAll('#yt-close button').forEach(b => b.classList.toggle('on', Number(b.dataset.min) === min));
  }
  // Wallpaper modes: a tile per mode (tap = use it), then the pictures of the mode being looked at (bgView).
  let bgView = '';
  const bgModes = () => ((setState && setState.background && setState.background.modes) || []);
  function modeCover(m) {
    return m && m.cover ? '/api/bg/thumb/' + m.id + '/' + encodeURIComponent(m.cover) : '';
  }
  function skyFromSettings() {
    const bg = setState && setState.background;
    if (bg) setSkyPhoto(modeCover(bgModes().find(m => m.id === bg.source)));
  }
  function renderBackground() {
    const bg = setState.background || {source: 'photos', wanted: 'photos', modes: [], removed: []};
    const modes = bg.modes || [];
    if (!modes.some(m => m.id === bgView)) bgView = bg.source;
    const view = modes.find(m => m.id === bgView);
    const tiles = $('bg-source');
    if (changed(tiles, modes.map(m => [m.id, m.name, m.count, m.cover]), bg.source)) {
      tiles.replaceChildren();
      for (const m of modes) {
        const b = el('button', 'ptile'); b.type = 'button';
        const on = m.id === bg.source;
        b.classList.toggle('on', on); b.setAttribute('aria-pressed', String(on));
        const cover = modeCover(m);
        if (cover) b.style.backgroundImage = `url("${cover}")`;
        const text = el('span', 'pt-text');
        text.append(el('b', '', m.name), el('small', '', m.kind === 'feed' ? m.desc : m.count ? m.count + ' picture' + (m.count === 1 ? '' : 's') : 'No pictures yet'));
        b.append(text, el('i', 'hcheck'));
        b.onclick = () => {
          bgView = m.id;
          if (m.kind === 'library' && !m.count) { $('bg-note').textContent = 'Add pictures to ' + m.name + ', then tap it to use it.'; renderBackground(); return; }
          $('bg-note').textContent = '';
          settingsCall('background_set', {source: m.id});
        };
        tiles.append(b);
      }
      const add = el('button', 'ptile ptile-new'); add.type = 'button';
      const text = el('span', 'pt-text'); text.append(el('b', '', 'New mode'), el('small', '', 'Your own collection'));
      add.append(el('i', 'mk plus'), text);
      add.onclick = () => nameSheet('New mode', '', name => settingsCall('bg_mode_create', {name}).then(r => { if (r && r.created) { bgView = r.created; renderBackground(); } }));
      tiles.append(add);
    }
    const restore = $('bg-restore');
    restore.hidden = !(bg.removed || []).length;
    restore.querySelector('small').textContent = (bg.removed || []).join(', ');
    if (!view) return;
    const feed = view.kind === 'feed';
    const pics = view.pictures || [];
    const active = pics.filter(r => r.on).length;
    $('bg-mode-name').textContent = view.name;
    $('bg-count').textContent = feed ? `${pics.length} photo${pics.length === 1 ? '' : 's'}, ${active} shown` : pics.length ? `${active} of ${pics.length} on` : 'empty';
    $('bg-mode-remove').hidden = view.id === 'photos';
    $('bg-mode-remove').textContent = view.builtin ? 'Remove mode' : 'Delete mode';
    $('bg-add').hidden = feed;
    $('bg-add-label').textContent = 'Add pictures to ' + view.name;
    $('bg-mode-hint').textContent = feed ? 'New photos arrive every day. Tap one to hide it; ⋯ saves it into one of your modes to keep.' :
      'Tap a picture to pause or include it.';
    const list = $('bg-list');
    if (changed(list, view.id, pics)) {
      list.replaceChildren();
      for (const r of pics) {
        const b = el('button', 'bgitem'); b.type = 'button';
        b.classList.toggle('on', r.on);
        b.setAttribute('role', 'switch'); b.setAttribute('aria-checked', String(r.on));
        const i = el('img'); i.alt = ''; i.loading = 'lazy'; i.src = '/api/bg/thumb/' + view.id + '/' + encodeURIComponent(r.id);
        b.append(i, el('i', 'hcheck'), el('span', '', r.name), el('small', '', r.width ? r.width + ' × ' + r.height : (r.credit || '')));
        b.onclick = () => settingsCall('bg_toggle', {mode: view.id, id: r.id, enabled: !r.on});
        const d = el('button', 'bgdel', '⋯'); d.type = 'button';
        d.setAttribute('aria-label', 'Options for ' + r.name);
        d.onclick = ev => { ev.stopPropagation(); pictureSheet(view, r); };
        const item = el('div', 'bgentry'); item.append(b, d); list.append(item);
      }
    }
    $('bg-fallback').textContent = bg.wanted !== bg.source ? 'The chosen mode has no pictures, so Focus is showing.' : '';
  }
  // A small sheet of buttons (and optionally a name field) for modes and pictures.
  function bgSheet(title, build) {
    sheetName = 'bg'; sheet.hidden = false; updateTabbar();
    $('sheet-title').textContent = title;
    const content = $('sheet-content');
    delete content.dataset.sig;
    content.replaceChildren();
    build(content);
  }
  function sheetButton(text, fn, cls) {
    const b = el('button', cls || '', text); b.type = 'button'; b.onclick = fn; return b;
  }
  function nameSheet(title, value, save) {
    bgSheet(title, content => {
      const form = el('form'); form.autocomplete = 'off';
      const input = el('input'); input.type = 'text'; input.maxLength = 60; input.value = value; input.dir = 'auto';
      input.setAttribute('aria-label', 'Name'); input.enterKeyHint = 'done';
      const row = el('div', 'sheet-row'); row.append(sheetButton('Save', null, 'primary')); row.firstChild.type = 'submit';
      form.append(input, row);
      form.onsubmit = ev => { ev.preventDefault(); const name = input.value.trim(); if (!name) return; closeSheet(); save(name); };
      content.append(form);
      setTimeout(() => { input.focus(); input.select(); }, 50);
    });
  }
  function pictureSheet(mode, r) {
    const feed = mode.kind === 'feed';
    const targets = bgModes().filter(m => m.kind === 'library' && m.id !== mode.id);
    bgSheet(r.name, content => {
      if (r.credit) content.append(el('p', 'meta', r.credit));
      const rows = el('div', 'bgsheet');
      rows.append(sheetButton(feed ? (r.on ? 'Hide this photo' : 'Show this photo') : (r.on ? 'Pause in rotation' : 'Include in rotation'),
        () => { closeSheet(); settingsCall('bg_toggle', {mode: mode.id, id: r.id, enabled: !r.on}); }));
      if (!feed) rows.append(sheetButton('Rename…', () => nameSheet('Rename picture', r.name, name => settingsCall('bg_rename', {mode: mode.id, id: r.id, name}))));
      if (targets.length) {
        rows.append(el('h3', '', feed ? 'Save to' : 'Copy to'));
        for (const t of targets) rows.append(sheetButton(t.name, () => { closeSheet(); settingsCall('bg_copy', {mode: mode.id, id: r.id, to: t.id}).then(res => {
          if (res && res.copied) $('bg-note').textContent = res.copied.status === 'kept' ? t.name + ' already has it.' : 'Saved to ' + t.name + '.';
        }); }));
      }
      if (!feed) rows.append(sheetButton('Remove picture', () => { if (confirm('Remove "' + r.name + '"?')) { closeSheet(); settingsCall('bg_remove', {mode: mode.id, id: r.id}); } }, 'danger'));
      content.append(rows);
    });
  }
  $('bg-mode-rename').onclick = () => {
    const m = bgModes().find(x => x.id === bgView);
    if (m) nameSheet('Rename ' + m.name, m.name, name => settingsCall('bg_mode_rename', {mode: m.id, name}));
  };
  $('bg-mode-remove').onclick = () => {
    const m = bgModes().find(x => x.id === bgView);
    if (!m) return;
    const ask = m.builtin ? `Remove ${m.name}? "Restore built-in modes" brings it back.` : `Delete ${m.name} and its ${m.count} picture${m.count === 1 ? '' : 's'}? This can't be undone.`;
    if (confirm(ask)) settingsCall('bg_mode_delete', {mode: m.id});
  };
  $('bg-restore').onclick = () => settingsCall('bg_modes_restore', {});
  $('bg-add').onclick = () => $('bg-file').click();
  $('bg-file').onchange = async ev => {
    const files = Array.from(ev.target.files); ev.target.value = '';
    const mode = bgView;
    if (!files.length || setBusy) return;
    setBusy = true;
    const said = {added: 0, replaced: 0, kept: 0};
    let failed = '';
    for (const [n, f] of files.entries()) {
      $('bg-note').textContent = `Sending ${f.name}` + (files.length > 1 ? ` (${n + 1} of ${files.length})…` : '…');
      try {
        const r = await fetch('/api/bg/upload?mode=' + encodeURIComponent(mode) + '&name=' + encodeURIComponent(f.name), {method: 'POST', credentials: 'same-origin', body: f});
        const res = await r.json();
        if (!r.ok) throw new Error(res.error || 'The TV did not accept that picture');
        said[res.result.status] = (said[res.result.status] || 0) + 1;
      } catch (err) { failed = f.name + ': ' + err.message; }
    }
    const parts = [];
    if (said.added) parts.push(said.added + ' added');
    if (said.replaced) parts.push(said.replaced + ' replaced with a sharper copy');
    if (said.kept) parts.push(said.kept + ' already there');
    $('bg-note').textContent = parts.length ? parts.join(', ') + '.' : '';
    $('set-error').textContent = failed;
    setBusy = false;
    await loadSettings();
  };
  async function settingsCall(action, params) {
    if (setBusy) return;
    setBusy = true;
    let result;
    try {
      result = ((await send(action, params)) || {}).result;
      $('set-error').textContent = '';
    } catch (err) { $('set-error').textContent = err.message; }
    setBusy = false;
    await loadSettings();
    return result;
  }
  function startTrial(output, mode, rate) {
    const t = setState && setState.trial;
    if (t && t.active && t.mode === mode && t.rate === rate) return;
    settingsCall('display_trial', {output, mode, rate});
  }
  async function pollTrial() {
    if (tab !== 'settings') { stopTrialPoll(); return; }
    try {
      const s = await api('/api/settings');
      setState = s; renderSettings();
    } catch (err) { /* keep counting; the TV reverts on its own */ }
  }
  $('trial-keep').onclick = () => { settingsCall('display_keep'); };
  $('trial-revert').onclick = () => { settingsCall('display_revert'); };
  document.querySelectorAll('#yt-close button').forEach(b => b.onclick = () => {
    settingsCall('youtube_close', {minutes: Number(b.dataset.min)});
  });

  $('settings-open').onclick = () => showTab('settings');
  const categories = ['Appearance', 'Ambient', 'Display', 'Playback', 'Network', 'Connections', 'System'];
  let settingsCategory = 'appearance';
  try { const saved = sessionStorage.getItem('settings-category'); if (categories.some(c => c.toLowerCase() === saved)) settingsCategory = saved; } catch (e) {}
  function selectCategory(id, focus = false) {
    settingsCategory = id;
    try { sessionStorage.setItem('settings-category', id); } catch (e) {}
    categories.forEach(c => {
      const key = c.toLowerCase(), b = $('category-' + key), active = key === id;
      b.setAttribute('aria-selected', String(active)); b.tabIndex = active ? 0 : -1;
      $('settings-' + key).hidden = !active;
      if (active) { if (focus) b.focus(); b.scrollIntoView({block: 'nearest', inline: 'nearest'}); }
    });
    $('settings-sub').textContent = CATEGORY_SUB[id] || '';
    if (id === 'network') setTimeout(loadNetwork, 0);       // after this script has run: `net` is declared further down
  }
  // The TV's subtitles and glyphs for each category, so both screens say the same thing.
  const CATEGORY_SUB = {appearance: 'Make it yours. Shape the look and choose a lighter experience.',
    ambient: 'Set the mood for the moments between watching.', display: 'A comfortable picture, matched to your screen.',
    playback: 'Your languages, quality and watching preferences.', network: 'Wi-Fi and Bluetooth: get the TV and your devices connected.', connections: 'Keep your phone and streaming services close.',
    system: 'Everything you need to keep your TV running smoothly.'};
  const CATEGORY_GLYPH = {
    appearance: '<circle cx="12" cy="12" r="7"/><path d="M12 5a7 7 0 0 1 0 14z" fill="currentColor" stroke="none"/>',
    ambient: '<path d="M16.5 15.8A6.6 6.6 0 0 1 9.2 6a6.6 6.6 0 1 0 7.3 9.8z"/>',
    display: '<rect x="4" y="5.5" width="16" height="10.5" rx="1.5"/><path d="M9.5 19.5h5M12 16v3.5"/>',
    playback: '<circle cx="12" cy="12" r="7.5"/><path d="M10.3 9v6l5-3z"/>',
    network: '<path d="M4.6 10.4a10.5 10.5 0 0 1 14.8 0M7.4 13.3a6.5 6.5 0 0 1 9.2 0M10.1 16.1a2.7 2.7 0 0 1 3.8 0"/><circle cx="12" cy="18.7" r=".9" fill="currentColor" stroke="none"/>',
    connections: '<rect x="5" y="5" width="7" height="14" rx="1.6"/><path d="M15.5 9.5a3.5 3.5 0 0 1 0 5M18 7.5a6.5 6.5 0 0 1 0 9"/>',
    system: '<circle cx="12" cy="12" r="2.6"/><path d="M12 4.5v2.2M12 17.3v2.2M4.5 12h2.2M17.3 12h2.2M6.7 6.7l1.6 1.6M15.7 15.7l1.6 1.6M6.7 17.3l1.6-1.6M15.7 8.3l1.6-1.6"/>'};
  categories.forEach((c, i) => {
    const b = document.createElement('button'); b.type = 'button'; b.id = 'category-' + c.toLowerCase();
    b.innerHTML = `<span class="badge" aria-hidden="true"><svg viewBox="0 0 24 24">${CATEGORY_GLYPH[c.toLowerCase()]}</svg></span><span>${c}</span>`;
    paintBadge(b);
    b.setAttribute('role', 'tab'); b.setAttribute('aria-controls', 'settings-' + c.toLowerCase());
    b.onclick = () => selectCategory(c.toLowerCase());
    b.onkeydown = e => {
      const next = e.key === 'ArrowRight' ? (i + 1) % 6 : e.key === 'ArrowLeft' ? (i + 5) % 6 : e.key === 'Home' ? 0 : e.key === 'End' ? 5 : null;
      if (next !== null) { e.preventDefault(); selectCategory(categories[next].toLowerCase(), true); }
    };
    $('settings-tabs').append(b);
  });
  selectCategory(settingsCategory);
  const settingLabel = v => ({network: 'Network', bubbles: 'Bubbles', rounded: 'Rounded', chamfer: 'Chamfer', hexagon: 'Hexagon', octagon: 'Octagon', glass: 'Glass', light: 'Light', photo: 'Photo outlines', 'photo+animals': 'Photo outlines and animals', off: 'Off', auto: 'Auto', on: 'On'}[v] || String(v));
  function orderPicker(key, title, value, languages, save) {
    let ordered = [...value];
    sheetName = 'setting'; sheet.hidden = false; updateTabbar();
    $('sheet-title').textContent = title;
    const content = $('sheet-content');
    const draw = () => {
      content.replaceChildren();
      const hint = document.createElement('p'); hint.textContent = 'First item is preferred.'; content.append(hint);
      ordered.forEach((v, i) => {
        const row = document.createElement('div'); row.className = 'order-row';
        const label = document.createElement('span'); label.textContent = LANG[v] || v; row.append(label);
        for (const [text, delta] of [['Move up', -1], ['Move down', 1]]) {
          const b = document.createElement('button'); b.type = 'button'; b.textContent = delta < 0 ? '↑' : '↓'; b.setAttribute('aria-label', text + ' ' + (LANG[v] || v));
          b.disabled = i + delta < 0 || i + delta >= ordered.length;
          b.onclick = () => { [ordered[i], ordered[i + delta]] = [ordered[i + delta], ordered[i]]; draw(); content.querySelectorAll('.order-row')[i + delta].querySelector('button:not(:disabled)')?.focus(); }; row.append(b);
        }
        if (languages) { const remove = document.createElement('button'); remove.type = 'button'; remove.textContent = 'Remove'; remove.setAttribute('aria-label', 'Remove ' + (LANG[v] || v)); remove.disabled = ordered.length === 1; remove.onclick = () => { ordered.splice(i, 1); draw(); }; row.append(remove); }
        content.append(row);
      });
      if (languages) {
        const label = document.createElement('label'); label.textContent = 'Add language'; label.htmlFor = 'add-language';
        const select = document.createElement('select'); select.id = 'add-language'; select.className = 'language-select';
        const available = LANGUAGE_OPTIONS.filter(({name}) => !ordered.some(code => (LANG[code] || code) === name));
        for (const {name, code} of available) { const option = document.createElement('option'); option.value = code; option.textContent = name; select.append(option); }
        const add = document.createElement('button'); add.type = 'button'; add.textContent = 'Add'; add.disabled = !available.length || ordered.length >= 40;
        add.onclick = () => { ordered.push(select.value); draw(); };
        content.append(label, select, add);
      }
      const done = document.createElement('button'); done.type = 'button'; done.textContent = 'Save order'; done.onclick = () => { closeSheet(); save(ordered); }; content.append(done);
    };
    draw(); content.querySelector('button:not(:disabled)')?.focus();
  }

  // Section labels as on the TV: a heading starts at its first key.
  const HEADINGS = {transparency: 'Surfaces & motion', style: 'Home screen', interval: 'Timing', visualizer: 'While idle',
    sub_default: 'Languages & quality', autoplay_next: 'Episodes'};
  const WIDGET_NAMES = {clock: 'Clock', weather: 'Weather', pairing: 'Pairing', continue: 'Continue watching', apps: 'Apps'};
  function switchRow(title, sub, on, fn) {
    const b = el('button', 'row'); b.type = 'button'; b.setAttribute('role', 'switch'); b.setAttribute('aria-checked', String(on));
    const v = el('span', 'rv', on ? 'On' : 'Off');
    b.append(rowText(title, sub), v, el('i', 'htog'));
    // The toggle answers the finger at once; the reload after the save confirms it.
    b.onclick = () => { const now = b.getAttribute('aria-checked') !== 'true'; b.setAttribute('aria-checked', String(now)); v.textContent = now ? 'On' : 'Off'; fn(now); };
    return b;
  }
  function renderFields() {
    for (const category of ['appearance', 'ambient', 'playback']) {
      const container = $('fields-' + category);
      // Keep a half-typed value intact during the display countdown poll.
      const active = document.activeElement;
      if (container.contains(active) && active.matches('input, select')) continue;
      if (!changed(container, setState.fields, setState.values)) continue;
      container.replaceChildren();
      let card = null;
      for (const [key, group, title, kind, options, network] of setState.fields || []) {
        if (group.toLowerCase() !== category) continue;
        if (!card || HEADINGS[key]) card = section(container, HEADINGS[key] || 'General');
        const value = setState.values[key];
        const save = value => settingsCall('setting_set', {key, value});
        const parked = network && setState.values.style === 'bubbles';
        const sub = parked ? 'Available with the Network layout. Your choice is kept.' : '';
        let row, control;
        if (kind === 'bool') {
          row = control = switchRow(title, sub, !!value, save);
        } else if (kind === 'choice') {
          row = el('label', 'row');
          control = el('select');
          for (const v of options) { const o = el('option', '', settingLabel(v)); o.value = v; control.append(o); }
          control.value = value; control.onchange = () => save(control.value);
          control.setAttribute('aria-label', title);
          row.append(rowText(title, sub), el('span', 'rv', settingLabel(value)), el('i', 'chev'), control);
        } else if (kind === 'language') {
          row = el('label', 'row'); control = el('select');
          if (!LANG[value]) { const o = el('option', '', value); o.value = value; control.append(o); }
          for (const {name, code} of LANGUAGE_OPTIONS) { const o = el('option', '', name); o.value = code; control.append(o); }
          control.value = (LANG[value] && LANGUAGE_OPTIONS.find(o => o.name === LANG[value]).code) || value;
          control.onchange = () => save(control.value); control.setAttribute('aria-label', title);
          row.append(rowText(title, sub), el('span', 'rv', LANG[value] || value), el('i', 'chev'), control);
        } else if (kind === 'order' || kind === 'languages') {
          row = control = actionRow(title, sub, () => orderPicker(key, title, value, kind === 'languages', save));
          row.insertBefore(el('span', 'rv', value.map(v => LANG[v] || v).join(' → ')), row.lastChild);
        } else if (kind === 'multi') {
          row = el('div', 'row static');
          row.append(rowText(title, sub), el('span', 'rv', `${value.filter(v => options.includes(v)).length} of ${options.length}`));
          card.append(row);
          control = el('div', 'multi');
          for (const v of options) {
            const on = value.includes(v);
            const b = switchRow(WIDGET_NAMES[v] || settingLabel(v), '', on, now => save(now ? [...value.filter(x => options.includes(x)), v] : value.filter(x => options.includes(x) && x !== v)));
            b.classList.add('sub'); b.setAttribute('aria-label', title + ': ' + v);
            card.append(b);
          }
          row = null;
        } else {
          row = el('label', 'row');
          control = el('input', 'rv'); control.type = kind === 'number' ? 'number' : 'text';
          control.value = Array.isArray(value) ? value.join(', ') : value;
          control.setAttribute('aria-label', title);
          if (kind === 'number') { control.min = options[0]; control.max = options[1]; control.step = key === 'still_watching_hours' ? '0.1' : '1'; control.inputMode = 'decimal'; }
          else { control.autocapitalize = 'off'; control.spellcheck = false; control.maxLength = 3; }
          control.enterKeyHint = 'done';
          // Saved when the value is committed (keyboard Done or leaving the field), like a TV row.
          control.onchange = () => { if (control.reportValidity()) save(kind === 'number' ? Number(control.value) : control.value.trim().toLowerCase()); };
          control.onkeydown = e => { if (e.key === 'Enter') control.blur(); };
          row.append(rowText(title, sub), control);
        }
        control.id = 'setting-' + key;
        if (parked) control.disabled = true;
        if (row) card.append(row);
      }
    }
    renderConnections();
    renderMusicCasting();
    renderSystem();
  }
  // Connections: the TV's glass QR card says "scan to connect"; here the same card shows the link it made.
  function renderConnections() {
    const access = $('phone-access');
    if (!changed(access, online, Boolean(state && state.old_link_active))) return;
    access.replaceChildren();
    const card = el('div', 'glass linkcard' + (online ? '' : ' offline'));
    const sig = el('div', 'sigline'), bars = el('span', 'sig');
    for (let i = 0; i < 4; i++) bars.append(el('i', online || i === 0 ? '' : 'dim'));
    sig.append(bars, el('span', '', online ? 'Nexus TV · paired' : 'Nexus TV · not reachable'));
    card.append(sig, el('h4', '', online ? 'This phone is connected' : 'Reconnecting…'),
      el('p', 'meta', 'Pair another phone with the QR code on TV Home.'));
    const rows = el('div', 'glass rows');
    for (const [title, sub, mode, question] of [['Disconnect other phones', 'Every phone except this one pairs again', 'other_phones', 'Disconnect every other paired phone?'],
      ['Disable legacy link', 'Phones on the old link must pair again', 'old_link', 'Disable the old remote link? Phones using it must pair again.']]) {
      const b = actionRow(title, sub, async () => { if (!confirm(question)) return; try { await api('/api/revoke', {mode}); refresh(); } catch (e) { message(e.message); } });
      b.disabled = mode === 'old_link' && state && !state.old_link_active;
      rows.append(b);
    }
    access.append(card, rows);
  }
  // ---- Network: the TV's Wi-Fi and Bluetooth, the same `wifi` and `bluetooth` actions as the TV's Settings -> Network.
  // Loaded when the page is opened (not on every settings poll); Bluetooth is re-read every 3 s while it searches.
  const net = {wifi: null, bluetooth: null, open: '', pass: '', note: '', timer: null};
  async function netCall(kind, params, busy) {
    if (busy) { net.note = busy; renderNetwork(); }
    try {
      const r = await send(kind, params), res = (r && r.result) || r || {};
      if (res[kind]) net[kind] = res[kind];
      if (params.cmd !== 'status') net.note = params.cmd === 'scan' && res.done ? '' : (res.message || '');
    } catch (e) { net.note = e.message; }
    renderNetwork();
    if (kind === 'bluetooth' && net.bluetooth && net.bluetooth.scanning && !net.timer)
      net.timer = setTimeout(() => { net.timer = null; if (!$('settings-network').hidden) netCall('bluetooth', {cmd: 'status'}); }, 3000);
  }
  function loadNetwork() { netCall('wifi', {cmd: 'status'}); netCall('bluetooth', {cmd: 'status'}); }
  function choiceRow(buttons) {
    const chips = el('div', 'chips seg');
    for (const [label, fn] of buttons) { const b = el('button', '', label); b.type = 'button'; b.onclick = fn; chips.append(b); }
    return chips;
  }
  const BT_KIND = {audio: 'Speaker or headphones', keyboard: 'Keyboard', mouse: 'Mouse', gamepad: 'Controller', phone: 'Phone', computer: 'Computer', tv: 'Screen', device: 'Device'};
  function renderNetwork() {
    const container = $('settings-network');
    if (!container) return;
    const typing = document.activeElement && document.activeElement.id === 'wifi-pass';
    container.replaceChildren();
    const wf = net.wifi, bt = net.bluetooth;
    const toggle = key => { net.open = net.open === key ? '' : key; net.pass = ''; renderNetwork(); };
    const wbox = section(container, 'Wi-Fi');
    if (!wf) wbox.append(el('p', 'hint', 'Looking…'));
    else if (!wf.available) wbox.append(el('p', 'hint', wf.ethernet ? 'The TV is on a wired network; it has no Wi-Fi card.' : 'No Wi-Fi card in the TV.'));
    else {
      wbox.append(switchRow('Wi-Fi', wf.enabled ? (wf.ssid || 'Not connected') : 'Off', !!wf.enabled, on => {
        if (!on && !wf.ethernet && !confirm('Turn the TV\'s Wi-Fi off? This phone reaches the TV over it; it can only be turned back on at the TV.')) { renderNetwork(); return; }
        netCall('wifi', {cmd: 'power', on}, on ? 'Turning Wi-Fi on…' : 'Turning Wi-Fi off…');
      }));
      for (const n of wf.enabled ? (wf.networks || []).slice(0, 14) : []) {
        const key = 'w:' + n.ssid, strength = n.signal >= 70 ? 'Strong' : n.signal >= 45 ? 'Good' : 'Weak';
        const sub = (n.active ? 'Connected' : n.saved ? 'Saved' : n.secure ? 'Needs a password' : 'Open network') + ' · ' + strength;
        const row = actionRow(n.ssid, sub, () => toggle(key), n.active ? 'on' : '');
        wbox.append(row);
        if (net.open !== key) continue;
        const join = password => {
          if (!confirm('Move the TV to "' + n.ssid + '"? This phone has to be on that Wi-Fi too to keep controlling it.')) return;
          net.open = ''; net.pass = '';
          netCall('wifi', {cmd: 'connect', ssid: n.ssid, password: password || ''}, 'Connecting the TV to ' + n.ssid + '…');
        };
        const forget = ['Forget', () => { if (confirm('Forget "' + n.ssid + '"?' + (n.active && !wf.ethernet ? ' The TV goes offline until it joins another network.' : ''))) { net.open = ''; netCall('wifi', {cmd: 'forget', ssid: n.ssid}, 'Forgetting ' + n.ssid + '…'); } }];
        if (n.active) wbox.append(choiceRow([forget]));
        else if (n.saved) wbox.append(choiceRow([['Connect', () => join('')], forget]));
        else if (!n.secure) wbox.append(choiceRow([['Connect', () => join('')]]));
        else {
          const form = el('form', 'keyrow'), input = el('input'), go = el('button', '', 'Join');
          input.id = 'wifi-pass'; input.type = 'text'; input.placeholder = 'Password for ' + n.ssid; input.value = net.pass;
          for (const a of ['autocomplete', 'autocapitalize', 'autocorrect']) input.setAttribute(a, 'off');
          input.spellcheck = false; input.oninput = () => { net.pass = input.value; };
          go.type = 'submit'; go.style.width = 'auto';
          form.onsubmit = e => { e.preventDefault(); if (input.value.length < 8) { net.note = 'Wi-Fi passwords have at least 8 characters.'; renderNetwork(); return; } join(input.value); };
          form.append(input, go); wbox.append(form);
          if (typing) input.focus();
        }
      }
      if (wf.enabled) wbox.append(actionRow('Look for networks', 'Search again for Wi-Fi near the TV', () => netCall('wifi', {cmd: 'scan'}, 'Looking for networks…')));
    }
    const bbox = section(container, 'Bluetooth');
    if (!bt) bbox.append(el('p', 'hint', 'Looking…'));
    else if (!bt.available) bbox.append(el('p', 'hint', 'No Bluetooth in the TV.'));
    else {
      const names = (bt.devices || []).filter(d => d.connected).map(d => d.name);
      bbox.append(switchRow('Bluetooth', bt.enabled ? (names.join(', ') || 'On') : 'Off', !!bt.enabled,
        on => netCall('bluetooth', {cmd: 'power', on}, on ? 'Turning Bluetooth on…' : 'Turning Bluetooth off…')));
      for (const d of bt.enabled ? (bt.devices || []).slice(0, 16) : []) {
        const key = 'b:' + d.address, known = d.paired || d.connected;
        const sub = (BT_KIND[d.kind] || 'Device') + ' · ' + (d.connected ? 'Connected' : d.paired ? 'Paired' : 'In range') + (d.battery != null ? ' · battery ' + d.battery + '%' : '');
        const act = (cmd, busy) => { net.open = ''; netCall('bluetooth', {cmd, address: d.address}, busy + ' ' + d.name + '…'); };
        bbox.append(actionRow(d.name, sub, () => known ? toggle(key) : act('connect', 'Pairing with'), d.connected ? 'on' : ''));
        if (net.open === key) bbox.append(choiceRow([d.connected ? ['Disconnect', () => act('disconnect', 'Disconnecting')] : ['Connect', () => act('connect', 'Connecting to')],
          ['Forget', () => { if (confirm('Forget "' + d.name + '"?')) act('forget', 'Forgetting'); }]]));
      }
      if (bt.enabled) bbox.append(actionRow(bt.scanning ? 'Looking for devices…' : 'Look for devices', 'Put the speaker, headphones, controller or keyboard in pairing mode',
        () => netCall('bluetooth', {cmd: 'scan'})));
    }
    if (net.note) { const out = el('p', 'hint', net.note); out.setAttribute('role', 'status'); container.append(out); }
  }
  function renderMusicCasting() {
    const container = $('settings-music-cast'), cast = setState && setState.music_cast_service;
    if (!changed(container, cast)) return;
    container.replaceChildren();
    if (!cast) return;
    const text = {running: 'Receiver is running', starting: 'Starting…', off: 'Off',
      missing: 'Missing ' + (cast.missing || []).join(', ')}[cast.state] || '';
    const box = section(container, 'Music casting');
    box.append(switchRow('Cast from YouTube Music', text, !!cast.enabled, on => settingsCall('music_cast_service', {cmd: on ? 'start' : 'stop'})),
      actionRow('Restart casting', 'When "Nexus TV" is missing from the cast menu', () => settingsCall('music_cast_service', {cmd: 'restart'})));
    if (cast.state !== 'running') return;
    // "Nexus TV" missing from the cast menu: link the YouTube app with a code instead, or see which step fails.
    const out = el('p', 'hint cast-out');
    out.style.whiteSpace = 'pre-line';
    const ask = async cmd => { const r = await send('music_cast_service', {cmd}); return (r && r.result) || r || {}; };
    const codeRow = actionRow('YouTube TV code', 'YouTube Music app → Settings → Watch on TV → Enter TV code', async () => {
      out.textContent = 'Asking YouTube for a code…';
      try {
        for (let i = 0; i < 9; i++) {
          const code = (await ask('pair_code')).pair_code || {};
          if (code.code) { out.textContent = 'TV code: ' + code.code + '\nEnter it in the YouTube or YouTube Music app: Settings → Watch on TV → Enter TV code.'; return; }
          if (code.error) { out.textContent = "YouTube didn't give a code: " + code.error; return; }
          await new Promise(r => setTimeout(r, 1500));
        }
        out.textContent = "YouTube didn't answer; check the TV's internet.";
      } catch (e) { out.textContent = e.message; }
    });
    const checkRow = actionRow('Check casting', 'Find out why "Nexus TV" is missing from the cast menu', async () => {
      out.textContent = 'Checking… open the cast menu in YouTube Music first, so the TV can tell whether it hears this phone.';
      try {
        const lines = (await ask('check')).check || [];
        out.textContent = lines.map(l => (l.ok === true ? '✓ ' : l.ok === false ? '✗ ' : '• ') + l.text).join('\n') || 'No answer from the TV.';
      } catch (e) { out.textContent = e.message; }
    });
    box.append(codeRow, checkRow, out);
  }
  // ---- iMac: live stats and stuck-app controls, polled only while this panel is on screen ----
  let systemTimer = null;
  const fmtBytes = b => b == null ? '—' : b >= 1e9 ? (b / 1e9).toFixed(1) + ' GB' : b >= 1e6 ? Math.round(b / 1e6) + ' MB' : Math.round(b / 1e3) + ' KB';
  const fmtRate = b => fmtBytes(b) + '/s';
  const fmtUptime = s => s == null ? '—' : s >= 86400 ? `${Math.floor(s / 86400)}d ${Math.floor(s % 86400 / 3600)}h` : `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m`;
  function gauge(label) {
    const g = el('div', 'gauge');
    g.innerHTML = '<svg viewBox="0 0 64 64" aria-hidden="true"><circle class="track" cx="32" cy="32" r="26"/><circle class="arc" cx="32" cy="32" r="26" pathLength="100"/></svg>';
    const arc = g.querySelector('.arc'), value = el('b', '', '—'), name = el('small', '', label), sub = el('span', 'gsub', '');
    g.append(value, name, sub);
    let dash = '';
    g.set = (pct, text, detail, hot) => {
      // Only a new value restarts the ring's transition.
      const d = `${Math.max(0, Math.min(100, pct || 0)).toFixed(1)} 100`;
      if (d !== dash) { dash = d; arc.style.strokeDasharray = d; }
      setText(value, text); setText(sub, detail || ''); g.classList.toggle('hot', Boolean(hot));
    };
    return g;
  }
  function setText(node, text) { if (node.textContent !== text) node.textContent = text; }
  // Keep `container`'s rows (after its first `keep` children) in step with `items`; rows are made only when the count changes.
  function syncRows(container, items, make, fill, keep = 0) {
    while (container.children.length - keep > items.length) container.lastElementChild.remove();
    while (container.children.length - keep < items.length) container.append(make());
    items.forEach((item, i) => fill(container.children[keep + i], item));
  }
  function factRow() { const r = el('div', 'fact'); r.append(el('span'), el('b')); return r; }
  function fillFact(r, [k, v]) { setText(r.firstChild, k); setText(r.lastChild, v); }
  function appRow() {
    const row = el('div', 'row static app-row');
    const title = el('span', 'rt'), sub = el('small');
    title.append(document.createTextNode(''), sub);
    const actions = el('span', 'app-actions');
    const restart = el('button', 'quiet'); restart.type = 'button';
    restart.onclick = () => { const a = row.app; a.running ? fire('app_restart', {app: a.key}) : fire('select', {app: a.key}); };
    const close = el('button', 'quiet danger', 'Close'); close.type = 'button';
    close.onclick = () => { const a = row.app; if (confirm(`Close ${a.title} on the iMac?`)) fire('app_close', {app: a.key}); };
    actions.append(restart, close); row.append(title, actions);
    return row;
  }
  function fillApp(row, a) {
    row.app = a;
    const [title, actions] = row.children, [restart, close] = actions.children;
    if (title.firstChild.nodeValue !== a.title) title.firstChild.nodeValue = a.title;
    setText(title.lastChild, a.running ? `Running · ${fmtBytes(a.memory)} · ${a.cpu}% CPU` : 'Not running');
    if (restart.hidden !== (a.key === 'player')) restart.hidden = a.key === 'player';
    setText(restart, a.running ? 'Restart' : 'Open');
    if (close.disabled !== (!online || !a.running)) close.disabled = !online || !a.running;
  }
  let imac = null;   // built once and kept; only its numbers change
  function renderImac(system) {
    if (!imac) {
      const card = el('div', 'glass rows imac');
      const gauges = el('div', 'gauges'); gauges.id = 'imac-gauges';
      const cpu = gauge('CPU'), ram = gauge('Memory'), heat = gauge('Heat');
      gauges.append(cpu, ram, heat); card.append(gauges);
      const facts = el('div', 'facts'); card.append(facts);
      const top = el('div', 'tops'); top.append(el('small', 'lbl', 'Busiest')); card.append(top);
      const apps = el('div', 'glass rows'); apps.id = 'imac-apps';
      const update = d => {
        const mem = d.memory || {}, memPct = mem.total ? 100 * mem.used / mem.total : 0;
        cpu.set(d.cpu, Math.round(d.cpu || 0) + '%', d.load ? `load ${d.load[0].toFixed(2)}` : '', d.cpu >= 90);
        ram.set(memPct, Math.round(memPct) + '%', `${fmtBytes(mem.used)} of ${fmtBytes(mem.total)}`, memPct >= 90);
        const t = d.temperature;
        heat.set(t == null ? 0 : (t - 30) / 70 * 100, t == null ? '—' : Math.round(t) + '°', d.gpu_temperature != null ? `GPU ${Math.round(d.gpu_temperature)}°` : 'CPU', t >= 80);
        const rows = [['Uptime', fmtUptime(d.uptime)],
          ['Disk', d.disk ? `${fmtBytes(d.disk.used)} of ${fmtBytes(d.disk.total)}` : '—'],
          ['Network', `↓ ${fmtRate(d.network && d.network.rx)} · ↑ ${fmtRate(d.network && d.network.tx)}`]];
        if (mem.swap_total) rows.push(['Swap', `${fmtBytes(mem.swap_used)} of ${fmtBytes(mem.swap_total)}`]);
        if (d.battery) rows.push(['Battery', `${d.battery.percent}%${d.battery.status ? ' · ' + d.battery.status : ''}`]);
        syncRows(facts, rows, factRow, fillFact);
        syncRows(top, (d.top_cpu || []).slice(0, 4).map(p => [p.name, `${p.cpu}% · ${fmtBytes(p.memory)}`]), factRow, fillFact, 1);
        syncRows(apps, d.apps || [], appRow, fillApp);
      };
      imac = {parts: [el('h3', '', 'iMac'), card, el('h3', '', 'Apps'), apps], card, update};
    }
    if (!imac.card.isConnected) system.prepend(...imac.parts);
    if (!systemTimer) { systemTimer = setInterval(systemTick, 2000); systemTick(); }
  }
  // One poll, only while Settings is open: stops when the panel leaves the page or the Settings tab, skips while hidden.
  async function systemTick() {
    const system = $('settings-system');
    if (!imac || !imac.card.isConnected || tab !== 'settings') { clearInterval(systemTimer); systemTimer = null; return; }
    if (system.hidden || document.hidden) return;
    try { imac.update(await api('/api/system')); } catch (e) { /* offline: keep the last numbers */ }
  }
  function renderSystem() {
    const system = $('settings-system');
    renderImac(system);
    if (!$('system-status')) {
      const updates = section(system, 'Software updates');
      const updateText = el('p', 'note'); updateText.id = 'update-status'; updateText.setAttribute('role', 'status');
      updates.append(updateText);
      const check = actionRow('Check for updates', 'Checks GitHub for a new TV version', () => fire('update_check'));
      check.id = 'update-check'; updates.append(check);
      const install = actionRow('Update now', 'Installs and restarts the TV app; playback stops', installUpdate);
      install.id = 'update-install'; updates.append(install);
      const feel = section(system, 'This phone');
      const sw = switchRow('Remote haptics', canVibrate ? 'One light tap as you press' : 'This browser cannot vibrate', haptics, on => {
        haptics = on;
        try { localStorage.setItem('remote-haptics', on ? 'on' : 'off'); } catch (e) {}
        haptic('press');
      });
      sw.id = 'haptics'; feel.append(sw);
      const fix = section(system, 'Maintenance');
      for (const [title, sub, action] of [['Restart current app', 'Closes and reopens what is on screen', 'restart_app'],
        ['Recover TV Home', 'Brings Home back to the front', 'recover'], ['Restart desktop session', 'Stops the current video', 'restart_session']]) {
        fix.append(actionRow(title, sub, () => { if (action === 'restart_session' && !confirm('Restart the TV desktop? This stops the current video.')) return; fire(action, action === 'restart_session' ? {confirm: true} : {}); }));
      }
      system.append(el('h3', '', 'Status'));
      const status = el('p', 'note'); status.id = 'system-status'; system.append(status);
    }
    const deg = v => (v == null ? '—' : Math.round(v) + '°C');
    setText($('system-status'), `${online ? 'Connected' : 'Offline'} · CPU ${deg(state && state.temperature)} · GPU ${deg(state && state.gpu_temperature)}`);
    renderUpdateStatus();
  }

  async function installUpdate() {
    if (updatePending) return;
    updatePending = true;
    renderUpdateStatus();
    try { await send('update_install'); }
    catch (err) { /* send displays the error */ }
    finally { updatePending = false; renderUpdateStatus(); }
  }
  $('update-notice').onclick = installUpdate;
  function renderUpdateStatus() {
    const u = (state && state.updates) || {};
    const busy = Boolean(u.busy || updatePending);
    const notice = $('update-notice');
    notice.hidden = !(u.available || updatePending || ['queued', 'updating', 'restarting'].includes(u.status));
    notice.disabled = !online || busy || !u.can_update;
    notice.textContent = busy ? (u.message || 'Starting update…') : 'TV update available · Update now';
    notice.title = 'Installs the update and restarts the TV app. Playback will stop.';
    if ($('update-status')) $('update-status').textContent = u.message || 'Waiting for the controller…';
    const off = (id, v) => { const b = $(id); if (b && b.disabled !== v) b.disabled = v; };
    off('update-check', !online || busy || !state?.updates);
    off('update-install', !online || busy || !u.can_update);
  }

  const data = r => (r && r.result) || {};
  function posterEl(item) {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'poster'; b.disabled = !online;
    const art = document.createElement('div'); art.className = 'art';
    if (item.poster) {
      const img = document.createElement('img');
      img.loading = 'lazy'; img.alt = ''; img.src = item.poster;
      img.onerror = () => { img.remove(); art.textContent = item.name || ''; };
      art.append(img);
    } else art.textContent = item.name || 'Untitled';
    const nm = document.createElement('div'); nm.className = 'nm';
    nm.textContent = item.name || '';
    b.append(art, nm);
    if (item.position > 0 && item.duration > 0) {
      const p = document.createElement('div'); p.className = 'prog';
      const i = document.createElement('i'); i.style.width = Math.min(100, item.position / item.duration * 100) + '%';
      p.append(i); b.append(p);
    }
    b.onclick = () => { openTitle(item); };
    return b;
  }
  function fill(el, list, append) {
    if (!append) el.replaceChildren();
    el.append(...list.map(posterEl));
  }

  let continueRequest = 0;
  async function refreshContinue() {
    const request = ++continueRequest;
    try {
      const list = data(await send('continue')).items || [];
      if (request !== continueRequest) return;
      continueItems = list;
      for (const type of ['movie', 'series']) {
        const pane = $(type === 'movie' ? 'tab-movie' : 'tab-series');
        const cont = list.filter(i => i.type === type);
        pane.querySelector('.cont').hidden = !cont.length;
        fill(pane.querySelector('.hrow'), cont, false);
      }
    } catch (e) { /* Keep the last known history if the request fails. */ }
  }

  // Movies / Series: rows like the TV's screen (Popular, then one per genre), each swiped sideways.
  // A row loads when it nears the screen and fetches its next page as it nears its own end.
  const railSeen = 'IntersectionObserver' in window ? new IntersectionObserver(entries => {
    for (const e of entries) if (e.isIntersecting) { railSeen.unobserve(e.target); loadRail(e.target); }
  }, {rootMargin: '300px 0px'}) : null;
  function makeRail(pane, type, title, genre) {
    const sec = document.createElement('section'); sec.className = 'rail';
    sec.dataset.type = type; if (genre) sec.dataset.genre = genre;
    sec.rail = {count: 0, done: false, busy: false};
    const h = document.createElement('h3'); h.textContent = title;
    const row = document.createElement('div'); row.className = 'hrow';
    for (let i = 0; i < 4; i++) {
      const g = document.createElement('div'); g.className = 'poster ghost';
      g.innerHTML = '<div class="art"></div><div class="nm">&nbsp;</div>'; row.append(g);
    }
    row.addEventListener('scroll', () => {
      if (row.scrollLeft + row.clientWidth * 2.5 >= row.scrollWidth) loadRail(sec, true);
    }, {passive: true});
    sec.append(h, row); pane.querySelector('.rails').append(sec);
    return sec;
  }
  async function loadRail(sec, more) {
    const st = sec.rail, row = sec.querySelector('.hrow');
    if (st.busy || st.done || (more && !st.count) || !online) return null;
    st.busy = true;
    let r = null;
    try {
      const params = {type: sec.dataset.type, skip: more ? st.count : 0};
      if (sec.dataset.genre) params.genre = sec.dataset.genre;
      r = data(await api('/api/commands', {action: 'browse', params}));
      const seen = new Set([...row.querySelectorAll('.poster:not(.ghost)')].map(p => p.dataset.id));
      const list = (r.items || []).filter(i => i.id && !seen.has(i.id));
      if (!more) row.replaceChildren();
      for (const item of list) { const p = posterEl(item); p.dataset.id = item.id; row.append(p); }
      st.count += (r.items || []).length;
      st.done = !(r.items || []).length;
      if (!more && !list.length) sec.hidden = true;
    } catch (e) {
      if (!more) { sec.hidden = true; st.failed = true; }
      r = null;
    }
    st.busy = false;
    return r;
  }

  async function loadTab(type) {
    if (busy[type] || loaded[type]) return;
    const pane = $(type === 'movie' ? 'tab-movie' : 'tab-series'), rails = pane.querySelector('.rails');
    busy[type] = true;
    rails.replaceChildren();
    const noun = type === 'movie' ? 'movies' : 'series';
    const top = makeRail(pane, type, 'Popular ' + noun, null);
    const cont = refreshContinue();
    const r = await loadRail(top);
    if (r) {
      loaded[type] = true;
      for (const g of r.genres || []) {
        const sec = makeRail(pane, type, g, g);
        if (railSeen) railSeen.observe(sec); else loadRail(sec);
      }
    } else {
      rails.replaceChildren();
      message(online ? `Couldn't load ${noun}. Open the tab again to retry.` : 'Not connected');
    }
    await cont;
    busy[type] = false;
  }

  // ---- Title sheet ----
  // Quality picked on the phone ('' = best match); kept on this phone only. The Arabic choice lives on the TV per show.
  const QUALITIES = [['', 'Best'], ['2160p', '4K'], ['1080p', '1080p'], ['720p', '720p']];
  const LANG_CHOICES = [['auto', 'Best match'], ['dub', 'Arabic dub'], ['subs', 'Arabic subs'], ['original', 'No Arabic']];
  let phoneQuality = '';
  try { phoneQuality = localStorage.getItem('play-quality') || ''; } catch (e) {}
  if (!QUALITIES.some(q => q[0] === phoneQuality)) phoneQuality = '';
  function streamRef(src) {   // same as the TV's screens.stream_ref: TorBox links stay on the TV behind a ref
    if (Number.isInteger(src.ref)) return {ref: src.ref};
    const ref = {info_hash: src.info_hash};
    if (Number.isInteger(src.file_idx)) ref.file_idx = src.file_idx;
    return ref;
  }
  function optionRow(name, choices, current, pick) {
    const row = document.createElement('div'); row.className = 'popt';
    const k = document.createElement('span'); k.className = 'k'; k.textContent = name;
    const box = document.createElement('div'); box.className = 'chips';
    const draw = cur => box.replaceChildren(...choices.map(([value, label]) => {
      const b = chip(label, value === cur, async () => { const now = await pick(value); if (now !== undefined) draw(now); });
      b.disabled = !online; return b;
    }));
    draw(current); row.append(k, box);
    return row;
  }

  async function openTitle(item) {
    const token = ++titleToken;
    sheetName = 'title'; sheet.hidden = false; updateTabbar();
    $('sheet-title').textContent = item.name || 'Title';
    const content = $('sheet-content');
    content.innerHTML = '<div class="spin"><div class="spinner"></div></div>';
    let t;
    try { t = data(await send('title', {type: item.type, id: item.id})); } catch (e) { if (token === titleToken) closeSheet(); return; }
    if (token !== titleToken || sheetName !== 'title') return;
    const el = document.createElement('div'); el.className = 'tsheet';
    const bg = t.background || t.poster || item.poster;
    if (bg) { const h = document.createElement('div'); h.className = 'hero'; h.style.backgroundImage = `url("${String(bg).replace(/"/g, '%22')}")`; el.append(h); }
    const h2 = document.createElement('h2'); h2.textContent = t.name || item.name || ''; el.append(h2);
    const meta = [t.year || item.year, t.runtime, Array.isArray(t.genres) ? t.genres.join(', ') : t.genres].filter(Boolean).join(' · ');
    if (meta) { const m = document.createElement('div'); m.className = 'meta'; m.textContent = meta; el.append(m); }
    if (t.description) {
      const d = document.createElement('p'); d.className = 'desc'; d.textContent = t.description;
      d.onclick = () => d.classList.toggle('open'); el.append(d);
    }
    const type = t.type || item.type, id = t.id || item.id;
    const play = async params => {
      if (needsTorbox()) { openTorbox(() => play(params)); return; }
      const extra = phoneQuality && !params.stream ? {quality: phoneQuality} : {};
      try { await send('play_media', Object.assign({type, id}, params, extra)); } catch (e) { return; }
      closeSheet(); showTab('remote'); refresh();
    };
    const btn = (label, fn) => { const b = document.createElement('button'); b.type = 'button'; b.className = 'playbtn'; b.textContent = label; b.disabled = !online; b.onclick = fn; return b; };
    // What "play" picks: the show's language (saved on the TV, so the TV's own episode picks follow it) and quality.
    const opts = document.createElement('div'); opts.className = 'popts';
    if (t.arabic && t.arabic.enabled) {
      opts.append(optionRow('Plays', LANG_CHOICES, t.arabic.choice || 'auto', async value => {
        try { return data(await send('title_language', {id, choice: value})).choice || value; } catch (e) { return undefined; }
      }));
    }
    opts.append(optionRow('Quality', QUALITIES, phoneQuality, value => {
      phoneQuality = value;
      try { value ? localStorage.setItem('play-quality', value) : localStorage.removeItem('play-quality'); } catch (e) {}
      return value;
    }));
    el.append(opts);
    // The exact list for one movie / episode, the TV's Sources screen on the phone.
    const openSources = async (target, heading) => {
      const list = document.createElement('div'); list.className = 'srclist';
      const back = document.createElement('button'); back.type = 'button'; back.className = 'srcback'; back.textContent = type === 'series' ? '‹ Episodes' : '‹ Back';
      back.onclick = () => content.replaceChildren(el);
      const h = document.createElement('div'); h.className = 'srchead'; h.textContent = heading;
      const wait = document.createElement('div'); wait.className = 'spin'; wait.innerHTML = '<div class="spinner"></div>';
      const note = document.createElement('p'); note.className = 'muted'; note.textContent = 'Looking for sources…';
      list.append(back, h, wait, note);
      content.replaceChildren(list);
      const mine = titleToken;
      let found;
      try { found = data(await send('sources', Object.assign({type, id}, target, phoneQuality ? {quality: phoneQuality} : {}))).sources || []; }
      catch (e) { if (mine === titleToken && list.isConnected) note.textContent = 'Could not load the sources.'; wait.remove(); return; }
      if (mine !== titleToken || !list.isConnected) return;
      wait.remove();
      note.textContent = found.length ? 'Best match is what plays when you just tap play.' : 'No playable sources found.';
      list.append(...found.map(src => {
        const b = document.createElement('button'); b.type = 'button'; b.className = 'src'; b.disabled = !online;
        const top = document.createElement('span'); top.className = 'l'; top.textContent = src.label || src.quality || 'Source';
        if (src.pick) { const p = document.createElement('em'); p.textContent = 'Best match'; top.append(p); b.classList.add('pick'); }
        const rel = document.createElement('small'); rel.dir = 'auto'; rel.textContent = src.title || '';
        b.append(top, rel);
        b.onclick = () => play(Object.assign({}, target, {stream: streamRef(src)}));
        return b;
      }));
    };
    if (type === 'series') {
      const seasons = (t.seasons || []).filter(s => s.episodes && s.episodes.length);
      const chipBox = document.createElement('div'); chipBox.className = 'chips'; chipBox.style.margin = '10px 0';
      const eps = document.createElement('div'); eps.className = 'eps';
      const resumeSeason = seasons.find(s => s.season === item.season && s.episodes.some(ep => ep.episode === item.episode));
      let cur = (resumeSeason || seasons.find(s => s.season >= 1) || seasons[0] || {}).season;
      if (resumeSeason) {
        const episode = `S${String(item.season).padStart(2, '0')}E${String(item.episode).padStart(2, '0')}`;
        const label = item.position > 0 ? `Resume ${episode} · ${fmt(item.position)}` : `Play ${episode}`;
        el.append(btn(label, () => play({season: item.season, episode: item.episode})));
      }
      const hint = document.createElement('p'); hint.className = 'muted epshint'; hint.textContent = 'Tap an episode to play the best match · ⋯ to choose its source';
      const draw = () => {
        chipBox.replaceChildren(...seasons.map(s => chip(s.season === 0 ? 'Specials' : `Season ${s.season}`, s.season === cur, () => { cur = s.season; draw(); })));
        const s = seasons.find(x => x.season === cur);
        eps.replaceChildren(...((s && s.episodes) || []).map(ep => {
          const row = document.createElement('div'); row.className = 'ep';
          const b = document.createElement('button'); b.type = 'button'; b.disabled = !online;
          const n = document.createElement('b'); n.textContent = ep.episode;
          const nm = document.createElement('span'); nm.textContent = ep.name || `Episode ${ep.episode}`;
          b.append(n, nm);
          if (resumeSeason && cur === item.season && ep.episode === item.episode) {
            b.classList.add('current'); b.setAttribute('aria-label', `Continue watching episode ${ep.episode}: ${nm.textContent}`);
            const marker = document.createElement('small'); marker.textContent = item.position > 0 ? 'Continue' : 'Up next'; b.append(marker);
          } else if (ep.released) { const r = document.createElement('small'); r.textContent = String(ep.released).slice(0, 10); b.append(r); }
          b.onclick = () => play({season: cur, episode: ep.episode});
          const more = document.createElement('button'); more.type = 'button'; more.className = 'srcbtn'; more.disabled = !online;
          more.textContent = '⋯'; more.setAttribute('aria-label', `Choose a source for episode ${ep.episode}`);
          const season = cur;
          more.onclick = () => openSources({season, episode: ep.episode},
            `S${String(season).padStart(2, '0')}E${String(ep.episode).padStart(2, '0')} · ${nm.textContent}`);
          row.append(b, more);
          return row;
        }));
      };
      if (seasons.length) { draw(); el.append(chipBox, hint, eps); }
      else { const p = document.createElement('p'); p.className = 'muted'; p.textContent = 'No episodes found.'; el.append(p); }
    } else if (t.resume > 0) {
      el.append(btn(`Resume from ${fmt(t.resume)}`, () => play({})), btn('Start over', () => play({start: 0})),
                btn('Choose source…', () => openSources({}, t.name || item.name || 'Sources')));
    } else {
      el.append(btn('Play on TV', () => play({})), btn('Choose source…', () => openSources({}, t.name || item.name || 'Sources')));
    }
    content.replaceChildren(el);
  }

  // ---- Search tab: results on the phone, keyboard stays out of the way ----
  const fi = $('find-input');
  let findTimer = null, findSeq = 0;
  fi.addEventListener('focus', () => { findFocused = true; updateTabbar(); });
  fi.addEventListener('blur', () => { catalogKeyboard = null; findFocused = false; updateTabbar(); });
  async function runFind() {
    clearTimeout(findTimer);
    const q = fi.value.trim(), seq = ++findSeq;
    if (q.length < 2) { showFind(null); return; }
    $('find-spin').hidden = false; $('find-empty').textContent = '';
    findTwitch(q, seq);
    try {
      const r = data(await send('find', {query: q}));
      if (seq !== findSeq) return;
      showFind(r);
    } catch (e) { if (seq === findSeq) showFind(null); }
  }
  async function youtubeSearch(query) {
    await send('youtube_search', {query});
    showTab('remote');
  }
  function showYoutubeRow() {
    let row = $('find-youtube');
    const q = fi.value.trim();
    if (!row) {
      row = document.createElement('button');
      row.id = 'find-youtube'; row.type = 'button'; row.className = 'row glass';
      $('find-results').prepend(row);
    }
    row.hidden = !(state && state.app === 'youtube' && q.length >= 1);
    row.replaceChildren(rowText(`Search YouTube for “${q}”`, 'Shows the results on the TV'));
    row.onclick = () => youtubeSearch(q).catch(e => message(e.message));
  }
  function showFind(r) {
    showYoutubeRow();
    $('find-spin').hidden = true;
    const movies = (r && r.movies) || [], series = (r && r.series) || [];
    fill($('find-movies').querySelector('.grid'), movies, false);
    fill($('find-series').querySelector('.grid'), series, false);
    $('find-movies').hidden = !movies.length; $('find-series').hidden = !series.length;
    $('find-empty').textContent = r && !movies.length && !series.length && !twitchHits ? 'No results' : '';
    if (fi.value.trim().length < 2) showTopTwitch();
  }
  fi.addEventListener('input', () => {
    showYoutubeRow();
    $('find-clear').hidden = !fi.value;
    clearTimeout(findTimer);
    if (fi.value.trim().length < 2) { findSeq++; showFind(null); return; }
    findTimer = setTimeout(runFind, 450);
  });
  $('find-form').onsubmit = e => {
    e.preventDefault(); fi.blur();
    if (state && state.app === 'youtube' && fi.value.trim()) { youtubeSearch(fi.value.trim()).catch(ex => message(ex.message)); return; }
    runFind();
  };
  $('find-clear').onclick = () => { fi.value = ''; $('find-clear').hidden = true; findSeq++; clearTimeout(findTimer); showFind(null); };
  const results = $('find-results');
  // Not on window scroll: Android scrolls the page while the keyboard opens, which would blur it at once.
  results.addEventListener('touchstart', () => fi.blur(), {passive: true});

  // ---- Twitch (Search tab): the same search box finds live channels; with no query it lists the most-watched ----
  let twitchLoaded = false, twitchTop = null, twitchHits = 0;
  const kviews = n => n >= 1000 ? (n / 1000).toFixed(1).replace('.0', '') + 'K' : String(n);
  function drawTwitch(head, streams, empty) {
    const list = $('twitch-list');
    $('twitch-head').textContent = head;
    list.replaceChildren(...streams.slice(0, 12).map(s => {
      const b = document.createElement('button'), t = document.createElement('span'), n = document.createElement('b'), d = document.createElement('small'), v = document.createElement('span');
      b.type = 'button'; b.className = 'row'; t.className = 'rt'; v.className = 'rv';
      n.textContent = s.name; d.textContent = [s.title, s.game].filter(Boolean).join(' · '); v.textContent = kviews(s.viewers);
      t.append(n, d); b.append(t, v);
      b.onclick = () => watchTwitch(s.login, s.title);
      return b;
    }));
    $('twitch-empty').textContent = list.children.length ? '' : empty;
    $('twitch').hidden = !list.children.length && !empty;
  }
  function showTopTwitch() {
    twitchHits = 0;
    if (twitchTop) drawTwitch('Live on Twitch', twitchTop, 'No live streams right now');
  }
  async function loadTwitch() {
    twitchLoaded = true;
    try {
      const r = await api('/api/twitch');
      twitchTop = r.streams || [];
      if (fi.value.trim().length < 2) showTopTwitch();
    } catch (e) { twitchLoaded = false; $('twitch-empty').textContent = e.message; }
  }
  async function findTwitch(q, seq) {
    twitchHits = 0; $('twitch').hidden = true;
    try {
      const r = await api('/api/twitch?q=' + encodeURIComponent(q));
      if (seq !== findSeq) return;
      const streams = r.streams || [];
      twitchHits = streams.length;
      drawTwitch('Twitch', streams, '');
      if (twitchHits && $('find-empty').textContent === 'No results') $('find-empty').textContent = '';
    } catch (e) {}
  }
  function watchTwitch(login, title) {
    message('Opening ' + login + ' on the TV…');
    send('play_twitch', {login, title: title || ''}).catch(() => {});
  }

  // ---- All apps launches the PC's apps and pins them to TV Home; Settings lists the Home shortcuts. ----
  let othersData = [], shortcutsData = [], appsMax = 6, appsRev = null;
  let othersLoaded = false, shortcutsLoaded = false, othersToken = 0, shortcutsToken = 0, pinBusy = false, shortcutsError = '';
  async function scopedApps(scope) {
    return api('/api/apps?scope=' + encodeURIComponent(scope));
  }
  async function loadOthers() {
    const token = ++othersToken;
    try {
      const r = await scopedApps('others');
      if (token !== othersToken) return;
      othersData = r.apps || []; appsMax = r.max_favorites || 6; othersLoaded = true;
      if (state && state.apps_rev !== undefined) appsRev = state.apps_rev;
      if (sheetName === 'others') drawOthers();
    } catch (e) {
      othersLoaded = false;
      const empty = $('others-empty');
      if (sheetName === 'others' && empty) { empty.hidden = false; empty.textContent = e.message; }
    }
  }
  async function loadShortcuts() {
    const token = ++shortcutsToken;
    try {
      const r = await scopedApps('shortcuts');
      if (token !== shortcutsToken) return;
      shortcutsData = r.apps || []; appsMax = r.max_favorites || 6; shortcutsLoaded = true;
      shortcutsError = '';
      if (state && state.apps_rev !== undefined) appsRev = state.apps_rev;
      renderHomeShortcuts();
    } catch (e) {
      shortcutsLoaded = false;
      shortcutsError = e.message;
      const note = $('home-shortcuts-note');
      if (note) { note.hidden = false; note.textContent = shortcutsError; }
    }
  }
  function fillShortcutIcon(ico, a) {
    if (a.icon) {
      const img = document.createElement('img'); img.alt = ''; img.loading = 'lazy'; img.decoding = 'async'; img.src = a.icon;
      img.onerror = () => { ico.replaceChildren(); ico.classList.add('blank'); ico.textContent = (a.name || '?').trim().charAt(0).toUpperCase(); };
      ico.append(img);
    } else if (a.id === 'calculator') {
      ico.innerHTML = '<svg class="builtin-app-icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="3.5" width="14" height="17" rx="2"/><path d="M8 7h8M8 11h2M14 11h2M8 15h2M14 15h2M8 18h2M14 18h2"/></svg>';
    } else if (a.id === 'games') {
      ico.innerHTML = '<svg class="builtin-app-icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="7" width="18" height="10" rx="5"/><path d="M7.5 12h3M9 10.5v3"/><circle cx="15" cy="13" r=".9"/><circle cx="17" cy="11" r=".9"/></svg>';
    } else if (PARTY_ICONS[a.id]) {
      ico.innerHTML = '<svg class="builtin-app-icon" viewBox="0 0 24 24" aria-hidden="true">' + PARTY_ICONS[a.id] + '</svg>';
    } else {
      ico.classList.add('blank'); ico.textContent = (a.name || '?').trim().charAt(0).toUpperCase();
    }
  }
  function renderOthersSheet() {
    const content = $('sheet-content');
    content.innerHTML = `<div class="tsheet appsheet"><h2>All apps</h2><p class="meta">Everything on the TV's computer. Star an app to put it on Home.</p><div id="others-list" class="glass rows"></div><p id="others-empty" class="muted" hidden></p></div>`;
    if (othersLoaded) drawOthers();
    else { $('others-empty').hidden = false; $('others-empty').textContent = 'Loading apps…'; }
    loadOthers();
  }
  function utilityRow(a) {
    const row = document.createElement('div'), main = document.createElement('button');
    row.className = 'row approw utility-row'; main.type = 'button'; main.className = 'appmain'; main.disabled = !online;
    const ico = document.createElement('span'); ico.className = 'appico';
    fillShortcutIcon(ico, a);
    const copy = document.createElement('span'); copy.className = 'utility-copy';
    copy.append(el('span', 'appname', a.name), el('small', '', a.description || ''));
    main.append(ico, copy);
    main.onclick = () => {
      message('Opening ' + a.name + ' on the TV…');
      send('app_open', {id: a.id}).then(() => { closeSheet(); showTab('remote'); }).catch(() => {});
    };
    const pin = document.createElement('button');
    pin.type = 'button'; pin.className = 'star';
    pin.disabled = !online || pinBusy || (!a.favorite && othersData.filter(item => item.favorite).length >= appsMax);
    pin.setAttribute('role', 'switch'); pin.setAttribute('aria-checked', String(Boolean(a.favorite)));
    pin.setAttribute('aria-label', a.favorite ? `Remove ${a.name} from Home` : `Add ${a.name} to Home`);
    pin.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3.6 2.5 5.2 5.6.8-4.1 4 1 5.6-5-2.7-5 2.7 1-5.6-4.1-4 5.6-.8z"/></svg>';
    pin.classList.toggle('on', Boolean(a.favorite));
    pin.onclick = async () => {
      if (pinBusy) return;
      pinBusy = true; drawOthers();
      try { await send('app_favorite', {id: a.id, favorite: !a.favorite}); await refreshShortcutScopes(); }
      catch (e) {} finally { pinBusy = false; drawOthers(); }
    };
    row.append(main, pin);
    return row;
  }
  function drawOthers() {
    if (sheetName !== 'others' || !$('others-list')) return;
    const list = $('others-list'), empty = $('others-empty');
    list.replaceChildren(...othersData.map(utilityRow));
    empty.hidden = Boolean(othersData.length);
    if (!othersData.length) empty.textContent = othersLoaded ? 'No apps found.' : 'Loading apps…';
  }
  async function refreshShortcutScopes() {
    // app_favorite returns the legacy full catalog. Ignore it and reload only
    // the two scoped views whose membership changed.
    await Promise.all([loadShortcuts(), loadOthers()]);
  }
  async function togglePin(a) {
    if (pinBusy) return;
    pinBusy = true;
    const want = !a.favorite, before = a.favorite;
    a.favorite = want;
    renderHomeShortcuts();
    try {
      await send('app_favorite', {id: a.id, favorite: want});
      await refreshShortcutScopes();
    } catch (e) {
      a.favorite = before;
      renderHomeShortcuts();
    } finally { pinBusy = false; renderHomeShortcuts(); }
  }
  function shortcutRow(a) {
    const row = document.createElement('div'), main = document.createElement('button'), pin = document.createElement('button');
    row.className = 'row approw'; main.type = pin.type = 'button'; main.className = 'appmain'; pin.className = 'star';
    main.disabled = !online; pin.disabled = !online || (!a.favorite && shortcutsData.filter(item => item.favorite).length >= appsMax) || pinBusy;
    const ico = document.createElement('span'); ico.className = 'appico';
    fillShortcutIcon(ico, a);
    const copy = document.createElement('span'); copy.className = 'utility-copy';
    copy.append(el('span', 'appname', a.name), el('small', '', a.description || ''));
    main.append(ico, copy);
    main.onclick = () => { send('app_open', {id: a.id}).then(() => showTab('remote')).catch(() => {}); };
    pin.setAttribute('role', 'switch'); pin.setAttribute('aria-checked', String(Boolean(a.favorite)));
    pin.setAttribute('aria-label', a.favorite ? `Remove ${a.name} from Home` : `Add ${a.name} to Home`);
    pin.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3.6 2.5 5.2 5.6.8-4.1 4 1 5.6-5-2.7-5 2.7 1-5.6-4.1-4 5.6-.8z"/></svg>';
    pin.classList.toggle('on', Boolean(a.favorite)); pin.onclick = () => togglePin(a);
    row.append(main, pin);
    return row;
  }
  function renderHomeShortcuts() {
    const container = $('fields-appearance');
    if (!container) return;
    let card = $('home-shortcuts');
    if (!card) {
      container.append(el('h3', '', 'Home shortcuts'));
      card = el('div', 'glass rows'); card.id = 'home-shortcuts'; container.append(card);
      const note = el('p', 'note'); note.id = 'home-shortcuts-note'; container.append(note);
    }
    card.replaceChildren();
    const favorites = shortcutsData.filter(a => a.favorite).length;
    card.append(el('div', 'row static', `${favorites} of ${appsMax} pinned`));
    if (!shortcutsLoaded) {
      card.append(el('div', 'row static', shortcutsError ? 'Shortcuts could not be loaded' : 'Loading shortcuts…'));
      const note = $('home-shortcuts-note');
      note.hidden = !shortcutsError; note.textContent = shortcutsError;
      return;
    }
    for (const a of shortcutsData) card.append(shortcutRow(a));
    const note = $('home-shortcuts-note');
    note.hidden = true; note.textContent = '';
  }
  $('apps-open').onclick = () => openSheet('others');

  // ---- Movies / Series panes: search scoped to that kind ----
  document.querySelectorAll('.pane[data-type]').forEach(pane => {
    const type = pane.dataset.type, input = pane.querySelector('.pfind input'), clear = pane.querySelector('.pclear');
    const res = pane.querySelector('.presults'), browse = pane.querySelector('.pbrowse');
    const spin = pane.querySelector('.rspin'), empty = pane.querySelector('.pempty'), grid = res.querySelector('.grid');
    let timer = null, seq = 0;
    function show(list, searching) {
      res.hidden = !searching; browse.hidden = searching;
    }
    function reset() { seq++; clearTimeout(timer); spin.hidden = true; empty.textContent = ''; grid.replaceChildren(); show(null, false); }
    async function run() {
      clearTimeout(timer);
      const q = input.value.trim(), mine = ++seq;
      if (q.length < 2) { reset(); return; }
      show(null, true); spin.hidden = false; empty.textContent = '';
      try {
        const r = data(await send('find', {query: q}));
        if (mine !== seq) return;
        const list = (type === 'movie' ? r.movies : r.series) || [];
        spin.hidden = true; fill(grid, list, false);
        empty.textContent = list.length ? '' : 'No results';
      } catch (e) { if (mine === seq) { spin.hidden = true; grid.replaceChildren(); } }
    }
    input.addEventListener('focus', () => { findFocused = true; updateTabbar(); });
    input.addEventListener('blur', () => { findFocused = false; updateTabbar(); });
    input.addEventListener('input', () => {
      clear.hidden = !input.value;
      clearTimeout(timer);
      if (input.value.trim().length < 2) { reset(); return; }
      timer = setTimeout(run, 450);
    });
    pane.querySelector('.pfind').onsubmit = e => { e.preventDefault(); input.blur(); run(); };
    clear.onclick = () => { input.value = ''; clear.hidden = true; reset(); };
    // Not on window scroll: Android scrolls the page while the keyboard opens, which would blur it at once.
    res.addEventListener('touchstart', () => input.blur(), {passive: true});
  });

  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
  applyShape(nodeShape);
  drawSky(true);
  checkAutoPair();
  refresh(); setInterval(refresh, 2000);
})();
