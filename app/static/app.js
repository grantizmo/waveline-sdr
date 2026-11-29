'use strict';
const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];

const S = {
  mode: null, view: 'radio', radio: null, device: null, modes: {}, bookmarks: [], scanner: {}, station: {},
  scan: { active: false }, adsb: null, gps: null, gpsCfg: {}, adsbCfg: {},
  center: 0, rate: 2048000, level: -200, sqOpen: false,
  zoom: 1, viewCenter: null, dbMin: -100, dbMax: -40, audioRate: 32000, errors: {},
};
const BW = {
  WFM: [50e3, 100e3, 150e3, 180e3, 200e3], NFM: [6250, 8330, 10e3, 12500, 16e3, 25e3],
  AM: [5e3, 6e3, 8e3, 10e3, 15e3], USB: [1800, 2400, 2800, 3200], LSB: [1800, 2400, 2800, 3200], CW: [250, 500, 1000],
};
const R820T_GAINS = [0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4, 28.0, 29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6];

/* ------------------------------------------------------------------ utils */
const fmtHz = (f) => {
  if (Math.abs(f) >= 1e6) return (f / 1e6).toFixed(f % 1e3 === 0 ? 3 : 4).replace(/\.?0+$/, (m) => (m.startsWith('.') && m.length > 1 ? '' : m)) + ' MHz';
  if (Math.abs(f) >= 1e3) return +(f / 1e3).toFixed(2) + ' kHz';
  return f + ' Hz';
};
const mhz = (f, d = 4) => (f / 1e6).toFixed(d);
const bwLabel = (b) => (b >= 1000 ? +(b / 1000).toFixed(2) + ' kHz' : b + ' Hz');
let toastT;
function toast(msg) {
  const t = $('#toast'); t.textContent = msg; t.classList.add('show');
  clearTimeout(toastT); toastT = setTimeout(() => t.classList.remove('show'), 3200);
}
function opts(sel, items, value) {
  const html = items.map(([v, l]) => `<option value="${v}">${l}</option>`).join('');
  if (sel.dataset.h !== html) { sel.innerHTML = html; sel.dataset.h = html; }
  if (document.activeElement !== sel && value !== undefined) sel.value = String(value);
}
const editing = (el) => document.activeElement === el;
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

/* ------------------------------------------------------------------ socket */
// any API call that comes back "login required" sends the browser to the sign-in page
const _fetch = window.fetch.bind(window);
window.fetch = async (...a) => {
  const r = await _fetch(...a);
  if (r.status === 401 && !String(a[0]).startsWith('/api/me') && !String(a[0]).startsWith('/api/login')) location.href = '/login';
  return r;
};
let ws;
function connect() {
  ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => { $('#dot').className = 'ok'; const q = pendingSend.splice(0); q.forEach((m) => ws.send(m)); };
  ws.onclose = async () => {
    $('#dot').className = 'err'; $('#dev').textContent = 'disconnected';
    // a refused socket may just mean the login expired: go to the sign-in page in that case
    const r = await fetch('/api/me', { cache: 'no-store' }).catch(() => null);
    if (r && r.status === 401) { location.href = '/login'; return; }
    setTimeout(connect, 1500);
  };
  ws.onmessage = (e) => (typeof e.data === 'string' ? onJson(JSON.parse(e.data)) : onBinary(e.data));
}
const pendingSend = [];  // messages sent before the socket is open are delivered on connect
const send = (o) => {
  const m = JSON.stringify(o);
  if (ws && ws.readyState === 1) ws.send(m);
  else if (pendingSend.length < 20) pendingSend.push(m);
};

function onBinary(buf) {
  const dv = new DataView(buf);
  const type = dv.getUint8(0);
  if (type === 1) {
    S.center = dv.getFloat64(1, true);
    S.rate = dv.getUint32(9, true);
    S.level = dv.getFloat32(13, true);
    S.sqOpen = !!dv.getUint8(17);
    frame(new Uint8Array(buf, 18));
  } else if (type === 2) {
    playPcm(new Int16Array(buf.slice(1)));
  }
}

function onJson(m) {
  switch (m.t) {
    case 'mode': S.mode = m.mode; renderNav(); break;
    case 'config':
      if (m.bookmarks) { S.bookmarks = m.bookmarks; renderBookmarks(); }
      if (m.station) { S.station = m.station; renderStation(); }
      if (m.gps) { S.gpsCfg = m.gps; renderGpsCtl(); }
      if (m.adsb) { S.adsbCfg = m.adsb; renderAdsbCtl(); }
      break;
    case 'radio':
      S.radio = m; S.modes = m.modes || S.modes; S.audioRate = m.audio_rate || 32000;
      S.device = m.device || S.device; S.errors.radio = m.error;
      renderRadio(); renderStatus(); break;
    case 'scan': S.scan = m; auRender(); break;
    case 'autoscan_hits': AU.hits = m.list; auRenderHits(); break;
    case 'autoscan_hit': auUpsert(m.hit); break;
    case 'autoscan_cfg': auLoadCfg(m); break;
    case 'job': rcOnJob(m); break;
    case 'survey': scanOnSurvey(m); S.survey = m; break;
    case 'survey_begin': scanOnBegin(m); break;
    case 'survey_win': scanOnWin(m); break;
    case 'channels': S.channels = m.list; lsRender(); scanRenderTable(); break;
    case 'presets': S.presets = m.list; S.hf = m.hf; renderPresets(); break;
    case 'lists': S.lists = m.lists; scanRenderLists(); lsRender(); break;
    case 'data_status': dtOnStatus(m); break;
    case 'data_event': dtOnEvent(m); break;
    case 'data_events': DT.events = m.list; dtRenderFeed(); dtRebuildNow(); break;
    case 'mesh_nodes': DT.nodes = m.list; if (DT.dec === 'mesh') dtRenderNow(); meshMapRender(); break;
    case 'toast': toast(m.msg); break;
    case 'maps': mapsOnStatus(m); break;
    case 'tiles_job': mapsOnJob(m); break;
    case 'account': ACC = m; accRender(); break;
    case 'recordings_changed': if (S.view === 'rec') loadRecordings(); break;
    case 'adsb': S.adsb = m; S.errors.adsb = null; renderAdsb(); renderStatus(); break;
    case 'adsb_status': S.errors.adsb = m.error; renderStatus(); break;
    case 'gps': S.gps = m; S.errors.gps = null; renderGps(); renderStatus(); break;
    case 'gnss': S.gnss = m; S.errors.gps = null; renderGnss(); renderStatus(); break;
    case 'gps_status':
      S.errors.gps = m.error; S.gpsCfg = { biast: m.biast, gain: m.gain, engine: m.engine }; renderGpsCtl(); renderStatus(); break;
  }
}

/* ------------------------------------------------------------------ nav & status */
const MODE_FOR = { radio: 'radio', scan: 'radio', auto: 'radio', data: 'data', adsb: 'adsb', gps: 'gps' };
function renderNav() {
  $$('#nav button').forEach((b) => {
    b.classList.toggle('active', b.dataset.view === S.view || (S.view === 'item' && b.dataset.view === 'rec'));
    b.classList.toggle('owner', b.dataset.view === S.mode);
  });
  $$('.view').forEach((v) => v.classList.toggle('active', v.id === 'v-' + S.view));
  const nb = $(`#nav button[data-view="${S.view === 'item' ? 'rec' : S.view}"]`);
  if (nb) nb.scrollIntoView({ block: 'nearest', inline: 'nearest' });  // phones: keep the current tab visible
  renderStatus();
  requestAnimationFrame(() => { resize(); mapsRefreshSize(); });
}
$('#nav').addEventListener('click', (e) => {
  const v = e.target.closest('button')?.dataset.view; if (!v) return;
  S.view = v;
  if (MODE_FOR[v] && MODE_FOR[v] !== S.mode) send({ t: 'mode', mode: MODE_FOR[v] });
  if (v === 'rec') { if (location.hash !== '#rec') history.pushState(null, '', '#rec'); plStop(); loadRecordings(); }
  else if (location.hash) history.replaceState(null, '', location.pathname);
  renderNav();
  if (v === 'scan') { scanResize(); renderScanAll(); }
  if (v === 'data') { dtRenderFeed(); dtRenderNow(); if (DT.dec === 'sstv') dtLoadGallery(); }
  if (v === 'auto') { auSources(); auRender(); auRenderHits(); }
  if (v === 'adsb') adsbMapInit();
  if (v === 'settings') setShow();
});
function renderStatus() {
  const err = S.errors[S.mode];
  const ban = $('#banner');
  ban.hidden = !err; if (err) ban.textContent = err;
  const label = { radio: 'Radio', adsb: 'ADS-B · 1090 MHz', gps: 'GPS · L1' }[S.mode] || '';
  const dev = S.device ? `${S.device.name} · ${S.device.tuner}` : 'no device';
  $('#dev').textContent = `${dev} — ${label}`;
  if (ws && ws.readyState === 1) $('#dot').className = err ? 'err' : 'ok';
}

/* ------------------------------------------------------------------ radio controls */
function renderRadio() {
  const r = S.radio; if (!r) return;
  renderFreq();
  $('#modes').innerHTML = Object.keys(S.modes).map((k) => `<button data-m="${k}" class="${k === r.mode ? 'active' : ''}">${k}</button>`).join('');
  const list = [...new Set([...(BW[r.mode] || []), r.bw])].sort((a, b) => a - b);
  opts($('#bw'), list.map((b) => [b, bwLabel(b)]), r.bw);
  const gains = (r.device && r.device.gains && r.device.gains.length) ? r.device.gains : R820T_GAINS;
  opts($('#gain'), [['auto', 'Auto'], ...gains.map((g) => [g, g.toFixed(1) + ' dB'])], r.gain === null ? 'auto' : r.gain);
  if (!editing($('#squelch'))) $('#squelch').value = r.squelch;
  opts($('#rate'), r.rates.map((x) => [x, (x / 1e6).toFixed(3) + ' MS/s']), r.rate);
  opts($('#fft'), r.fft_sizes.map((x) => [x, x]), r.fft);
  if (!editing($('#ppm'))) $('#ppm').value = r.ppm;
  $('#direct').value = r.direct; $('#biast').checked = !!r.biast; $('#reciq').checked = !!r.rec_iq;
  const rec = $('#rec'); rec.classList.toggle('on', !!r.recording);
  if (!r.recording) rec.querySelector('span').textContent = 'Rec';
  if (!S.step) { S.step = r.mode === 'WFM' ? 100000 : r.mode === 'AM' ? 5000 : r.mode.endsWith('SB') ? 100 : 12500; $('#step').value = S.step; }
  scanPresets();
  lsRender();
}
let recTimer = setInterval(() => {
  const r = S.radio; if (!r || !r.recording) return;
  const m = /_(\d{8})-(\d{6})_/.exec(r.recording); if (!m) return;
  const t = m[2]; const start = new Date(+m[1].slice(0, 4), +m[1].slice(4, 6) - 1, +m[1].slice(6), +t.slice(0, 2), +t.slice(2, 4), +t.slice(4));
  const s = Math.max(0, Math.floor((Date.now() - start) / 1000));
  $('#rec span').textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}, 500);

function renderFreq() {
  const el = $('#freq'); if (el.querySelector('input')) return;
  const f = Math.round(S.radio.freq);
  const s = String(f).padStart(10, '0');
  const first = Math.min(s.search(/[1-9]/) < 0 ? 9 : s.search(/[1-9]/), 3); // always show units of MHz
  let html = '';
  for (let i = 0; i < 10; i++) {
    const p = 9 - i;
    const lead = i < first;
    if (lead && p > 7) continue; // hide leading zeros above 10 MHz place
    html += `<span data-p="${p}" class="${lead ? 'lead' : ''}">${s[i]}</span>`;
    if (p === 6) html += '<span class="sep">.</span>';
    else if (p === 3) html += '<span class="sep"> </span>';
  }
  el.innerHTML = html + '<small>MHz</small>';
}
/* a typed frequency outside what the current mode can work with gets a sensible mode
   (WFM only makes sense in the FM broadcast band; a 12.5 kHz DMR/NFM signal is unreadable in WFM) */
function autoModeFor(f, cur) {
  const fm = f >= 87.5e6 && f <= 108e6, air = f >= 108e6 && f < 137e6;
  if (fm && cur !== 'WFM') return 'WFM';
  if (air && cur === 'WFM') return 'AM';
  if (!fm && !air && cur === 'WFM') return 'NFM';
  return null;
}
function setFreq(f) {
  f = Math.max(S.hf ? 0.5e6 : 24e6, Math.min(1766e6, Math.round(f)));
  if (S.radio) { S.radio.freq = f; renderFreq(); drawPass(); }
  send({ t: 'set', freq: f });
}
$('#freq').addEventListener('wheel', (e) => {
  const p = e.target.dataset?.p; if (p === undefined || !S.radio) return;
  e.preventDefault();
  setFreq(S.radio.freq + (e.deltaY < 0 ? 1 : -1) * 10 ** +p);
}, { passive: false });
$('#freq').addEventListener('click', () => {
  const el = $('#freq'); if (!S.radio || el.querySelector('input')) return;
  el.innerHTML = `<input type="text" value="${mhz(S.radio.freq, 4)}">`;
  const i = el.querySelector('input'); i.focus(); i.select();
  const done = (apply) => {
    if (apply) {
      const v = i.value.trim().toLowerCase(); let f = parseFloat(v);
      if (!isNaN(f)) {
        if (v.endsWith('k')) f *= 1e3; else if (v.endsWith('g')) f *= 1e9; else if (f < 2000) f *= 1e6;
        const m = autoModeFor(f, S.radio.mode);
        setFreq(f);
        if (m) { send({ t: 'set', mode: m }); toast(`Switched to ${m} for ${mhz(f, 3)} MHz`); }
      }
    }
    el.innerHTML = ''; renderFreq();
  };
  i.addEventListener('keydown', (e) => { if (e.key === 'Enter') done(true); if (e.key === 'Escape') done(false); });
  i.addEventListener('blur', () => done(true));
});
$('#modes').addEventListener('click', (e) => { const m = e.target.dataset.m; if (m) { send({ t: 'set', mode: m }); S.step = 0; } });
$('#bw').onchange = (e) => send({ t: 'set', bw: +e.target.value });
$('#gain').onchange = (e) => send({ t: 'set', gain: e.target.value === 'auto' ? null : +e.target.value });
$('#step').onchange = (e) => { S.step = +e.target.value; };
$('#squelch').oninput = (e) => send({ t: 'set', squelch: +e.target.value });
$('#rate').onchange = (e) => send({ t: 'set', rate: +e.target.value });
$('#fft').onchange = (e) => send({ t: 'set', fft: +e.target.value });
$('#ppm').onchange = (e) => send({ t: 'set', ppm: +e.target.value });
$('#direct').onchange = (e) => send({ t: 'set', direct: +e.target.value });
$('#biast').onchange = (e) => send({ t: 'set', biast: e.target.checked });
$('#rec').onclick = () => send({ t: 'record', on: !(S.radio && S.radio.recording) });
$('#gear').onclick = (e) => { e.stopPropagation(); $('#settings').hidden = !$('#settings').hidden; };
document.addEventListener('click', (e) => { if (!e.target.closest('#settings') && e.target.id !== 'gear') $('#settings').hidden = true; });
$('#autorange').onchange = () => {};
$('#dbmin').oninput = (e) => { $('#autorange').checked = false; S.dbMin = +e.target.value; };
$('#dbmax').oninput = (e) => { $('#autorange').checked = false; S.dbMax = +e.target.value; };
document.addEventListener('keydown', (e) => {
  if (S.view !== 'radio' || !S.radio || e.target.matches('input,select')) return;
  const st = S.step || 12500;
  if (e.key === 'ArrowRight' || e.key === 'ArrowUp') { setFreq(Math.round(S.radio.freq / st) * st + st); e.preventDefault(); }
  if (e.key === 'ArrowLeft' || e.key === 'ArrowDown') { setFreq(Math.round(S.radio.freq / st) * st - st); e.preventDefault(); }
});

/* ------------------------------------------------------------------ audio */
let actx = null, gainNode = null, nextT = 0;
async function toggleAudio() {
  if (actx) { await actx.close(); actx = null; }
  else {
    actx = new AudioContext({ latencyHint: 'interactive' });
    gainNode = actx.createGain(); gainNode.gain.value = +$('#vol').value; gainNode.connect(actx.destination);
    nextT = 0;
  }
  $('#audio').classList.toggle('on', !!actx); $('#audio').textContent = actx ? '■ Audio' : '▶ Audio';
  $('#dt-audio').classList.toggle('on', !!actx); $('#dt-audio').textContent = actx ? '■ Listening' : '▶ Listen';
}
$('#audio').onclick = toggleAudio;
$('#vol').oninput = (e) => { if (gainNode) gainNode.gain.value = +e.target.value; };
function playPcm(pcm) {
  if (!actx || actx.state !== 'running' || (S.mode !== 'radio' && S.mode !== 'data')) return;
  const n = pcm.length; if (!n) return;
  const buf = actx.createBuffer(1, n, S.audioRate);
  const ch = buf.getChannelData(0);
  for (let i = 0; i < n; i++) ch[i] = pcm[i] / 32768;
  const src = actx.createBufferSource(); src.buffer = buf; src.connect(gainNode);
  const now = actx.currentTime;
  if (nextT < now + 0.02 || nextT > now + 0.7) nextT = now + 0.18;
  src.start(nextT); nextT += n / S.audioRate;
}

/* ------------------------------------------------------------------ spectrum + waterfall */
const spec = $('#spec'), wf = $('#wf');
const sctx = spec.getContext('2d'), wctx = wf.getContext('2d', { willReadFrequently: false });
const CMAP = (() => {
  // olive drab palette: near-black -> dark olive -> olive drab -> khaki -> sand -> cream
  const stops = [[0, [7, 8, 5]], [0.22, [22, 27, 12]], [0.42, [62, 80, 22]], [0.58, [107, 142, 35]], [0.74, [189, 196, 98]], [0.88, [236, 214, 140]], [1, [255, 250, 232]]];
  const lut = new Uint8Array(256 * 3);
  for (let i = 0; i < 256; i++) {
    const x = i / 255; let k = 0; while (k < stops.length - 2 && x > stops[k + 1][0]) k++;
    const [x0, c0] = stops[k], [x1, c1] = stops[k + 1]; const t = (x - x0) / (x1 - x0);
    for (let j = 0; j < 3; j++) lut[i * 3 + j] = Math.round(c0[j] + (c1[j] - c0[j]) * t);
  }
  return lut;
})();
let dpr = 1, map = null, smooth = null, rowImg = null, lastBins = null;

function resize() {
  dpr = window.devicePixelRatio || 1;
  const w = spec.clientWidth, h = spec.clientHeight;
  if (w && h) { spec.width = Math.round(w * dpr); spec.height = Math.round(h * dpr); }
  const ww = wf.clientWidth, wh = wf.clientHeight;
  if (ww && wh && (wf.width !== ww || wf.height !== wh)) {
    wf.width = ww; wf.height = wh; wctx.fillStyle = '#090a07'; wctx.fillRect(0, 0, ww, wh); rowImg = null;
  }
  map = null; smooth = null; drawPass(); drawRadar();
}
new ResizeObserver(resize).observe($('#scope'));
new ResizeObserver(() => drawRadar()).observe($('#radar'));
window.addEventListener('resize', resize);

function viewRange() {
  const span = S.rate / S.zoom;
  let c = S.viewCenter ?? S.center;
  const lo = S.center - S.rate / 2 + span / 2, hi = S.center + S.rate / 2 - span / 2;
  c = Math.max(lo, Math.min(hi, c)); S.viewCenter = S.zoom === 1 ? null : c;
  return [c - span / 2, span];
}
function buildMap(n, w) {
  const [lo, span] = viewRange();
  const b0 = ((lo - (S.center - S.rate / 2)) / S.rate) * n, bspan = (span / S.rate) * n;
  const a = new Int32Array(w + 1);
  for (let x = 0; x <= w; x++) a[x] = Math.min(n, Math.max(0, Math.floor(b0 + (x / w) * bspan)));
  return { a, n, w, key: `${n}|${w}|${lo}|${span}` };
}
function columns(bins, w) {
  const [lo, span] = viewRange();
  const key = `${bins.length}|${w}|${lo}|${span}`;
  if (!map || map.key !== key || map.w !== w) map = buildMap(bins.length, w);
  const out = new Float32Array(w), a = map.a;
  for (let x = 0; x < w; x++) {
    let m = 0; const e = Math.max(a[x + 1], a[x] + 1);
    for (let i = a[x]; i < e && i < bins.length; i++) if (bins[i] > m) m = bins[i];
    out[x] = m / 2 - 127.5;
  }
  return out;
}

function autoRange(bins) {
  if (!$('#autorange').checked) return;
  const step = Math.max(1, bins.length >> 8), sample = [];
  for (let i = 0; i < bins.length; i += step) sample.push(bins[i]);
  sample.sort((a, b) => a - b);
  const floor = sample[Math.floor(sample.length * 0.3)] / 2 - 127.5;
  const tMin = floor - 8, tMax = floor + 48;
  S.dbMin += (tMin - S.dbMin) * 0.06; S.dbMax += (tMax - S.dbMax) * 0.06;
  $('#dbmin').value = S.dbMin; $('#dbmax').value = S.dbMax;
}

let lastMeter = 0;
function frame(bins) {
  if (S.view === 'scan') return;
  if (S.view === 'data') return dtSpec(bins);
  if (S.view === 'auto') return miniSpec($('#au-spec'), bins, S.scan && S.scan.hold ? S.scan.hold.freq : null);
  if (S.view !== 'radio') return;
  lastBins = bins;
  autoRange(bins);
  drawWaterfall(bins);
  drawSpectrum(bins);
  const now = performance.now();
  if (now - lastMeter > 90) {
    lastMeter = now;
    const pct = Math.max(0, Math.min(100, ((S.level + 120) / 110) * 100));
    $('#lvl').style.width = pct + '%'; $('#lvl').classList.toggle('open', S.sqOpen);
    $('#lvltxt').textContent = S.level.toFixed(0) + ' dB';
    drawPass();
  }
}

function drawWaterfall(bins) {
  const w = wf.width, h = wf.height; if (!w || !h) return;
  const cols = columns(bins, w);
  if (!rowImg || rowImg.width !== w) rowImg = wctx.createImageData(w, 1);
  const d = rowImg.data, k = 255 / (S.dbMax - S.dbMin);
  for (let x = 0; x < w; x++) {
    const v = Math.max(0, Math.min(255, ((cols[x] - S.dbMin) * k) | 0)) * 3;
    d[x * 4] = CMAP[v]; d[x * 4 + 1] = CMAP[v + 1]; d[x * 4 + 2] = CMAP[v + 2]; d[x * 4 + 3] = 255;
  }
  wctx.drawImage(wf, 0, 0, w, h - 1, 0, 1, w, h - 1);
  wctx.putImageData(rowImg, 0, 0);
}

function niceStep(span, target) {
  const raw = span / target, p = 10 ** Math.floor(Math.log10(raw));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= raw) return m * p;
  return 10 * p;
}
function drawSpectrum(bins) {
  const W = spec.width, H = spec.height; if (!W) return;
  const w = Math.round(W / dpr);
  const cols = columns(bins, w);
  if (!smooth || smooth.length !== w) smooth = Float32Array.from(cols);
  for (let i = 0; i < w; i++) smooth[i] += (cols[i] - smooth[i]) * 0.45;
  const c = sctx; c.setTransform(dpr, 0, 0, dpr, 0, 0);
  const h = H / dpr, axisH = 18, ph = h - axisH;
  c.clearRect(0, 0, w, h);
  const lo = S.dbMin, hi = S.dbMax + 6, yOf = (db) => ph - ((db - lo) / (hi - lo)) * ph;
  // grid
  c.font = '10px ui-monospace, Menlo, Consolas, monospace'; c.textBaseline = 'middle';
  c.strokeStyle = '#1a1e13'; c.fillStyle = '#5a6150'; c.lineWidth = 1;
  for (let db = Math.ceil(lo / 10) * 10; db < hi; db += 10) {
    const y = Math.round(yOf(db)) + 0.5; c.beginPath(); c.moveTo(0, y); c.lineTo(w, y); c.stroke(); c.fillText(db, 4, y - 6);
  }
  const [vlo, span] = viewRange();
  const st = niceStep(span, Math.max(3, w / 110));
  c.textAlign = 'center'; c.textBaseline = 'alphabetic';
  const dec = st >= 1e6 ? 0 : st >= 1e5 ? 1 : st >= 1e4 ? 2 : st >= 1e3 ? 3 : 4;
  for (let f = Math.ceil(vlo / st) * st; f < vlo + span; f += st) {
    const x = Math.round(((f - vlo) / span) * w) + 0.5;
    c.beginPath(); c.moveTo(x, 0); c.lineTo(x, ph); c.stroke();
    c.fillText((f / 1e6).toFixed(dec), x, h - 5);
  }
  c.textAlign = 'left';
  // passband
  const r = S.radio;
  if (r) {
    const [a, b] = passEdges(r);
    const xa = ((a - vlo) / span) * w, xb = ((b - vlo) / span) * w;
    c.fillStyle = 'rgba(155,189,74,0.07)'; c.fillRect(xa, 0, Math.max(1, xb - xa), ph);
    const xf = ((r.freq - vlo) / span) * w;
    c.strokeStyle = 'rgba(155,189,74,0.8)'; c.beginPath(); c.moveTo(xf + 0.5, 0); c.lineTo(xf + 0.5, ph); c.stroke();
    if (r.squelch > -120) {
      // squelch is channel power; show it as a dashed reference on the spectrum scale
      const ys = yOf(r.squelch - 10 * Math.log10(Math.max(1, r.bw / (S.rate / bins.length))));
      if (ys > 0 && ys < ph) { c.setLineDash([3, 4]); c.strokeStyle = 'rgba(251,191,36,.35)'; c.beginPath(); c.moveTo(xa, ys); c.lineTo(xb, ys); c.stroke(); c.setLineDash([]); }
    }
  }
  // trace
  const grad = c.createLinearGradient(0, 0, 0, ph);
  grad.addColorStop(0, 'rgba(155,189,74,0.28)'); grad.addColorStop(1, 'rgba(155,189,74,0.0)');
  c.beginPath(); c.moveTo(0, ph);
  for (let x = 0; x < w; x++) c.lineTo(x, Math.max(0, yOf(smooth[x])));
  c.lineTo(w, ph); c.closePath(); c.fillStyle = grad; c.fill();
  c.beginPath();
  for (let x = 0; x < w; x++) { const y = Math.max(0, yOf(smooth[x])); x ? c.lineTo(x, y) : c.moveTo(x, y); }
  c.strokeStyle = '#c8dd8f'; c.lineWidth = 1; c.stroke();
  c.fillStyle = '#5a6150'; c.textAlign = 'right';
  c.fillText(`${S.zoom > 1 ? '×' + S.zoom + '  ' : ''}${(S.rate / 1e6).toFixed(3)} MS/s`, w - 6, 12);
  c.textAlign = 'left';
}
function passEdges(r) {
  if (r.mode === 'USB') return [r.freq, r.freq + r.bw];
  if (r.mode === 'LSB') return [r.freq - r.bw, r.freq];
  return [r.freq - r.bw / 2, r.freq + r.bw / 2];
}
function drawPass() {
  const r = S.radio, p = $('#pass'); if (!r || !S.rate) return;
  const [vlo, span] = viewRange(), w = wf.clientWidth;
  const [a, b] = passEdges(r);
  const xa = ((a - vlo) / span) * w, xb = ((b - vlo) / span) * w;
  p.style.left = xa + 'px'; p.style.width = Math.max(1, xb - xa) + 'px';
}

// mouse on scope: click = tune, wheel = zoom, drag = pan (zoomed) / retune (zoom 1)
(function scopeMouse() {
  let down = null;
  const fAt = (el, x) => { const [lo, span] = viewRange(); return lo + (x / el.clientWidth) * span; };
  const zoomAt = (el, x, zin) => {
    const fm = fAt(el, x), z = Math.max(1, Math.min(32, zin ? S.zoom * 2 : S.zoom / 2));
    if (z === S.zoom) return;
    S.zoom = z; const span = S.rate / z;
    S.viewCenter = z === 1 ? null : fm - (x / el.clientWidth) * span + span / 2;
    map = null; smooth = null; drawPass();
  };
  window.scopeZoom = (zin) => zoomAt(wf, wf.clientWidth / 2, zin);  // the +/- buttons (touch screens)
  for (const el of [spec, wf]) {
    // pointer events: the same code handles mouse, pen and touch (tap = tune, horizontal drag = pan)
    el.addEventListener('pointerdown', (e) => {
      if (e.button) return;
      down = { x: e.clientX, y: e.clientY, vc: S.viewCenter ?? S.center, moved: false, el, id: e.pointerId };
    });
    el.addEventListener('wheel', (e) => {
      e.preventDefault();
      const rect = el.getBoundingClientRect();
      zoomAt(el, e.clientX - rect.left, e.deltaY < 0);
    }, { passive: false });
  }
  window.addEventListener('pointermove', (e) => {
    if (!down || e.pointerId !== down.id) return;
    const dx = e.clientX - down.x; if (Math.abs(dx) > 6) down.moved = true;
    if (down.moved && S.zoom > 1) {
      S.viewCenter = down.vc - (dx / down.el.clientWidth) * (S.rate / S.zoom); map = null; drawPass();
    }
  });
  window.addEventListener('pointercancel', () => { down = null; });  // the browser took over (page scroll)
  window.addEventListener('pointerup', (e) => {
    if (!down || e.pointerId !== down.id) return; const d = down; down = null;
    const rect = d.el.getBoundingClientRect();
    if (!d.moved) {
      const f = fAt(d.el, e.clientX - rect.left), st = S.step || 1000;
      setFreq(Math.round(f / st) * st);
    } else if (S.zoom === 1) {
      const dx = e.clientX - d.x; send({ t: 'set', center: Math.round(S.center - (dx / d.el.clientWidth) * S.rate) });
    }
  });
})();

/* ------------------------------------------------------------------ radio: saved lists (made on the Scan page) */
S.channels = []; S.survey = { active: false }; S.presets = [];
function renderPresets() { scanPresets(); }
function lsSource() {
  const v = $('#ls-pick').value || '__found';
  if (v === '__found') return S.channels;
  const l = (S.lists || []).find((x) => x.name === v);
  return l ? l.items : [];
}
function lsOptions() {
  const lists = (S.lists || []).slice().sort((a, b) => b.created - a.created);
  const cur = $('#ls-pick').value;
  const def = cur || (lists.length ? lists[0].name : '__found');
  opts($('#ls-pick'), [...lists.map((l) => [l.name, `${l.name} · ${l.items.length}`]), ['__found', `Latest scan results · ${S.channels.length}`]], def);
}
function lsFiltered() {
  const q = $('#ls-filter').value.trim().toLowerCase();
  const src = lsSource().filter((c) => c.mode !== 'DTV').slice().sort((a, b) => a.freq - b.freq);
  return q ? src.filter((c) => `${mhz(c.freq)} ${c.name || ''} ${c.band || ''} ${c.mode}`.toLowerCase().includes(q)) : src;
}
const ago = (t) => {
  const s = Date.now() / 1000 - t;
  return s < 60 ? Math.round(s) + 's' : s < 3600 ? Math.round(s / 60) + 'm' : s < 86400 ? Math.round(s / 3600) + 'h' : Math.round(s / 86400) + 'd';
};
function lsRender() {
  lsOptions();
  const list = lsFiltered();
  $('#ls-count').textContent = list.length;
  const cur = S.radio ? S.radio.freq : 0;
  const html = list.map((c) => {
    const pct = Math.max(4, Math.min(100, (((c.peak ?? c.snr) || 0) / 40) * 100));
    return `<li data-f="${c.freq}" class="${c.freq === cur ? 'cur' : ''}" title="${esc(c.band || '')}${c.snr != null ? ` · SNR ${c.snr} dB` : ''}${c.hits ? ` · heard ${c.hits}×` : ''}${c.last ? ` · last ${ago(c.last)} ago` : ''}">
      <span class="f">${mhz(c.freq, 4)}</span><span class="n">${esc(c.name) || '<span style="opacity:.55">' + esc(c.band || '') + '</span>'}</span>
      ${c.snr != null ? `<span class="sig"><i style="width:${pct}%"></i></span>` : ''}<span class="m">${c.mode}</span>
      <button class="x star" data-star="${c.freq}" title="Bookmark">★</button></li>`;
  }).join('');
  const ul = $('#ls-items');
  if (ul.dataset.h !== html) {
    ul.innerHTML = html || '<div class="empty">This list is empty. Make one on the Scan page.</div>';
    ul.dataset.h = html;
  }
}
$('#ls-pick').onchange = () => { $('#ls-items').dataset.h = ''; lsRender(); };
$('#ls-filter').oninput = () => lsRender();
function tuneChannel(c) {
  if (!c) return;
  if (c.mode === 'DTV') return toast('Digital TV (ATSC) can be identified but not watched with an RTL-SDR.');
  if (S.mode !== 'radio') return;
  send({ t: 'set', freq: c.freq, mode: c.mode, bw: c.bw || S.modes[c.mode] });
  if (S.radio) { S.radio.freq = c.freq; renderFreq(); }
  lsRender();
  const li = document.querySelector(`#ls-items li[data-f="${c.freq}"]`); if (li) li.scrollIntoView({ block: 'nearest' });
}
function surf(dir) {
  const list = lsFiltered(); if (!list.length || !S.radio) return;
  const f = S.radio.freq;
  const c = dir > 0 ? (list.find((x) => x.freq > f) || list[0]) : ([...list].reverse().find((x) => x.freq < f) || list[list.length - 1]);
  tuneChannel(c);
}
$('#ls-prev').onclick = () => surf(-1);
$('#ls-next').onclick = () => surf(1);
document.addEventListener('keydown', (e) => {
  if (S.view !== 'radio' || e.target.matches('input,select')) return;
  if (e.key === ']' || e.key === 'PageDown') { surf(1); e.preventDefault(); }
  if (e.key === '[' || e.key === 'PageUp') { surf(-1); e.preventDefault(); }
});
$('#ls-items').addEventListener('click', (e) => {
  const d = e.target.dataset;
  const src = lsSource();
  if (d.star) {
    const c = src.find((x) => x.freq === +d.star); if (!c) return;
    const name = prompt('Bookmark name', c.name || `${mhz(c.freq, 3)} ${c.mode}`); if (name === null) return;
    return send({ t: 'bookmarks', list: [...S.bookmarks, { name, freq: c.freq, mode: c.mode, bw: c.bw }].sort((a, b) => a.freq - b.freq) });
  }
  const li = e.target.closest('li'); if (li) tuneChannel(src.find((x) => x.freq === +li.dataset.f));
});
setInterval(() => { if (S.view === 'radio') { $('#ls-items').dataset.h = ''; lsRender(); } }, 15000);

/* ------------------------------------------------------------------ bookmarks */
$$('#v-radio .tabs button').forEach((b) => (b.onclick = () => {
  $$('#v-radio .tabs button').forEach((x) => x.classList.toggle('active', x === b));
  $$('#v-radio .side .pane').forEach((p) => p.classList.toggle('active', p.id === 'p-' + b.dataset.side));
}));
function renderBookmarks() {
  $('#bmlist').innerHTML = S.bookmarks.map((b, i) => `<li data-i="${i}"><span class="f">${mhz(b.freq, 3)}</span><span class="n">${esc(b.name)}</span><span class="m">${b.mode}</span><button class="x" data-del="${i}">✕</button></li>`).join('') || '<div class="empty">No bookmarks</div>';
}
$('#bmlist').addEventListener('click', (e) => {
  const del = e.target.dataset.del;
  if (del !== undefined) { const l = S.bookmarks.filter((_, i) => i !== +del); send({ t: 'bookmarks', list: l }); return; }
  const li = e.target.closest('li'); if (!li) return;
  const b = S.bookmarks[+li.dataset.i];
  if (S.view !== 'radio' || S.mode !== 'radio') return;
  send({ t: 'set', freq: b.freq, mode: b.mode, bw: b.bw });
});
$('#bm-add').onclick = () => {
  const r = S.radio; if (!r) return;
  const name = prompt('Bookmark name', `${mhz(r.freq, 3)} ${r.mode}`); if (name === null) return;
  send({ t: 'bookmarks', list: [...S.bookmarks, { name, freq: r.freq, mode: r.mode, bw: r.bw }].sort((a, b) => a.freq - b.freq) });
};

/* ------------------------------------------------------------------ ADS-B */
let radarZoom = 1, selHex = null;
function renderStation() {
  if (!editing($('#st-lat'))) $('#st-lat').value = S.station.lat ?? '';
  if (!editing($('#st-lon'))) $('#st-lon').value = S.station.lon ?? '';
  if (!editing($('#set-lat'))) $('#set-lat').value = S.station.lat ?? '';
  if (!editing($('#set-lon'))) $('#set-lon').value = S.station.lon ?? '';
  adsbStation();
}
function renderAdsbCtl() {
  const g = S.adsbCfg.gain;
  opts($('#a-gain'), [['auto', 'Auto'], ...R820T_GAINS.map((x) => [x, x.toFixed(1) + ' dB'])], g == null ? 'auto' : g);
}
$('#a-gain').onchange = (e) => send({ t: 'adsb_set', gain: e.target.value === 'auto' ? null : +e.target.value });
$('#st-save').onclick = () => send({ t: 'station', lat: $('#st-lat').value, lon: $('#st-lon').value });
$('#st-geo').onclick = () => {
  if (!navigator.geolocation) return toast('Geolocation not available');
  navigator.geolocation.getCurrentPosition(
    (p) => { $('#st-lat').value = p.coords.latitude.toFixed(4); $('#st-lon').value = p.coords.longitude.toFixed(4); $('#st-save').click(); },
    () => toast('Location unavailable (browsers need https or localhost)'));
};
$('#radar').addEventListener('wheel', (e) => { e.preventDefault(); radarZoom *= e.deltaY < 0 ? 0.8 : 1.25; radarZoom = Math.max(0.05, Math.min(20, radarZoom)); drawRadar(); }, { passive: false });
$('#a-tbl tbody').addEventListener('click', (e) => {
  const tr = e.target.closest('tr'); if (!tr) return;
  selHex = selHex === tr.dataset.hex ? null : tr.dataset.hex; renderAdsb();
  const a = (S.adsb?.aircraft || []).find((x) => x.hex === selHex);
  if (a && a.lat != null && AM.map && AM.view === 'map') AM.map.panTo([a.lat, a.lon]);
});

const altColor = (alt) => {
  if (alt === 'ground') return '#979e88';
  const a = Math.max(0, Math.min(40000, +alt || 0)) / 40000;
  return `hsl(${Math.round(28 + a * 200)}, 85%, ${Math.round(62 - a * 6)}%)`;
};
function renderAdsb() {
  const d = S.adsb; if (!d) return;
  const ac = d.aircraft;
  $('#a-count').textContent = ac.length;
  $('#a-pos').textContent = ac.filter((a) => a.lat != null).length;
  $('#a-rate').textContent = d.rate;
  $('#a-range').textContent = d.max_range ? d.max_range : '—';
  $('#a-empty').hidden = ac.length > 0;
  const sorted = [...ac].sort((a, b) => (a.dist ?? 1e9) - (b.dist ?? 1e9) || (b.rssi ?? -99) - (a.rssi ?? -99));
  const n = (v, f = (x) => x) => (v == null ? '<span style="color:#41483a">—</span>' : f(v));
  $('#a-tbl tbody').innerHTML = sorted.map((a) => `<tr data-hex="${a.hex}" class="${a.hex === selHex ? 'sel' : ''}">
    <td style="color:${altColor(a.alt)}">${esc(a.flight) || '<span style="color:#41483a">——</span>'}</td><td>${a.hex}</td>
    <td>${n(a.alt, (x) => (x === 'ground' ? 'GND' : x.toLocaleString()))}</td><td>${n(a.gs, Math.round)}</td>
    <td>${n(a.track, (x) => Math.round(x) + '°')}</td><td>${n(a.dist)}</td><td>${n(a.rssi, (x) => x.toFixed(1))}</td></tr>`).join('');
  drawRadar();
  renderAdsbMap();
}
function drawRadar() {
  const cv = $('#radar'); if (S.view !== 'adsb' || !cv.clientWidth) return;
  const W = cv.clientWidth, H = cv.clientHeight, r = window.devicePixelRatio || 1;
  cv.width = W * r; cv.height = H * r;
  const c = cv.getContext('2d'); c.setTransform(r, 0, 0, r, 0, 0);
  c.fillStyle = '#090a07'; c.fillRect(0, 0, W, H);
  const ac = (S.adsb?.aircraft || []).filter((a) => a.lat != null);
  let lat0 = S.station.lat, lon0 = S.station.lon;
  if (lat0 == null && ac.length) { lat0 = ac.reduce((s, a) => s + a.lat, 0) / ac.length; lon0 = ac.reduce((s, a) => s + a.lon, 0) / ac.length; }
  const cx = W / 2, cy = H / 2, R = Math.min(W, H) / 2 - 24;
  const k = Math.cos(((lat0 || 0) * Math.PI) / 180);
  const proj = (la, lo) => [(lo - lon0) * k * 60, (la - lat0) * 60];
  let maxd = 20;
  for (const a of ac) { const [x, y] = proj(a.lat, a.lon); maxd = Math.max(maxd, Math.hypot(x, y)); }
  const range = niceStep(maxd * 1.1 * radarZoom, 1) || 25, sc = R / range;
  // rings
  c.strokeStyle = '#1b1f14'; c.fillStyle = '#474e3d'; c.font = '10px ui-monospace, Menlo, monospace'; c.lineWidth = 1;
  for (let i = 1; i <= 4; i++) { c.beginPath(); c.arc(cx, cy, (R * i) / 4, 0, 7); c.stroke(); c.fillText(`${+((range * i) / 4).toFixed(1)} nm`, cx + 4, cy - (R * i) / 4 - 4); }
  c.beginPath(); c.moveTo(cx - R, cy); c.lineTo(cx + R, cy); c.moveTo(cx, cy - R); c.lineTo(cx, cy + R); c.stroke();
  c.fillStyle = '#646b58'; c.textAlign = 'center'; c.fillText('N', cx, cy - R - 8); c.textAlign = 'left';
  if (lat0 == null) { c.fillStyle = '#646b58'; c.textAlign = 'center'; c.fillText('No positions yet — set your receiver location for range/distance', cx, cy + R / 2); c.textAlign = 'left'; return; }
  if (S.station.lat != null) { c.fillStyle = '#9bbd4a'; c.beginPath(); c.arc(cx, cy, 3, 0, 7); c.fill(); }
  for (const a of ac) {
    const col = altColor(a.alt);
    if (a.trail && a.trail.length > 1) {
      c.strokeStyle = col; c.globalAlpha = 0.35; c.beginPath();
      a.trail.forEach(([la, lo], i) => { const [x, y] = proj(la, lo); i ? c.lineTo(cx + x * sc, cy - y * sc) : c.moveTo(cx + x * sc, cy - y * sc); });
      c.stroke(); c.globalAlpha = 1;
    }
    const [x, y] = proj(a.lat, a.lon), px = cx + x * sc, py = cy - y * sc;
    c.save(); c.translate(px, py); c.rotate((((a.track || 0) * Math.PI) / 180));
    c.fillStyle = col; c.beginPath(); c.moveTo(0, -7); c.lineTo(4.5, 5); c.lineTo(0, 3); c.lineTo(-4.5, 5); c.closePath(); c.fill();
    c.restore();
    if (a.hex === selHex) { c.strokeStyle = '#fff'; c.beginPath(); c.arc(px, py, 11, 0, 7); c.stroke(); }
    c.fillStyle = '#b8bea9'; c.fillText(a.flight || a.hex, px + 9, py - 2);
    c.fillStyle = '#686f5c';
    if (a.alt != null) c.fillText(a.alt === 'ground' ? 'GND' : 'FL' + String(Math.round(a.alt / 100)).padStart(3, '0'), px + 9, py + 10);
  }
}

/* ------------------------------------------------------------------ GPS */
(function initBars() {
  $('#g-bars').innerHTML = Array.from({ length: 32 }, (_, i) => `<div class="b" id="prn${i + 1}"><i style="height:0"></i><span>${i + 1}</span></div>`).join('') +
    '<div class="thr" id="g-thr"></div>';
})();
const GMAX = 6;
const fmtDur = (s) => (s == null ? '—' : s < 60 ? s + 's' : s < 3600 ? `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s` : `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`);
function renderGpsCtl() {
  $('#g-bias').checked = !!S.gpsCfg.biast;
  const g = S.gpsCfg.gain;
  opts($('#g-gain'), [['auto', 'Auto'], ...R820T_GAINS.map((x) => [x, x.toFixed(1) + ' dB'])], g == null ? 'auto' : g);
  const eng = S.gpsCfg.engine || 'fix';
  $$('#g-engine button').forEach((b) => b.classList.toggle('active', b.dataset.v === eng));
}
$('#g-bias').onchange = (e) => send({ t: 'gps_set', biast: e.target.checked });
$('#g-gain').onchange = (e) => send({ t: 'gps_set', gain: e.target.value === 'auto' ? null : +e.target.value });
$('#g-engine').addEventListener('click', (e) => {
  const v = e.target.dataset.v; if (!v) return;
  S.gpsCfg.engine = v; renderGpsCtl(); S.gps = null; S.gnss = null;
  send({ t: 'gps_set', engine: v });
});
$('#g-use').onclick = () => {
  const f = S.gnss && S.gnss.fix; if (!f) return;
  send({ t: 'station', lat: f.lat.toFixed(5), lon: f.lon.toFixed(5) });
  toast('Receiver location set from GPS');
};
function setBars(vals, thr, max, label) {
  // vals: {prn: {v, on, seen, title}}
  const H = $('#g-bars').clientHeight - 20;
  const t = $('#g-thr'); t.style.bottom = (thr / max) * H + 'px'; t.dataset.l = label;
  for (let p = 1; p <= 32; p++) {
    const el = $('#prn' + p), s = vals[p] || { v: 0 };
    el.classList.toggle('on', !!s.on); el.classList.toggle('seen', !s.on && !!s.seen);
    el.querySelector('i').style.height = Math.max(0, Math.min(1, s.v / max)) * 100 + '%';
    el.title = s.title || `PRN ${p}`;
  }
}
function renderGps() {
  const g = S.gps; if (!g) return;
  if ((S.gpsCfg.engine || 'fix') === 'fix' && S.gnss) return; // receiver view takes precedence
  const vals = {};
  for (const s of g.sats) vals[s.prn] = { v: s.metric - 1, on: s.detected, seen: s.ago != null && s.ago < 120, title: `PRN ${s.prn}: metric ${s.metric}, Doppler ${s.doppler} Hz` };
  setBars(vals, 1.0, GMAX - 1, 'threshold');
  $('#g-status').className = 'pill ' + (g.count ? 'tracking' : 'searching');
  $('#g-status').textContent = g.count ? 'satellites in view' : 'searching';
  $('#g-count').textContent = g.count; $('#g-count-l').textContent = 'acquired';
  $('#g-used').textContent = '—'; $('#g-time').textContent = g.elapsed + 's'; $('#g-time-l').textContent = 'per search';
  $('#g-coords').textContent = 'Quick sky check'; $('#g-coords').className = 'coords dim';
  $('#g-kv').innerHTML = ''; $('#g-use').disabled = true;
  $('#g-hint').textContent = 'Switch to "Position fix" to compute your location.';
  $('#g-tbl thead').innerHTML = '<tr><th>PRN</th><th>Metric</th><th>SNR dB</th><th>Doppler Hz</th><th>Code phase</th><th>Last seen</th></tr>';
  const rows = g.sats.filter((s) => s.detected || (s.ago != null && s.ago < 300)).sort((a, b) => b.metric - a.metric);
  $('#g-tbl tbody').innerHTML = rows.map((s) => `<tr style="${s.detected ? '' : 'opacity:.5'}"><td>${s.prn}</td><td>${s.metric}</td><td>${s.snr}</td><td>${s.doppler > 0 ? '+' : ''}${s.doppler}</td><td>${s.code_phase}</td><td>${s.detected ? 'now' : s.ago + ' s ago'}</td></tr>`).join('') ||
    '<tr><td colspan="6" style="color:var(--muted);font-family:inherit">No satellites yet. Searching every few seconds…</td></tr>';
  $('#g-note').textContent = 'Fast check of which GPS satellites are visible (FFT acquisition, no tracking). Useful for aiming the antenna.';
  drawSky([]);
}
function renderGnss() {
  const g = S.gnss; if (!g || S.gpsCfg.engine === 'acq') return;
  const st = { searching: 'searching', tracking: 'tracking', fix: '3D fix' }[g.status];
  $('#g-status').className = 'pill ' + g.status; $('#g-status').textContent = st;
  $('#g-count').textContent = g.channels.length; $('#g-count-l').textContent = 'tracked';
  $('#g-used').textContent = g.fix_fresh ? (g.gga.used || g.fix.n || '—') : '—';
  $('#g-time').textContent = fmtDur(g.uptime); $('#g-time-l').textContent = 'running';
  const f = g.fix;
  const c = $('#g-coords');
  if (f) {
    const ns = f.lat >= 0 ? 'N' : 'S', ew = f.lon >= 0 ? 'E' : 'W';
    c.textContent = `${Math.abs(f.lat).toFixed(5)}° ${ns}  ${Math.abs(f.lon).toFixed(5)}° ${ew}`;
    c.className = 'coords' + (g.fix_fresh ? '' : ' dim');
  } else { c.textContent = 'No fix yet'; c.className = 'coords dim'; }
  const kv = (k, v) => `<div>${k}<b>${v}</b></div>`;
  $('#g-kv').innerHTML = kv('Altitude', f ? f.alt.toFixed(0) + ' m' : '—') + kv('HDOP', g.gga.hdop ?? '—') +
    kv('UTC', f ? esc(f.time.split(' ').slice(-1)[0].split('.')[0]) : '—') + kv('First fix', g.first_fix != null ? fmtDur(g.first_fix) : '—');
  $('#g-use').disabled = !f;
  let hint;
  if (g.realtime < 0.9 && g.uptime > 15) hint = `⚠ CPU can't keep up (${Math.round(g.realtime * 100)}% of real time). Try GPS_RATE=1200000 / fewer GPS_CHANNELS.`;
  else if (g.status === 'searching') hint = g.uptime < 60 ? 'Looking for satellites… needs an active GPS antenna with open sky (enable Bias-T to power it).'
    : 'No satellites yet. Check the antenna is active, powered (Bias-T) and can see the sky — indoors usually fails.';
  else if (g.status === 'tracking') {
    const nav = g.channels.filter((x) => x.sub.length).length;
    hint = `Tracking ${g.channels.length} satellite${g.channels.length === 1 ? '' : 's'}; ${nav} sending navigation data. A fix needs 4+ satellites with ephemeris (~30–60 s each).`;
  } else hint = `Fix from ${g.gga.used || f.n || '?'} satellites.`;
  $('#g-hint').textContent = hint;
  // bars: C/N0 per PRN
  const vals = {};
  for (const ch of g.channels) vals[ch.prn] = { v: (ch.cn0 ?? 25) - 20, on: true, title: `PRN ${ch.prn}: C/N0 ${ch.cn0 ?? '…'} dB-Hz, tracked ${fmtDur(ch.secs)}` };
  for (const s of g.sky) if (!vals[s.prn] && s.snr) vals[s.prn] = { v: s.snr - 20, seen: true, title: `PRN ${s.prn}: ${s.snr} dB-Hz` };
  setBars(vals, 15, 35, '35 dB-Hz');
  $('#g-tbl thead').innerHTML = '<tr><th>Ch</th><th>PRN</th><th>C/N0 dB-Hz</th><th>Tracked</th><th>Nav subframes</th></tr>';
  $('#g-tbl tbody').innerHTML = g.channels.map((x) => `<tr><td>${x.ch}</td><td>${x.prn}</td><td>${x.cn0 ?? '…'}</td><td>${fmtDur(x.secs)}</td><td>${x.sub.join(' ') || '—'}</td></tr>`).join('') ||
    '<tr><td colspan="5" style="color:var(--muted);font-family:inherit">No satellites tracked yet.</td></tr>';
  $('#g-note').textContent = `GNSS-SDR software receiver · GPS L1 C/A · ${(g.rate / 1e6).toFixed(3)} MS/s` +
    (g.dropped ? ` · ${g.dropped} sample blocks dropped` : '') + '. Time to first fix is typically 1–3 minutes with a good antenna.';
  drawSky(g.sky);
}
function drawSky(sky) {
  const cv = $('#g-sky'); if (S.view !== 'gps' || !cv.clientWidth) return;
  const W = cv.clientWidth, r = window.devicePixelRatio || 1;
  cv.width = W * r; cv.height = W * r;
  const c = cv.getContext('2d'); c.setTransform(r, 0, 0, r, 0, 0);
  const cx = W / 2, cy = W / 2, R = W / 2 - 18;
  c.strokeStyle = '#22271a'; c.fillStyle = '#5a6150'; c.font = '10px ui-monospace, Menlo, monospace'; c.textAlign = 'center';
  for (const e of [0, 30, 60]) { c.beginPath(); c.arc(cx, cy, R * (1 - e / 90), 0, 7); c.stroke(); }
  c.beginPath(); c.moveTo(cx - R, cy); c.lineTo(cx + R, cy); c.moveTo(cx, cy - R); c.lineTo(cx, cy + R); c.stroke();
  c.fillText('N', cx, cy - R - 5); c.fillText('S', cx, cy + R + 13); c.fillText('E', cx + R + 9, cy + 3); c.fillText('W', cx - R - 9, cy + 3);
  if (!sky.length) { c.fillStyle = '#41483a'; c.fillText('sky view after first ephemeris', cx, cy + R / 2); return; }
  const tracked = new Set((S.gnss?.channels || []).map((x) => x.prn));
  for (const s of sky) {
    const rr = R * (1 - s.el / 90), a = (s.az * Math.PI) / 180;
    const x = cx + rr * Math.sin(a), y = cy - rr * Math.cos(a);
    c.fillStyle = tracked.has(s.prn) ? '#9bbd4a' : '#434a35';
    c.beginPath(); c.arc(x, y, 9, 0, 7); c.fill();
    c.fillStyle = tracked.has(s.prn) ? '#11160a' : '#c9d1d9'; c.fillText(s.prn, x, y + 3.5);
  }
}

/* ------------------------------------------------------------------ SCAN page */
const SC = { begin: null, wins: [], cur: -1, run: new Map(), sort: { k: 'freq', d: 1 }, wasActive: false, elRef: null };
S.lists = [];
const tstamp = () => new Date().toLocaleTimeString([], { hour12: false });
const fMHz = (f, d = 4) => (f / 1e6).toFixed(d);
const fShort = (f) => (f >= 100e6 ? fMHz(f, 0) : f >= 10e6 ? fMHz(f, 1) : fMHz(f, 2)) + ' MHz';
function scanLog(html, cls = '') {
  const el = $('#sc-log');
  const stick = el.scrollTop + el.clientHeight >= el.scrollHeight - 30;
  const d = document.createElement('div'); d.className = cls; d.innerHTML = html;
  el.appendChild(d);
  while (el.childElementCount > 1500) el.firstChild.remove();
  if (stick) el.scrollTop = el.scrollHeight;
}
function scanPresets() {
  const list = S.presets.filter((p) => p.id !== 'all').map((p) => [p.id, p.label + (p.hf && !S.hf ? ' (HF – needs V4)' : '')]);
  opts($('#sc-preset'), list, $('#sc-preset').value || 'fm');
  if (Object.keys(S.modes).length) opts($('#sc-mode'), Object.keys(S.modes).map((m) => [m, m]), $('#sc-mode').value || 'NFM');
}
function scanStart(preset, custom) {
  const msg = { t: 'survey', action: 'start', preset, thr: +$('#sc-thr').value, repeat: $('#sc-rep').checked };
  if (custom) msg.custom = custom;
  send(msg);
}
$('#sc-all').onclick = () => (S.survey.active ? send({ t: 'survey', action: 'stop' }) : scanStart('all'));
$('#sc-go').onclick = () => scanStart($('#sc-preset').value);
$('#sc-custom-t').onclick = () => { const r = $('#sc-custom'); r.hidden = !r.hidden; $('#sc-custom-t').classList.toggle('on', !r.hidden); };
$('#sc-range').onclick = () => scanStart('custom', {
  start: Math.round(+$('#sc-start').value * 1e6), stop: Math.round(+$('#sc-stop-f').value * 1e6),
  step: Math.round(+$('#sc-step').value * 1e3), mode: $('#sc-mode').value, bw: S.modes[$('#sc-mode').value] });
$('#sc-stop').onclick = () => send({ t: 'survey', action: 'stop' });
$('#sc-thr').oninput = (e) => { $('#sc-thrv').textContent = e.target.value + ' dB'; };
$('#sc-clearlog').onclick = () => { $('#sc-log').innerHTML = ''; };
$('#sc-filter').oninput = () => scanRenderTable();
$('#sc-save').onclick = () => {
  const name = $('#sc-name').value.trim();
  if (!name) { $('#sc-name').focus(); return toast('Give the list a name'); }
  if (S.lists.some((l) => l.name === name) && !confirm(`Replace the saved list “${name}”?`)) return;
  send({ t: 'lists', action: 'save', name, source: $('#sc-src').value });
};

function scanOnBegin(m) {
  SC.begin = m; SC.cur = -1; SC.run = new Map();
  SC.wins = m.windows_list.map(([lo, hi]) => ({ lo, hi, noise: null, hits: [], done: false }));
  $('#sc-axis-lo').textContent = fShort(m.lo); $('#sc-axis-hi').textContent = fShort(m.hi);
  $('#sc-range-l').textContent = `${m.windows} step${m.windows > 1 ? 's' : ''} · ${m.kind === 'grid' ? 'checking listed channels' : 'looking for any signal'}`;
  scanLog(`${tstamp()} ▶ ${esc(m.label)} · ${fMHz(m.lo, 3)}–${fMHz(m.hi, 3)} MHz · ${m.windows} steps · ` +
    `≥${m.thr} dB above noise · ${(m.rate / 1e6).toFixed(3)} MS/s · FFT ${m.fft} (${(m.rate / m.fft / 1e3).toFixed(2)} kHz bins)`, 's');
  scanRenderTable(); drawScanOverview();
}
function scanOnWin(m) {
  if (!SC.begin || SC.wins.length !== m.n) return;
  const w = SC.wins[m.i]; if (!w) return;
  if (m.pass > 0 && w.done) w.hits = w.hits.filter((h) => !m.hits.some((x) => x.freq === h.freq));
  w.noise = m.noise; w.done = true; w.hits.push(...m.hits); SC.cur = m.i;
  for (const h of m.hits) {
    const prev = SC.run.get(h.freq);
    SC.run.set(h.freq, { ...h, new: (prev && prev.new) || h.new });
  }
  const rej = (m.rej.narrow || 0) + (m.rej.spur || 0);
  if (m.hits.length || $('#sc-quiet').checked) {
    const nn = m.hits.filter((h) => h.new).length;
    scanLog(`${tstamp()} #${m.i + 1}/${m.n}${m.pass ? ` (pass ${m.pass + 1})` : ''} ${fMHz(m.lo, 3)}–${fMHz(m.hi, 3)} · noise ${m.noise.toFixed(0)} dB · ${m.ms} ms · ` +
      (m.hits.length ? `<b>${m.hits.length} signal${m.hits.length > 1 ? 's' : ''}</b>${nn ? ` (${nn} new)` : ''}` : 'quiet') +
      (rej ? ` · ignored ${m.rej.narrow ? m.rej.narrow + ' carrier' + (m.rej.narrow > 1 ? 's' : '') : ''}${m.rej.narrow && m.rej.spur ? ', ' : ''}${m.rej.spur ? m.rej.spur + ' spur' + (m.rej.spur > 1 ? 's' : '') : ''}` : ''),
      m.hits.length ? '' : 'q');
  }
  for (const h of m.hits) {
    scanLog(`   ${h.new ? '<span class="h">+ new</span>' : '  seen'}  ${fMHz(h.freq)} MHz ${h.mode} · ${h.snr.toFixed(1)} dB` +
      `${h.width ? ` · ~${Math.round(h.width / 1000)} kHz wide` : ''}${h.name ? ' · ' + esc(h.name) : ''}`, h.new ? 'h' : '');
  }
  if (S.survey) { S.survey.run_count = m.run_count; S.survey.run_new = m.run_new; S.survey.window = m.i + 1; S.survey.progress = (m.i + 1) / m.n; }
  if (S.view === 'scan') { drawScanOverview(); scanRenderTableSoon(); scanRenderStats(); }
}
function scanOnSurvey(m) {
  if (SC.wasActive && !m.active) {
    const rj = m.rejected || {};
    scanLog(`${tstamp()} ■ ${m.passes ? 'Finished' : 'Stopped'} ${esc(m.label)} in ${fmtDur(Math.round(m.elapsed))}` +
      `${m.passes > 1 ? ` (${m.passes} passes)` : ''}: ${m.run_count} signals, ${m.run_new} new · ignored ${rj.narrow || 0} carriers, ${rj.spur || 0} spurs`, 's');
    if (!$('#sc-name').value) $('#sc-name').value = `${m.label} ${new Date().toLocaleDateString()} ${new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
  }
  SC.wasActive = !!m.active;
  SC.elRef = { el: m.elapsed || 0, at: Date.now() };
  scanRenderStats(m);
  if (!m.active) drawScanOverview();
}
function scanRenderStats(m = S.survey) {
  if (!m) return;
  const running = !!m.active, done = !running && m.run_count != null && m.label;
  const st = $('#sc-state');
  st.className = 'pill ' + (running ? 'tracking' : done ? 'fix' : '');
  st.textContent = running ? (m.repeat ? 'watching' : 'scanning') : done ? 'done' : 'idle';
  $('#sc-what').textContent = m.label ? m.label + (m.repeat && running ? ` · pass ${m.passes + 1}` : '') : 'Ready';
  const pct = running ? Math.round((m.progress || 0) * 100) : done ? 100 : 0;
  $('#sc-pct').textContent = running || done ? pct + '%' : '';
  $('#sc-pbar').style.width = pct + '%';
  const rj = m.rejected || {}, rej = (rj.narrow || 0) + (rj.spur || 0);
  if (running || done) {
    const parts = [];
    if (running) parts.push(`step <b>${m.window}</b> of ${m.windows}`);
    parts.push(`<b>${fmtDur(Math.round(m.elapsed || 0))}</b> ${running ? 'elapsed' : 'total'}`);
    if (running && m.eta != null) parts.push(`about <b>${fmtDur(m.eta)}</b> left`);
    if (running && m.win_per_s) parts.push(`${m.win_per_s} steps/s`);
    parts.push(`<b>${m.run_count || 0}</b> signals${m.run_new ? ` (<span class="new">${m.run_new} new</span>)` : ''}`);
    if (rej) parts.push(`<span title="${rj.narrow || 0} bare carriers, ${rj.spur || 0} dongle/USB clock spurs">${rej} ignored</span>`);
    $('#sc-line').innerHTML = parts.join(' · ');
  } else $('#sc-line').textContent = 'Pick a band, or scan everything from 0.5 MHz to 1.7 GHz.';
  $('#sc-stop').disabled = !running;
  $('#sc-all').textContent = running && m.preset === 'all' ? 'Stop' : 'Scan everything';
  $('#sc-all').classList.toggle('stop', running && m.preset === 'all');
}
setInterval(() => {
  if (S.view === 'scan' && S.survey && S.survey.active && SC.elRef) {
    S.survey.elapsed = SC.elRef.el + (Date.now() - SC.elRef.at) / 1000; scanRenderStats();
  }
}, 1000);

function scanResize() {
  const c = $('#sc-over'), r = window.devicePixelRatio || 1;
  if (c.clientWidth) { c.width = c.clientWidth * r; c.height = c.clientHeight * r; }
  drawScanOverview();
}
new ResizeObserver(() => { if (S.view === 'scan') scanResize(); }).observe($('#v-scan'));
function drawScanOverview() {
  const cv = $('#sc-over'); if (S.view !== 'scan' || !cv.clientWidth) return;
  const r = window.devicePixelRatio || 1, W = cv.clientWidth, H = cv.clientHeight, c = cv.getContext('2d');
  c.setTransform(r, 0, 0, r, 0, 0); c.clearRect(0, 0, W, H);
  c.fillStyle = '#0e100a'; c.fillRect(0, 0, W, H);
  const n = SC.wins.length; if (!n) return;
  const cw = W / n, thr = SC.begin.thr;
  for (let i = 0; i < n; i++) {
    const w = SC.wins[i]; if (!w.done) continue;
    c.fillStyle = '#1b1f14'; c.fillRect(i * cw, 0, Math.max(cw, 1), H);
  }
  for (let i = 0; i < n; i++) {
    const w = SC.wins[i];
    for (const h of w.hits) {
      const x = i * cw + ((h.freq - w.lo) / (w.hi - w.lo)) * cw;
      const hh = Math.max(5, Math.min(1, (h.snr - thr) / 35) * (H - 4));
      c.fillStyle = h.new ? '#9bbd4a' : '#8a917b';
      c.fillRect(Math.round(x), H - hh, 2, hh);
    }
  }
  if (S.survey && S.survey.active && SC.cur >= 0) {
    const x = ((SC.cur + 1) % n) * cw;
    c.fillStyle = 'rgba(251,191,36,.85)'; c.fillRect(x, 0, Math.max(cw, 2), H);
  }
}
$('#sc-over').addEventListener('click', (e) => {
  const n = SC.wins.length; if (!n) return;
  const W = e.target.clientWidth, x = e.offsetX, cw = W / n;
  let best = null, bd = 8;
  SC.wins.forEach((w, i) => w.hits.forEach((h) => {
    const hx = i * cw + ((h.freq - w.lo) / (w.hi - w.lo)) * cw;
    if (Math.abs(hx - x) < bd) { bd = Math.abs(hx - x); best = h; }
  }));
  if (best) scanListen(best.freq);
});

let tblTimer = null;
function scanRenderTableSoon() { if (!tblTimer) tblTimer = setTimeout(() => { tblTimer = null; scanRenderTable(); }, 400); }
function scanRows() {
  const byF = new Map(S.channels.map((c) => [c.freq, c]));
  let rows = [...SC.run.values()].map((h) => ({ ...h, ...(byF.get(h.freq) || {}), new: h.new }));
  const q = $('#sc-filter').value.trim().toLowerCase();
  if (q) rows = rows.filter((c) => `${fMHz(c.freq)} ${c.name || ''} ${c.band || ''} ${c.mode}`.toLowerCase().includes(q));
  const { k, d } = SC.sort;
  return rows.sort((a, b) => { const x = a[k] ?? '', y = b[k] ?? ''; return (x > y ? 1 : x < y ? -1 : 0) * d; });
}
function scanRenderTable() {
  if (S.view !== 'scan') return;
  const rows = scanRows(), { k } = SC.sort;
  $('#sc-rcount').textContent = rows.length;
  $$('#sc-tbl th').forEach((th) => th.classList.toggle('sorted', th.dataset.k === k));
  const cur = S.radio ? S.radio.freq : 0;
  $('#sc-tbl tbody').innerHTML = rows.slice(0, 1500).map((c) => {
    const pct = Math.max(5, Math.min(100, ((c.peak ?? c.snr) / 40) * 100));
    const what = c.name ? esc(c.name) : `<span>${esc(c.band || '')}${c.width ? ` · ${Math.round(c.width / 1000)} kHz wide` : ''}</span>`;
    return `<tr data-f="${c.freq}" class="${c.freq === cur ? 'sel' : ''}">
      <td class="${c.new ? 'new' : ''}">${fMHz(c.freq)}</td><td class="what">${what}</td><td>${c.mode}</td>
      <td><span class="meter"><i style="width:${pct}%"></i></span>${(c.snr ?? 0).toFixed(0)} dB</td><td>${c.hits ?? 1}×</td>
      <td class="act"><button data-star="${c.freq}" title="Bookmark">★</button></td></tr>`;
  }).join('') || `<tr><td colspan="6" style="color:var(--muted);font-family:inherit;padding:24px">${SC.begin ? 'No signals yet.' : 'Results appear here as the scan finds signals. Click one to listen.'}</td></tr>`;
}
$('#sc-tbl thead').addEventListener('click', (e) => {
  const k = e.target.dataset.k; if (!k) return;
  SC.sort = { k, d: SC.sort.k === k ? -SC.sort.d : (k === 'freq' || k === 'mode' || k === 'name' ? 1 : -1) };
  scanRenderTable();
});
function scanListen(freq) {
  const c = S.channels.find((x) => x.freq === freq) || SC.run.get(freq); if (!c) return;
  if (c.mode === 'DTV') return toast('Digital TV (ATSC) is 6 MHz wide, more than an RTL-SDR can capture, so it can only be identified, not watched.');
  if (S.survey && S.survey.active && !confirm('Stop the scan and listen to this frequency?')) return;
  send({ t: 'set', freq: c.freq, mode: c.mode, bw: c.bw || (S.modes[c.mode]) });
  S.view = 'radio'; renderNav();
}
$('#sc-tbl tbody').addEventListener('click', (e) => {
  const star = e.target.dataset.star;
  if (star) {
    const c = S.channels.find((x) => x.freq === +star) || SC.run.get(+star); if (!c) return;
    const name = prompt('Bookmark name', c.name || `${fMHz(c.freq, 3)} ${c.mode}`); if (name === null) return;
    return send({ t: 'bookmarks', list: [...S.bookmarks, { name, freq: c.freq, mode: c.mode, bw: c.bw || S.modes[c.mode] }].sort((a, b) => a.freq - b.freq) });
  }
  const tr = e.target.closest('tr'); if (tr && tr.dataset.f) scanListen(+tr.dataset.f);
});

function scanRenderLists() {
  const ul = $('#sc-lists');
  ul.innerHTML = S.lists.slice().sort((a, b) => b.created - a.created).map((l) => {
    const u = '/api/lists/' + encodeURIComponent(l.name);
    return `<li data-n="${esc(l.name)}"><span class="n">${esc(l.name)}</span>
      <div class="meta">${l.items.length} channels · ${new Date(l.created * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })}</div>
      <div class="acts"><button data-a="load" title="Replace the channel list (Radio › Channels) with this list">Load</button>
      <button data-a="merge" title="Add these channels to the channel list">Merge</button>
      <button data-a="scan" title="Auto scan: keep cycling this list and catch anything that transmits">Auto scan</button>
      <button data-exp="list:${esc(l.name)}" title="Save this list as TXT, CSV or PDF">Export</button><a href="${u}?fmt=json" title="Download JSON (for backup)">JSON</a>
      <button data-a="del" class="del">Delete</button></div></li>`;
  }).join('') || '<div class="muted" style="padding:6px 4px">No saved lists yet.</div>';
}
$('#sc-lists').addEventListener('click', (e) => {
  const a = e.target.dataset.a; if (!a) return;
  const name = e.target.closest('li').dataset.n;
  if (a === 'load') send({ t: 'lists', action: 'load', name, replace: true });
  if (a === 'merge') send({ t: 'lists', action: 'load', name, replace: false });
  if (a === 'del' && confirm(`Delete the saved list “${name}”? This cannot be undone.`)) send({ t: 'lists', action: 'delete', name });
  if (a === 'scan') scanWatch({ source: 'list', name });
});

/* scan-page shortcuts into Auto scan */
function scanWatch(src) {
  S.view = 'auto'; renderNav(); auSources();
  if (src.source === 'list') $('#au-src').value = 'list:' + src.name;
  else if (src.source === 'channels') { AU.freqs = src.freqs; $('#au-src').value = 'channels'; }
  auSrcChanged();
  auStart();
}
$('#sc-watchres').onclick = () => {
  if (!SC.run.size) return toast('Run a scan first');
  scanWatch({ source: 'channels', freqs: [...SC.run.keys()] });
};
function renderScanAll() { scanPresets(); scanRenderStats(); scanRenderTable(); scanRenderLists(); drawScanOverview(); }

/* ------------------------------------------------------------------ AUTO SCAN page */
const AU = { hits: [], cfg: null, freqs: null, hidden: 0 };
function miniSpec(cv, bins, markFreq) {
  if (!cv || !cv.clientWidth) return;
  const r = window.devicePixelRatio || 1, W = cv.clientWidth, H = cv.clientHeight;
  if (cv.width !== W * r) { cv.width = W * r; cv.height = H * r; }
  const c = cv.getContext('2d'); c.setTransform(r, 0, 0, r, 0, 0); c.clearRect(0, 0, W, H);
  const n = bins.length, cols = new Float32Array(W);
  for (let x = 0; x < W; x++) { let m = 0; const a = Math.floor((x / W) * n), b = Math.max(a + 1, Math.floor(((x + 1) / W) * n)); for (let i = a; i < b; i++) if (bins[i] > m) m = bins[i]; cols[x] = m; }
  const fl = Array.from(cols).sort((a, b) => a - b)[W >> 1];
  c.beginPath(); for (let x = 0; x < W; x++) { const y = H - 3 - Math.max(0, Math.min(1, (cols[x] - fl + 10) / 110)) * (H - 6); x ? c.lineTo(x, y) : c.moveTo(x, y); }
  c.strokeStyle = '#c8dd8f'; c.lineWidth = 1; c.stroke();
  // channels being watched in this tuning step
  const s = S.scan;
  if (s && s.window_range) {
    const xa = ((s.window_range[0] - (S.center - S.rate / 2)) / S.rate) * W, xb = ((s.window_range[1] - (S.center - S.rate / 2)) / S.rate) * W;
    c.fillStyle = 'rgba(155,189,74,.08)'; c.fillRect(xa - 2, 0, Math.max(4, xb - xa + 4), H);
  }
  if (markFreq) { const x = ((markFreq - (S.center - S.rate / 2)) / S.rate) * W; c.fillStyle = 'rgba(224,180,74,.9)'; c.fillRect(x, 0, 2, H); }
}
function auSources() {
  const grid = (S.presets || []).filter((p) => p.kind === 'grid' && (!p.hf || S.hf));
  const items = [
    ['all', '★ All frequencies (whole spectrum)'],
    ...grid.map((p) => ['preset:' + p.id, 'Band · ' + p.label]),
    ...(S.lists || []).map((l) => ['list:' + l.name, 'List · ' + l.name + ` (${l.items.length})`]),
    ['channels', 'Latest scan results'], ['bookmarks', 'Bookmarks'], ['custom', 'Custom range…'],
  ];
  const cur = $('#au-src').value || (AU.cfg ? (AU.cfg.source === 'preset' ? 'preset:' + AU.cfg.preset : AU.cfg.source === 'list' ? 'list:' + AU.cfg.name : AU.cfg.source) : 'preset:gmrs');
  opts($('#au-src'), items, cur);
  if (Object.keys(S.modes).length) opts($('#au-mode'), Object.keys(S.modes).map((m) => [m, m]), $('#au-mode').value || 'NFM');
  auSrcChanged();
}
function auSrcChanged() { $('#au-range').hidden = $('#au-src').value !== 'custom'; }
$('#au-src').onchange = auSrcChanged;
$('#au-snr').oninput = (e) => { $('#au-snrv').textContent = e.target.value + ' dB'; };
function auLoadCfg(c) {
  AU.cfg = c;
  const set = (id, v) => { if (v != null && !editing($(id))) $(id).value = String(v); };
  set('#au-int', c.interval_ms); set('#au-hang', c.hang); set('#au-snr', c.snr); set('#au-max', c.max_hold);
  $('#au-snrv').textContent = (c.snr || 10) + ' dB';
  $('#au-ra').checked = c.rec_audio !== false; $('#au-ri').checked = c.rec_iq !== false; $('#au-id').checked = c.identify !== false;
  auSources();
}
function auStart() {
  const v = $('#au-src').value;
  const msg = { t: 'scan', action: 'start', interval_ms: +$('#au-int').value, hang: +$('#au-hang').value,
    snr: +$('#au-snr').value, max_hold: +$('#au-max').value, rec_audio: $('#au-ra').checked,
    rec_iq: $('#au-ri').checked, identify: $('#au-id').checked && $('#au-ri').checked };
  if (v.startsWith('preset:')) Object.assign(msg, { source: 'preset', preset: v.slice(7) });
  else if (v.startsWith('list:')) Object.assign(msg, { source: 'list', name: v.slice(5) });
  else if (v === 'channels') Object.assign(msg, { source: 'channels', freqs: AU.freqs || undefined });
  else if (v === 'bookmarks') msg.source = 'bookmarks';
  else if (v === 'all') {
    msg.source = 'all';
    // broadcast stations never stop transmitting; don't let them hold the whole-spectrum sweep
    if (!msg.max_hold) { msg.max_hold = 10; $('#au-max').value = '10'; }
  }
  else {
    const mode = $('#au-mode').value;
    Object.assign(msg, { source: 'range', start: Math.round(+$('#au-start').value * 1e6), stop: Math.round(+$('#au-stop').value * 1e6),
      step: Math.round(+$('#au-step').value * 1e3), mode, bw: S.modes[mode] });
  }
  if (S.survey && S.survey.active) send({ t: 'survey', action: 'stop' });
  send(msg);
}
$('#au-go').onclick = () => (S.scan && S.scan.active ? send({ t: 'scan', action: 'stop' }) : auStart());
$('#au-skip').onclick = () => send({ t: 'scan', action: 'skip' });
$('#au-listen').onclick = () => toggleAudio().then(auRender);
$('#au-clear').onclick = () => { AU.hidden = AU.hits.length ? AU.hits[0].start : 0; auRenderHits(); };
function auRender() {
  const s = S.scan || {};
  const on = !!s.active, h = s.hold;
  $('#au-go').textContent = on ? 'Stop' : 'Start auto scan';
  $('#au-go').classList.toggle('stop', on);
  $('#au-skip').disabled = !h;
  $('#au-listen').textContent = actx ? '■ Listening' : '▶ Listen';
  $('#au-listen').classList.toggle('on', !!actx);
  const st = $('#au-state');
  st.className = 'pill ' + (h ? 'fix' : on ? 'tracking' : '');
  st.textContent = h ? 'active' : on ? 'scanning' : 'idle';
  if (!on) { $('#au-title').textContent = 'Auto scan'; $('#au-timer').textContent = ''; return; }
  if (h) {
    $('#au-title').textContent = `${mhz(h.freq, 4)} MHz${h.name ? ' · ' + h.name : ''}`;
    const rec = [s.rec_audio && 'audio', s.rec_iq && 'I/Q'].filter(Boolean).join(' + ');
    $('#au-line').innerHTML = `Transmission on <b>${mhz(h.freq, 4)} MHz</b> (${h.mode})${h.peak != null ? ` · peak ${h.peak} dB` : ''}` +
      `${rec ? ` · recording ${rec}` : ''} · resumes ${s.hang}s after it stops`;
  } else {
    $('#au-title').textContent = `Scanning ${s.label || ''}`;
    const wr = s.window_range;
    $('#au-line').innerHTML = `<b>${s.channels}</b> channels · step <b>${s.window}</b> of ${s.windows}` +
      (wr ? ` (${mhz(wr[0], 4)}${wr[1] !== wr[0] ? '–' + mhz(wr[1], 4) : ''} MHz)` : '') +
      ` · switching every ${s.interval_ms >= 1000 ? s.interval_ms / 1000 + ' s' : s.interval_ms + ' ms'}` +
      (s.cycle_s ? ` · full cycle ${s.cycle_s} s` : '') + ` · ${s.cycles} cycles · ${s.hits} hits` + (s.lockout ? ` · ${s.lockout} skipped` : '');
  }
}
setInterval(() => {
  const s = S.scan;
  if (S.view !== 'auto' || !s || !s.hold || !s.hold.since) { if (S.view === 'auto' && !(s && s.hold)) $('#au-timer').textContent = ''; return; }
  const d = Math.max(0, Date.now() / 1000 - s.hold.since);
  $('#au-timer').textContent = `${Math.floor(d / 60)}:${String(Math.floor(d % 60)).padStart(2, '0')}`;
}, 500);
function auUpsert(hit) {
  const i = AU.hits.findIndex((h) => h.id === hit.id);
  if (i >= 0) AU.hits[i] = hit; else AU.hits.unshift(hit);
  if (AU.hits.length > 300) AU.hits.pop();
  auRenderHits();
  if (S.view === 'rec' && RC.tab === 'iq') rcLoadIq();
}
function sigTag(type, label) {
  if (!type) return '';
  return `<span class="sig-tag t-${esc(type)}">${esc(type === '4fsk' ? '4FSK' : type === '2fsk' ? '2FSK' : type)}</span>${esc(label || '')}`;
}
function auRenderHits() {
  const list = AU.hits.filter((h) => !AU.hidden || h.start > AU.hidden);
  $('#au-count').textContent = list.length;
  const tbody = $('#au-tbl tbody');
  tbody.innerHTML = list.map((h) => {
    const t = new Date(h.start * 1000);
    const when = (Date.now() - t < 86400e3) ? t.toLocaleTimeString([], { hour12: false }) : t.toLocaleString([], { dateStyle: 'short', timeStyle: 'short' });
    const sig = h.type ? sigTag(h.type, h.label) : (h.iq ? '<span class="muted">identifying…</span>' : '<span class="muted">—</span>');
    const acts = [h.audio ? `<button data-play="/api/recordings/${encodeURIComponent(h.audio)}">▶ Play</button>` : '',
      h.iq ? `<button data-iq="${esc(h.iq)}">I/Q ›</button>` : ''].join('');
    return `<tr><td>${when}</td><td>${mhz(h.freq, 4)}</td><td style="font-family:inherit">${esc(h.name || '')}</td>
      <td>${h.duration != null ? h.duration + ' s' : '…'}</td><td>${h.peak ?? ''}</td><td class="type">${sig}</td><td class="act">${acts}</td></tr>`;
  }).join('') || '<tr><td colspan="7" style="color:var(--muted);font-family:inherit;padding:20px">No hits yet. They appear here the moment something transmits.</td></tr>';
}
$('#au-tbl tbody').addEventListener('click', (e) => {
  const p = e.target.dataset.play, q = e.target.dataset.iq;
  if (p) openItem('audio', decodeURIComponent(p.split('/').pop()), true);
  if (q) openItem('iq', q);
});

/* ------------------------------------------------------------------ DATA page */
const DT = { status: null, dec: null, events: [], nodes: [], sstv: null, gallery: [] };
const hhmmss = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour12: false });
function dtOnStatus(m) {
  DT.status = m; const changed = DT.dec !== m.dec; DT.dec = m.dec;
  if (m.audio_rate) S.audioRate = m.audio_rate;
  S.errors.data = m.error; renderStatus();
  const decs = Object.entries(m.decoders);
  opts($('#dt-dec'), decs.map(([k, v]) => [k, v.label + (v.available ? '' : ' (not installed)')]), m.dec);
  const d = m.decoders[m.dec];
  if (!editing($('#dt-freq'))) $('#dt-freq').value = (m.freq / 1e6).toFixed(4);
  opts($('#dt-preset'), [['', 'Presets…'], ...d.presets.map(([f, l]) => [f, l])], '');
  opts($('#dt-gain'), [['auto', 'Auto gain'], ...R820T_GAINS.map((x) => [x, x.toFixed(1) + ' dB'])], m.gain == null ? 'auto' : m.gain);
  $('#dt-sstvmode-l').hidden = m.dec !== 'sstv'; $('#dt-sstvmode').value = m.sstv_mode;
  // Meshtastic: region / preset / channel / slot, keys
  const mx = m.mesh, isMesh = m.dec === 'mesh';
  $('#dt-mesh').hidden = !isMesh; $('#dt-keys').hidden = !isMesh; $('#dt-preset').hidden = isMesh || !d.presets.length;
  if (mx) {
    opts($('#mx-region'), Object.entries(mx.regions).map(([k, v]) => [k, v]), mx.region);
    opts($('#mx-preset'), Object.entries(mx.presets).map(([k, v]) => [k, `${v.name} · SF${v.sf} · ${v.bw / 1000} kHz`]), mx.preset);
    if (!editing($('#mx-chan'))) { $('#mx-chan').value = mx.channel || ''; $('#mx-chan').placeholder = `Channel name (${mx.name})`; }
    if (!editing($('#mx-slot'))) $('#mx-slot').value = mx.slot || 0;
    $('#mx-slot').title = `Using slot ${mx.slot_used} of ${mx.slots} · 0 = automatic from the channel name`;
    if (isMesh && mx.fits === false) $('#dt-hint').textContent = `⚠ ${mx.name} is ${mx.bw / 1000} kHz wide, more than the ${mx.regions[mx.region]} band allows — Meshtastic won't use this preset in this region.`;
    $('#mk-list').innerHTML = mx.channels.map((c) => `<li><span class="n" style="color:var(--text)">${esc(c.name)}</span><span class="m">${esc(c.key)}</span><button class="x" data-delkey="${esc(c.name)}" title="Remove">✕</button></li>`).join('')
      || '<div class="muted" style="padding:4px 2px 8px">No private keys added.</div>';
  }
  // DMR: colour code + key
  const dm = m.dmr, isDmr = m.dec === 'dmr';
  $('#dt-dmr').hidden = !isDmr;
  if (dm) {
    opts($('#dm-cc'), [['any', 'Any'], ...Array.from({ length: 16 }, (_, i) => [i, i])], dm.cc == null ? 'any' : dm.cc);
    // don't overwrite a key type the user picked but hasn't applied yet (status arrives every second)
    const pending = DT.dmrPending && ($('#dm-key').value.trim() || editing($('#dm-key')) || editing($('#dm-ktype')) || DT.dmrPending > Date.now());
    opts($('#dm-ktype'), Object.entries(dm.key_types).map(([k, v]) => [k, v[0]]), pending ? undefined : dm.key_type);
    if (!pending) DT.dmrPending = 0;
    const kt = dm.key_types[$('#dm-ktype').value] || ['', ''];
    $('#dm-key').hidden = $('#dm-ktype').value === 'none';
    if (!editing($('#dm-key'))) $('#dm-key').placeholder = dm.key_set ? '•••••• (saved — type to replace)' : (kt[1] || 'Key');
  }
  $('#dt-audio').hidden = !m.audio_rate;
  $('#dt-title').textContent = d.label;
  $('#dt-hint').textContent = d.hint;
  const st = $('#dt-state');
  st.className = 'pill ' + (m.error ? 'searching' : 'tracking');
  st.textContent = m.error ? 'error' : 'decoding';
  const s = m.stats || {}, bits = [`${(m.freq / 1e6).toFixed(4)} MHz`, `level ${m.level} dB`];
  if (s.rds_groups) bits.push(`${s.rds_groups} RDS groups`);
  if (s.mer) bits.push(`MER ${s.mer}`);
  if (s.ber) bits.push(`BER ${s.ber}`);
  if (s.hd_sync != null) bits.push(s.hd_sync ? 'HD synced' : 'HD not synced');
  if (s.lora_frames) bits.push(`${s.lora_frames} LoRa frames${s.lora_crc_errors ? ` (${s.lora_crc_errors} bad CRC)` : ''}`);
  if (s.sync) bits.push(`sync ${s.sync}`);
  $('#dt-stats').textContent = bits.join(' · ');
  if (changed) { DT.sstv = null; dtRebuildNow(); if (m.dec === 'sstv') dtLoadGallery(); }
}
$('#dt-dec').onchange = (e) => { DT.sstv = null; send({ t: 'data_set', dec: e.target.value }); };
$('#dt-preset').onchange = (e) => { if (e.target.value) { $('#dt-freq').value = (+e.target.value / 1e6).toFixed(4); dtGo(); } };
$('#dt-gain').onchange = () => dtGo();
$('#dt-sstvmode').onchange = () => dtGo();
$('#dt-freq').addEventListener('keydown', (e) => { if (e.key === 'Enter') dtGo(); });
$('#dt-go').onclick = () => dtGo();
$('#dt-audio').onclick = toggleAudio;
$('#dt-clear').onclick = () => send({ t: 'data_clear' });
function dtGo(meshAuto) {
  const f = Math.round(+$('#dt-freq').value * 1e6);
  if (!f) return toast('Enter a frequency');
  const g = $('#dt-gain').value, dec = $('#dt-dec').value;
  const msg = { t: 'data_set', dec, freq: f, gain: g === 'auto' ? null : +g, sstv_mode: $('#dt-sstvmode').value };
  if (dec === 'mesh') {
    const st = DT.status && DT.status.mesh;
    // a typed frequency different from the computed slot is an override; preset/region changes go back to auto
    const override = !meshAuto && st && Math.abs(f - st.auto_freq) > 500 ? f : null;
    msg.mesh = { region: $('#mx-region').value, preset: $('#mx-preset').value, channel: $('#mx-chan').value.trim(),
      slot: +$('#mx-slot').value || 0, freq: override };
    delete msg.freq;
  }
  if (dec === 'dmr') {
    msg.dmr = { cc: $('#dm-cc').value, key_type: $('#dm-ktype').value };
    if ($('#dm-key').value.trim()) msg.dmr.key = $('#dm-key').value.trim();
    if ($('#dm-ktype').value === 'none') msg.dmr.key = '';
    if ($('#dm-ktype').value !== 'none' && !msg.dmr.key && !(DT.status && DT.status.dmr.key_set)) {
      $('#dm-key').focus();
      return toast('Enter the key first, then press Enter or Decode');
    }
    $('#dm-key').value = '';
    DT.dmrPending = 0;
  }
  send(msg);
}
for (const id of ['#mx-region', '#mx-preset', '#mx-slot']) $(id).addEventListener('change', () => dtGo(true));
$('#mx-chan').addEventListener('change', () => dtGo(true));
$('#dm-cc').addEventListener('change', () => dtGo());
$('#dm-ktype').addEventListener('change', () => {
  const none = $('#dm-ktype').value === 'none';
  $('#dm-key').hidden = none;
  if (none) { DT.dmrPending = 0; dtGo(); return; }
  DT.dmrPending = Date.now() + 60000;  // hold this choice while the key is being typed
  const kt = DT.status && DT.status.dmr.key_types[$('#dm-ktype').value];
  $('#dm-key').placeholder = kt ? kt[1] : 'Key';
  $('#dm-key').focus();
});
$('#dm-key').addEventListener('keydown', (e) => { if (e.key === 'Enter') dtGo(); });
$('#mk-gen').onclick = () => {
  const k = crypto.getRandomValues(new Uint8Array(32));
  const input = $('#mk-key');
  input.type = 'text';  // show it so it can be copied into the Meshtastic app
  input.value = btoa(String.fromCharCode(...k));
  input.select();
  if (!$('#mk-name').value.trim()) $('#mk-name').focus();
  toast('New AES-256 key created: copy it into your Meshtastic channel settings, name the channel, then Add key');
};
$('#mk-key').addEventListener('blur', () => { if (!$('#mk-key').value) $('#mk-key').type = 'password'; });
$('#mk-add').onclick = () => {
  const name = $('#mk-name').value.trim(), key = $('#mk-key').value.trim();
  if (!name || !key) return toast('Enter the channel name and its key');
  send({ t: 'mesh_key', action: 'add', name, key });
  $('#mk-key').value = '';
};
$('#mk-list').addEventListener('click', (e) => {
  const n = e.target.dataset.delkey;
  if (n && confirm(`Remove the key for channel “${n}”?`)) send({ t: 'mesh_key', action: 'delete', name: n });
});
function dtOnEvent(ev) {
  if (ev.event === 'progress') { DT.sstv = ev; if (DT.dec === 'sstv') dtRenderNow(); return; }
  if (ev.event === 'start' && ev.dec === 'sstv') DT.sstv = { mode: ev.mode, line: 0, lines: ev.h, png: null };
  if (ev.event === 'done' && ev.dec === 'sstv') { DT.sstv = { ...(DT.sstv || {}), png: ev.url, done: true, mode: ev.mode }; dtLoadGallery(); }
  DT.events.push(ev); if (DT.events.length > 300) DT.events.shift();
  const feed = $('#dt-feed');
  if (feed.querySelector('.empty')) feed.innerHTML = '';
  feed.insertAdjacentHTML('afterbegin', dtItem(ev));
  while (feed.childElementCount > 300) feed.lastChild.remove();
  dtApplyFilter();
  dtRenderNow();
}
function dtSummary(e) {
  const kv = (o, skip = []) => Object.entries(o).filter(([k, v]) => !['t', 'dec', 'ts', 'event', ...skip].includes(k) && v !== '' && v != null)
    .map(([k, v]) => `${k}=${typeof v === 'object' ? JSON.stringify(v) : v}`).join('  ');
  switch (e.event) {
    case 'rds': return { k: 'RDS', m: [e.call, e.ps, e.rt].filter(Boolean).join(' · ') || kv(e), d: kv(e, ['call', 'ps', 'rt']) };
    case 'hd': return { k: 'HD', m: e.title ? `${e.title}${e.artist ? ' — ' + e.artist : ''}` : e.station || e.slogan || e.status || e.program || e.message || e.alert || (e.image_name ? 'Image: ' + e.image_name : kv(e)), d: kv(e, ['title', 'artist', 'image', 'image_name']), img: e.image };
    case 'same': return { k: 'ALERT', warn: true, m: e.alert || 'SAME header', d: [e.originator, e.areas && e.areas.length ? 'areas ' + e.areas.join(', ') : '', e.duration && 'for ' + e.duration, e.issued, e.station].filter(Boolean).join(' · ') + `\n${e.raw}` };
    case 'same_end': return { k: 'ALERT', m: 'End of alert message', d: e.raw };
    case 'page': return { k: e.proto, m: e.text || `(${e.type || 'tone'} page)`, d: `address ${e.address}${e.function ? ' · function ' + e.function : ''}` };
    case 'aprs': return { k: 'APRS', m: `${e.from} → ${e.to}${e.path ? ' via ' + e.path : ''}`, d: [e.info, e.lat != null ? `${e.lat}, ${e.lon}` : ''].filter(Boolean).join('  ') };
    case 'sensor': return { k: 'SENSOR', m: `${e.model}${e.id != null ? ' #' + e.id : ''}`, d: kv(e, ['model', 'id']) };
    case 'mesh': {
      const dd = e.data || {};
      let m = e.type === 'encrypted' ? 'Encrypted packet (private channel)' : e.type;
      if (e.type === 'text') m = `“${dd.text}”`;
      else if (e.type === 'nodeinfo') m = `Node ${dd.long_name || ''} (${dd.short_name || ''}) · ${dd.hw || ''}`;
      else if (e.type === 'position' && dd.lat != null) m = `Position ${dd.lat.toFixed(5)}, ${dd.lon.toFixed(5)}${dd.alt != null ? ' · ' + dd.alt + ' m' : ''}`;
      else if (e.type === 'telemetry') m = 'Telemetry ' + kv(dd);
      const who = DT.nodes.find((n) => n.id === e.from);
      return { k: 'MESH', m, d: `${who && who.long_name ? who.long_name + ' ' : ''}${e.from} → ${e.to}${e.hops != null ? ' · ' + e.hops + ' hop' + (e.hops === 1 ? '' : 's') : ''}${e.channel ? ' · ' + e.channel : ''}${e.snr != null ? ' · SNR ' + e.snr : ''}` };
    }
    case 'dmr': return { k: 'DMR', m: [e.tg && 'TG ' + e.tg, e.src && 'from ' + e.src, e.cc && 'CC ' + e.cc, e.slot && 'slot ' + e.slot].filter(Boolean).join(' · ') || 'DMR activity', d: e.text };
    case 'dtmf': return { k: 'DTMF', m: e.digits };
    case 'dmr_summary': return { k: 'DMR', m: e.label || e.text };
    case 'start': return { k: 'SSTV', m: `Receiving ${e.mode} image (${e.w}×${e.h})` };
    case 'done': return { k: 'SSTV', m: `${e.partial ? 'Partial image' : 'Image'} saved · ${e.mode}`, img: e.url };
    case 'info': return { k: e.dec.toUpperCase(), m: e.msg };
    default: return { k: (e.dec || '').toUpperCase(), m: e.event, d: kv(e) };
  }
}
// every rendered item remembers its event, so a tap can open it big
const EVMAP = new Map(); let evSeq = 0;
function dtItem(e) {
  const s = dtSummary(e);
  if (!e._id) { e._id = ++evSeq; }
  EVMAP.set(e._id, e);
  if (EVMAP.size > 1500) EVMAP.delete(EVMAP.keys().next().value);
  return `<div class="ev" data-ev="${e._id}" tabindex="0"><span class="t">${hhmmss(e.ts)}</span><span class="k ${s.warn ? 'warn' : ''}">${esc(s.k)}</span>
    <div class="m">${esc(s.m)}</div>${s.d ? `<div class="d">${esc(s.d)}</div>` : ''}${s.img ? `<img src="${esc(s.img)}" loading="lazy">` : ''}</div>`;
}
function dtRenderFeed() {
  const evs = DT.events.filter((e) => e.event !== 'progress');
  $('#dt-feed').innerHTML = evs.slice().reverse().map(dtItem).join('') || '<div class="empty">Nothing decoded yet.</div>';
  dtApplyFilter();
}
function dtLatest(event, keys) {
  const o = {};
  for (const e of DT.events) if (e.event === event && e.dec === DT.dec) for (const k of keys) if (e[k] != null && e[k] !== '') o[k] = e[k];
  return o;
}
function dtRebuildNow() { dtRenderNow(); }
async function dtLoadGallery() {
  DT.gallery = await fetch('/api/images').then((r) => r.json()).catch(() => []);
  if (DT.dec === 'sstv') dtRenderNow();
}
function dtRenderNow() {
  if (S.view !== 'data' || !DT.status) return;
  const d = DT.dec, body = $('#dt-now-body'), H = $('#dt-now-h'), Sx = $('#dt-now-s');
  const kvs = (pairs) => `<dl class="kvs">${pairs.filter(([, v]) => v != null && v !== '').map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join('')}</dl>`;
  Sx.textContent = '';
  const meshMap = d === 'mesh' && DT.meshView === 'map';
  $('#dt-meshview').hidden = d !== 'mesh';
  $('#dt-forget').hidden = d !== 'mesh';
  $('#dt-nodexp').hidden = d !== 'mesh';
  $('#dt-map').hidden = !meshMap;
  body.hidden = meshMap;
  if (meshMap) {
    const withPos = DT.nodes.filter((n) => n.lat != null).length;
    H.textContent = `Meshtastic map`;
    Sx.textContent = `${withPos} of ${DT.nodes.length} nodes have a position`;
    meshMapInit(); meshMapRender();
    return;
  }
  if (d === 'rds') {
    const r = dtLatest('rds', ['call', 'ps', 'rt', 'pty', 'pi', 'ct']);
    H.textContent = 'FM station';
    body.innerHTML = Object.keys(r).length
      ? `<div class="now-big">${esc(r.ps || r.call || '—')}</div><div class="now-mid">${esc(r.rt || '')}</div>
         <div class="now-sub">${esc([r.call, r.pty].filter(Boolean).join(' · '))}</div>${kvs([['Call sign', r.call], ['PI code', r.pi], ['Program type', r.pty], ['Station clock', r.ct]])}`
      : '<div class="empty-now">Listening for RDS… Most FM stations send it; it appears within a few seconds on a strong station. Weak stations or ones without RDS show nothing here.</div>';
  } else if (d === 'hd') {
    const h = dtLatest('hd', ['station', 'slogan', 'title', 'artist', 'album', 'genre', 'program', 'location', 'message', 'image', 'status']);
    H.textContent = 'HD Radio';
    const s = DT.status.stats || {};
    Sx.textContent = s.hd_sync ? 'synchronized' : 'searching for HD signal…';
    body.innerHTML = (h.station || h.title)
      ? `<div style="display:flex;gap:18px;align-items:flex-start">${h.image ? `<img class="now-img" style="max-width:200px" src="${esc(h.image)}">` : ''}
         <div><div class="now-big">${esc(h.title || h.station || '')}</div><div class="now-mid">${esc([h.artist, h.album].filter(Boolean).join(' — '))}</div>
         <div class="now-sub">${esc([h.station, h.slogan].filter(Boolean).join(' · '))}</div>
         ${kvs([['Program', h.program], ['Genre', h.genre], ['Location', h.location], ['Message', h.message], ['MER', s.mer], ['BER', s.ber]])}</div></div>`
      : `<div class="empty-now">Decoding HD Radio… Only stations that broadcast HD (digital sidebands either side of the station) work; it takes 5–15 s to sync.${s.mer ? `<br>MER ${esc(s.mer)}` : ''}</div>`;
  } else if (d === 'sstv') {
    const v = DT.sstv;
    H.textContent = v ? (v.done ? `Last image · ${v.mode}` : `Receiving ${v.mode}`) : 'SSTV';
    if (v && !v.done && v.lines) Sx.textContent = `line ${v.line || 0} / ${v.lines}`;
    const gal = DT.gallery.filter((g) => g.name.startsWith('sstv_')).slice(0, 24);
    body.innerHTML = (v && v.png ? `<img class="now-img" src="${esc(v.png)}">` : '<div class="empty-now">Waiting for an SSTV transmission (the decoder starts automatically on the VIS header). Supported: Martin, Scottie, Robot 36/72, PD modes.</div>') +
      (gal.length ? `<h5 style="margin:16px 0 0;font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.08em">Saved images</h5><div class="gallery">${gal.map((g) => `<a href="${g.url}" target="_blank" title="${esc(g.name)}"><img src="${g.url}" loading="lazy"></a>`).join('')}</div>` : '');
  } else if (d === 'mesh') {
    H.textContent = `Meshtastic nodes heard (${DT.nodes.length})`;
    const rows = DT.nodes.slice().sort((a, b) => b.last - a.last).map((n) => `<tr class="${n.lat != null ? 'haspos' : ''}" data-node="${esc(n.id)}" title="${n.lat != null ? 'Show on the map' : ''}"><td style="font-family:inherit">${esc(n.long_name || '')}${n.short_name ? ` <span class="muted">${esc(n.short_name)}</span>` : ''}</td>
      <td>${n.id}</td><td style="font-family:inherit">${esc(n.hw || '')}</td><td>${n.hops ?? ''}</td><td>${n.battery != null ? n.battery + '%' : ''}</td>
      <td>${n.lat != null ? n.lat.toFixed(4) + ', ' + n.lon.toFixed(4) : ''}</td><td>${n.packets}</td><td>${ago(n.last)}</td></tr>`).join('');
    body.innerHTML = rows ? `<table class="tbl"><thead><tr><th>Name</th><th>Node</th><th>Hardware</th><th>Hops</th><th>Battery</th><th>Position</th><th>Pkts</th><th>Heard</th></tr></thead><tbody>${rows}</tbody></table>`
      : '<div class="empty-now">Listening for Meshtastic (LongFast, 250 kHz, SF11). Packets on the default public channel are decrypted; private channels show as encrypted. Nodes appear as they transmit (node info roughly every few hours, positions/telemetry more often).</div>';
  } else {
    const evs = DT.events.filter((e) => e.dec === d && e.event !== 'progress');
    const last = evs[evs.length - 1];
    H.textContent = DT.status.decoders[d].label;
    Sx.textContent = evs.length ? `${evs.length} decoded` : '';
    const help = {
      same: 'Listening on NOAA Weather Radio for SAME alert headers. Real alerts are rare; most stations send a Required Weekly Test once a week (often Wednesdays, late morning). You can listen to the broadcast meanwhile.',
      pager: 'Listening for POCSAG and FLEX pages. Use a frequency with active paging; a Scan of 929–932 MHz finds them quickly (bursts every few seconds).',
      aprs: 'Listening for 1200-baud APRS packets (positions, weather stations, messages). Activity depends on nearby digipeaters.',
      ism: 'Listening for 433/915 MHz devices with rtl_433 (~200 protocols). Weather sensors usually transmit every 30–60 s.',
      dmr: 'Listening for DMR / P25 / NXDN. Tune to an active digital voice channel (scan 440–470 MHz, look for steady 12.5 kHz bursts). Encrypted calls show IDs only.',
    }[d];
    body.innerHTML = last ? `<div class="now-big" style="font-size:24px">${esc(dtSummary(last).m)}</div><div class="now-sub">${esc(dtSummary(last).d || '')}</div><div class="empty-now">${esc(help || '')}</div>`
      : `<div class="empty-now">${esc(help || '')}</div>`;
  }
}
setInterval(() => { if (S.view === 'data' && DT.dec === 'mesh') dtRenderNow(); }, 15000);
function dtSpec(bins) {
  const cv = $('#dt-spec'); if (!cv.clientWidth) return;
  const r = window.devicePixelRatio || 1, W = cv.clientWidth, H = cv.clientHeight;
  if (cv.width !== W * r) { cv.width = W * r; cv.height = H * r; }
  const c = cv.getContext('2d'); c.setTransform(r, 0, 0, r, 0, 0); c.clearRect(0, 0, W, H);
  const n = bins.length, cols = new Float32Array(W);
  for (let x = 0; x < W; x++) { let m = 0; const a = Math.floor((x / W) * n), b = Math.max(a + 1, Math.floor(((x + 1) / W) * n)); for (let i = a; i < b; i++) if (bins[i] > m) m = bins[i]; cols[x] = m; }
  const sorted = Array.from(cols).sort((a, b) => a - b), fl = sorted[W >> 1];
  c.beginPath(); for (let x = 0; x < W; x++) { const y = H - 3 - Math.max(0, Math.min(1, (cols[x] - fl + 10) / 110)) * (H - 6); x ? c.lineTo(x, y) : c.moveTo(x, y); }
  c.strokeStyle = '#c8dd8f'; c.lineWidth = 1; c.stroke();
  if (DT.status) { const x = ((DT.status.freq - (S.center - S.rate / 2)) / S.rate) * W; c.fillStyle = 'rgba(251,191,36,.8)'; c.fillRect(x, 0, 1.5, H); }
}

/* ------------------------------------------------------------------ recordings: audio + I/Q captures */
const RC = { tab: 'audio', audio: [], iq: [], kinds: {}, akinds: {}, sel: null, selKind: null, meta: null, job: null,
  checked: { audio: new Set(), iq: new Set() } };
const fmtSize = (b) => (b > 1e9 ? (b / 1e9).toFixed(2) + ' GB' : b > 1e6 ? (b / 1e6).toFixed(1) + ' MB' : Math.round(b / 1e3) + ' kB');
const fmtLen = (s) => (s == null ? '—' : `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, '0')}`);
function loadRecordings() { return RC.tab === 'iq' ? rcLoadIq() : rcLoadAudio(); }
function rcPanel() {}  // (the old side panel is now a page of its own)
function rcTab(t) {
  RC.tab = t;
  $$('#r-tabs button').forEach((b) => b.classList.toggle('active', b.dataset.r === t));
  $('#r-audio').hidden = t !== 'audio'; $('#r-iq').hidden = t !== 'iq';
  loadRecordings();
}
$('#r-tabs').addEventListener('click', (e) => { if (e.target.dataset.r) rcTab(e.target.dataset.r); });
$('#r-refresh').onclick = () => loadRecordings();

function rcSelectionUi() {
  const set = RC.checked[RC.tab], list = RC.tab === 'iq' ? RC.iq : RC.audio;
  for (const n of [...set]) if (!list.some((f) => f.name === n)) set.delete(n);
  $('#r-delsel').disabled = !set.size;
  $('#r-delsel').textContent = set.size ? `Delete selected (${set.size})` : 'Delete selected';
  const all = RC.tab === 'iq' ? $('#iq-all') : $('#r-all');
  all.checked = list.length > 0 && set.size === list.length;
  all.indeterminate = set.size > 0 && set.size < list.length;
  $('#r-delall').disabled = !list.length;
}
async function rcBulkDelete(all) {
  const kind = RC.tab, set = RC.checked[kind], list = kind === 'iq' ? RC.iq : RC.audio;
  const n = all ? list.length : set.size;
  if (!n) return;
  const what = kind === 'iq' ? 'I/Q capture' : 'audio recording';
  if (!confirm(`Permanently delete ${all ? 'ALL ' : ''}${n} ${what}${n === 1 ? '' : 's'}${kind === 'iq' ? ' (and anything decoded from them)' : ''}? This cannot be undone.`)) return;
  const url = kind === 'iq' ? '/api/iq/delete' : '/api/recordings/delete';
  const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(all ? { all: true } : { names: [...set] }) }).then((x) => x.json()).catch(() => null);
  set.clear();
  if (r) toast(`Deleted ${r.deleted}${r.skipped && r.skipped.length ? ` · ${r.skipped.length} still recording, kept` : ''}`);
  if (RC.sel && RC.selKind === kind && (all || !list.some((f) => f.name === RC.sel))) { RC.sel = null; rcPanel(false); }
  loadRecordings();
}
$('#r-delsel').onclick = () => rcBulkDelete(false);
$('#r-delall').onclick = () => rcBulkDelete(true);
for (const [id, kind] of [['#r-all', 'audio'], ['#iq-all', 'iq']]) {
  $(id).addEventListener('change', (e) => {
    const list = kind === 'iq' ? RC.iq : RC.audio;
    RC.checked[kind] = e.target.checked ? new Set(list.filter((f) => !f.recording).map((f) => f.name)) : new Set();
    loadRecordings();
  });
}
const sigCell = (f) => (f.type ? sigTag(f.type, f.type_label) : '<span class="muted">not checked</span>');
const cbCell = (kind, f) => `<td class="cb"><input type="checkbox" data-cb="${esc(f.name)}" ${RC.checked[kind].has(f.name) ? 'checked' : ''} ${f.recording ? 'disabled title="still recording"' : ''}></td>`;

async function rcLoadAudio() {
  const r = await fetch('/api/recordings').then((x) => x.json()).catch(() => ({ files: [], kinds: {} }));
  RC.audio = r.files || []; RC.akinds = r.kinds || {};
  const total = RC.audio.reduce((s, f) => s + f.size, 0);
  $('#r-count').textContent = RC.audio.length; $('#r-count-l').textContent = `audio recordings · ${fmtSize(total)}`;
  $('#r-empty').hidden = RC.audio.length > 0;
  $('#r-tbl tbody').innerHTML = RC.audio.map((f) => {
    const m = /^(\d{8})-(\d{6})_([\d.]+)MHz_(\w+)\.wav$/.exec(f.name);
    const when = new Date(f.mtime * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
    const u = '/api/recordings/' + encodeURIComponent(f.name);
    return `<tr data-f="${esc(f.name)}" class="${f.name === RC.sel ? 'sel' : ''}">${cbCell('audio', f)}
      <td>${m ? (+m[3]).toFixed(4) + ' MHz' : esc(f.name)}</td><td>${m ? m[4] : ''}</td><td>${when}</td><td>${f.recording ? 'recording…' : fmtLen(f.duration)}</td><td>${fmtSize(f.size)}</td>
      <td style="font-family:inherit">${sigCell(f)}</td>
      <td class="act"><button data-play="${u}">Play</button><a href="${u}?download=1">↓</a><button class="del" data-del="${esc(f.name)}">Delete</button></td></tr>`;
  }).join('');
  rcSelectionUi();
  rcAutoSelect('audio', RC.audio);
}
async function rcLoadIq() {
  const r = await fetch('/api/iq').then((x) => x.json()).catch(() => ({ files: [], kinds: {} }));
  RC.iq = r.files; RC.kinds = r.kinds;
  const total = RC.iq.reduce((s, f) => s + f.size, 0);
  $('#r-count').textContent = RC.iq.length; $('#r-count-l').textContent = `I/Q captures · ${fmtSize(total)}`;
  $('#iq-empty').hidden = RC.iq.length > 0;
  $('#iq-tbl tbody').innerHTML = RC.iq.map((f) => {
    const when = new Date(f.mtime * 1000).toLocaleString([], { dateStyle: 'short', timeStyle: 'medium' });
    return `<tr data-f="${esc(f.name)}" class="${f.name === RC.sel ? 'sel' : ''}">${cbCell('iq', f)}<td>${when}</td><td>${f.freq ? mhz(f.freq, 4) : '?'}</td>
      <td style="font-family:inherit">${esc(f.source || '')}${f.label ? ' · ' + esc(f.label) : ''}</td><td>${f.recording ? 'recording…' : fmtLen(f.duration)}</td><td>${fmtSize(f.size)}</td>
      <td style="font-family:inherit">${sigCell(f)}</td>
      <td class="act"><a href="/api/iq/${encodeURIComponent(f.name)}" title="Download raw cs16">↓</a><button class="del" data-del="${esc(f.name)}">Delete</button></td></tr>`;
  }).join('');
  rcSelectionUi();
  rcAutoSelect('iq', RC.iq);
}
function rcAutoSelect() {}
function rcFillDecoderOpts() {
  const kinds = RC.selKind === 'audio' ? RC.akinds : RC.kinds;
  opts($('#iq-kind'), Object.entries(kinds).map(([k, v]) => [k, v]), kinds[$('#iq-kind').value] ? $('#iq-kind').value : 'analyze');
  opts($('#iq-mode'), Object.keys(S.modes).map((m) => [m, m]), $('#iq-mode').value || 'NFM');
  opts($('#iq-preset'), [['', 'Auto (from analysis)'], ...Object.entries((DT.status && DT.status.mesh && DT.status.mesh.presets) || {
    LONG_TURBO: { name: 'LongTurbo' }, LONG_FAST: { name: 'LongFast' }, MEDIUM_FAST: { name: 'MediumFast' }, SHORT_FAST: { name: 'ShortFast' }, LONG_SLOW: { name: 'LongSlow' } }).map(([k, v]) => [k, v.name])], $('#iq-preset').value || '');
  opts($('#iq-dtype'), [['aes', 'AES-128 / AES-256'], ['bp', 'Basic Privacy (Motorola)'], ['hytera_bp', 'Hytera BP'], ['rc4', 'RC4 / DES'],
    ['tyt_bp', 'TYT BP'], ['tyt_ap', 'TYT AP (PC4)'], ['tyt_ep', 'TYT EP (AES-128)'], ['', 'No key']], $('#iq-dtype').value || '');
  rcOpts();
}
async function rowClick(e, kind) {
  const cb = e.target.dataset.cb;
  if (cb !== undefined) {
    const set = RC.checked[kind];
    e.target.checked ? set.add(cb) : set.delete(cb);
    rcSelectionUi();
    return;
  }
  const p = e.target.dataset.play, d = e.target.dataset.del;
  if (p) { const tr = e.target.closest('tr'); openItem(kind, tr.dataset.f, true); return; }
  if (d) {
    if (confirm(`Delete ${d}${kind === 'iq' ? ' and anything decoded from it' : ''}? This cannot be undone.`)) {
      const r = await fetch((kind === 'iq' ? '/api/iq/' : '/api/recordings/') + encodeURIComponent(d), { method: 'DELETE' });
      if (r.status === 409) toast('Still recording — stop it first');
      if (RC.sel === d) { RC.sel = null; rcPanel(false); }
      loadRecordings();
    }
    return;
  }
  if (e.target.closest('a')) return;
  const tr = e.target.closest('tr'); if (tr && tr.dataset.f) openItem(kind, tr.dataset.f);
}
$('#iq-tbl').addEventListener('click', (e) => rowClick(e, 'iq'));
$('#r-tbl').addEventListener('click', (e) => rowClick(e, 'audio'));

/* ---- one recording on its own page: #rec/<audio|iq>/<file> ---- */
function openItem(kind, name, autoplay) {
  RC.autoplay = !!autoplay;
  const h = `#rec/${kind}/${encodeURIComponent(name)}`;
  if (location.hash === h) route(); else location.hash = h;
}
function rcSelect(name, kind = 'iq') { openItem(kind, name); }
async function rcOpenItem(kind, name) {
  S.view = 'item'; renderNav();
  RC.sel = name; RC.selKind = kind; RC.job = null;
  const url = kind === 'iq' ? `/api/iq/${encodeURIComponent(name)}/meta` : `/api/recordings/${encodeURIComponent(name)}/meta`;
  RC.meta = await fetch(url).then((r) => (r.ok ? r.json() : null)).catch(() => null);
  if (!RC.meta) { toast('That recording no longer exists'); location.hash = '#rec'; return; }
  if (!RC.kinds || !Object.keys(RC.kinds).length) RC.kinds = (await fetch('/api/iq').then((r) => r.json()).catch(() => ({}))).kinds || {};
  if (!RC.akinds || !Object.keys(RC.akinds).length) RC.akinds = (await fetch('/api/recordings').then((r) => r.json()).catch(() => ({}))).kinds || {};
  const m = RC.meta;
  const when = m.start ? new Date(m.start * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'medium' }) : '';
  $('#it-sub').textContent = [kind === 'iq' ? 'I/Q capture' : 'Audio recording', when, m.duration != null ? `${m.duration} s` : '',
    m.source && m.source !== 'manual' ? `from ${m.source}` : ''].filter(Boolean).join(' · ');
  $('#it-dl').href = kind === 'iq' ? `/api/iq/${encodeURIComponent(name)}` : `/api/recordings/${encodeURIComponent(name)}?download=1`;
  rcFillDecoderOpts();
  rcRenderReport();
  rcPickSuggested(m.analysis);
  $('#iq-job').innerHTML = '<div class="muted">Run Identify or a decoder to see results here.</div>';
  plSetup(kind, name);
  if (!m.analysis) rcRun('analyze');
}
function route() {
  const h = decodeURIComponent(location.hash || '');
  const m = /^#rec\/(audio|iq)\/(.+)$/.exec(h);
  if (m) return rcOpenItem(m[1], m[2]);
  if (h === '#rec' && S.view !== 'rec') { S.view = 'rec'; renderNav(); loadRecordings(); }
}
window.addEventListener('hashchange', route);
$('#it-back').onclick = () => { plStop(); location.hash = '#rec'; };
$('#it-del').onclick = async () => {
  const kind = RC.selKind, name = RC.sel; if (!name) return;
  if (!confirm(`Delete this recording${kind === 'iq' ? ' and anything decoded from it' : ''}? This cannot be undone.`)) return;
  const r = await fetch((kind === 'iq' ? '/api/iq/' : '/api/recordings/') + encodeURIComponent(name), { method: 'DELETE' });
  if (r.status === 409) return toast('Still recording — stop it first');
  plStop(); RC.sel = null; RC.tab = kind; location.hash = '#rec'; rcTab(kind);
};

/* ---- player: spectrogram + playhead, click to seek, speed, loop, volume ---- */
const PL = { kind: null, name: null };
function plSetup(kind, name) {
  plStop();
  PL.kind = kind; PL.name = name;
  const img = $('#it-spec'), msg = $('#it-spec-msg');
  msg.textContent = 'drawing spectrogram…'; img.removeAttribute('src');
  img.onload = () => { msg.textContent = ''; };
  img.onerror = () => { msg.textContent = 'no spectrogram (still recording?)'; };
  img.src = `/api/spectrogram/${kind}/${encodeURIComponent(name)}?v=${Date.now() % 1e7}`;
  $('#it-listen-as').hidden = kind !== 'iq';
  if (kind === 'iq') {
    const an = RC.meta.analysis || {};
    const sug = (an.suggest || '').startsWith('audio:') ? an.suggest.slice(6) : (RC.meta.mode || 'NFM');
    opts($('#it-mode'), Object.keys(S.modes).map((x) => [x, x]), sug);
    plSrc(null);
    plMakeAudio();  // demodulate to audio automatically so it can be played right away
  } else plSrc(`/api/recordings/${encodeURIComponent(name)}`);
}
function plSrc(url) {
  const a = $('#it-audio');
  $('#it-noaudio').hidden = !!url || PL.kind !== 'iq';
  $('#it-play').disabled = !url;
  if (!url) { a.removeAttribute('src'); a.load(); plTick(); return; }
  a.src = url; a.playbackRate = +$('#it-rate').value; a.volume = +$('#it-vol').value; a.loop = $('#it-loop').checked;
  if (RC.autoplay) { a.play().catch(() => {}); RC.autoplay = false; }
}
function plMakeAudio() {
  if (!RC.sel || RC.selKind !== 'iq') return;
  PL.wantAudio = true;
  $('#it-noaudio').hidden = false; $('#it-noaudio').textContent = `Making audio (${$('#it-mode').value})…`;
  send({ t: 'job_start', file: RC.sel, kind: 'audio', opts: { mode: $('#it-mode').value } });
}
$('#it-demod').onclick = plMakeAudio;
$('#it-mode').onchange = plMakeAudio;
function plStop() { const a = $('#it-audio'); a.pause(); }
function plTick() {
  const a = $('#it-audio'), d = a.duration || (RC.meta && RC.meta.duration) || 0, t = a.currentTime || 0;
  $('#it-head').style.left = d ? `${Math.min(100, (t / d) * 100)}%` : '0';
  $('#it-time').textContent = `${fmtLen(t)} / ${fmtLen(d)}`;
  $('#it-play').textContent = a.paused ? '▶' : '❚❚';
}
['timeupdate', 'play', 'pause', 'loadedmetadata', 'ended'].forEach((ev) => $('#it-audio').addEventListener(ev, plTick));
$('#it-play').onclick = () => { const a = $('#it-audio'); if (!a.src) return; a.paused ? a.play() : a.pause(); };
$('#it-spec-wrap').addEventListener('click', (e) => {
  const a = $('#it-audio'); if (!a.duration) return;
  const r = e.currentTarget.getBoundingClientRect();
  a.currentTime = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * a.duration;
  if (a.paused) a.play();
});
$('#it-rate').onchange = (e) => { $('#it-audio').playbackRate = +e.target.value; };
$('#it-vol').oninput = (e) => { $('#it-audio').volume = +e.target.value; };
$('#it-loop').onchange = (e) => { $('#it-audio').loop = e.target.checked; };
document.addEventListener('keydown', (e) => {
  if (S.view !== 'item' || e.target.matches('input,select,textarea')) return;
  if (e.key === ' ') { e.preventDefault(); $('#it-play').click(); }
});
function rcPickSuggested(an) {
  const kinds = RC.selKind === 'audio' ? RC.akinds : RC.kinds;
  const sg = (an && an.suggest) || '';
  if (sg.startsWith('audio:') && kinds.audio) { $('#iq-kind').value = 'audio'; $('#iq-mode').value = sg.slice(6); }
  else if (kinds[sg]) $('#iq-kind').value = sg;
  else $('#iq-kind').value = 'analyze';
  rcOpts();
}
function rcRenderReport() {
  const m = RC.meta || {}, a = m.analysis;
  $('#iq-title').textContent = `${m.freq ? mhz(m.freq, 4) + ' MHz' : 'Recording'}${m.name ? ' · ' + m.name : ''}${RC.selKind === 'audio' ? ' · audio' : ' · I/Q'}`;
  const kv = (pairs) => `<dl class="kvs">${pairs.filter(([, v]) => v != null && v !== '').map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join('')}</dl>`;
  let html = '';
  if (a) {
    const M = a.measurements || {};
    html += `<div>${sigTag(a.type, '')}</div><div class="rep-big">${esc(a.label)}</div>
      <div class="rep-conf" title="confidence"><i style="width:${Math.round((a.confidence || 0) * 100)}%"></i></div>`;
    html += kv([['Bandwidth', M.occupied_bw_hz != null ? (M.occupied_bw_hz / 1000).toFixed(1) + ' kHz' : null],
      ['SNR', M.snr_db != null ? M.snr_db + ' dB' : null], ['Level', M.level_db != null ? M.level_db + ' dB' : null],
      ['Offset', M.center_offset_hz != null ? M.center_offset_hz + ' Hz' : null],
      ['Deviation', M.deviation_hz != null ? (M.deviation_hz / 1000).toFixed(2) + ' kHz' : null],
      ['Symbol rate', M.symbol_rate ? M.symbol_rate + ' baud' : null], ['FSK levels', M.fsk_levels],
      ['Color code', M.color_code], ['CTCSS', M.ctcss_hz ? M.ctcss_hz + ' Hz' : null], ['DTMF', M.dtmf],
      ['LoRa', M.lora_sf ? `SF${M.lora_sf} · ${M.lora_bw_hz / 1000} kHz` : null],
      ['Bursts', M.bursts ? `${M.bursts}${M.burst_ms_median ? ' · ' + M.burst_ms_median + ' ms' : ''}${M.burst_period_ms ? ' every ' + M.burst_period_ms + ' ms' : ''}` : null],
      ['Duration', M.duration_s ? M.duration_s + ' s' : null]]);
    if (a.notes && a.notes.length) html += `<ul class="rep-notes">${a.notes.map((n) => `<li>${esc(n)}</li>`).join('')}</ul>`;
  } else html += '<div class="muted">Not identified yet.</div>';
  html += `<div class="muted" style="margin-top:10px">${m.start ? new Date(m.start * 1000).toLocaleString() : ''} · ${m.duration ?? '?'} s · ${m.rate ? m.rate / 1000 + ' kHz' : ''} · ${m.mode || '?'}</div>`;
  if (RC.selKind === 'audio') html += `<div class="iq-note">This is demodulated audio: SSTV, pagers, APRS, NOAA alerts and DTMF decode from it. Meshtastic, RDS and encrypted DMR need an I/Q capture (turn on Record I/Q).</div>`;
  $('#iq-report').innerHTML = html;
}
function rcOpts() {
  const k = $('#iq-kind').value;
  $('#iq-o-audio').hidden = !(k === 'audio' || (k === 'sstv' && RC.selKind === 'iq'));
  $('#iq-o-mesh').hidden = k !== 'mesh';
  $('#iq-o-dmr').hidden = k !== 'dmr';
}
$('#iq-kind').onchange = rcOpts;
$('#iq-analyze').onclick = () => rcRun('analyze');
$('#iq-run').onclick = () => rcRun($('#iq-kind').value);
function rcRun(kind) {
  if (!RC.sel) return;
  const opts = {};
  if (kind === 'audio' || kind === 'sstv') opts.mode = $('#iq-mode').value;
  if (kind === 'mesh') {
    if ($('#iq-preset').value) opts.preset = $('#iq-preset').value;
    if ($('#iq-mkey').value.trim()) { opts.key = $('#iq-mkey').value.trim(); opts.channel = $('#iq-mchan').value.trim() || 'LongFast'; }
  }
  if (kind === 'dmr' && $('#iq-dtype').value && $('#iq-dkey').value.trim()) { opts.key_type = $('#iq-dtype').value; opts.key = $('#iq-dkey').value.trim(); }
  RC.job = { kind, file: RC.sel, status: 'starting' };
  const kinds = RC.selKind === 'audio' ? RC.akinds : RC.kinds;
  $('#iq-job').innerHTML = `<div class="muted">${esc(kinds[kind] || kind)} · starting…</div>`;
  send({ t: 'job_start', file: RC.sel, kind, opts });
}
function rcOnJob(j) {
  if (j.file !== RC.sel) { if (j.status !== 'running' && S.view === 'rec') loadRecordings(); return; }
  if (j.kind === 'audio' && PL.wantAudio && j.file === PL.name) {  // audio for the player, not a "result"
    if (j.status === 'done' && j.result && j.result.audio) { PL.wantAudio = false; plSrc(`${j.result.audio}?v=${j.id}`); }
    else if (j.status === 'error') { PL.wantAudio = false; $('#it-noaudio').textContent = `Couldn't make audio: ${j.error}`; }
    return;
  }
  if (RC.job && RC.job.id && RC.job.id !== j.id && j.started < RC.job.started) return;
  RC.job = j;
  if (j.kind === 'analyze' && j.result) {
    RC.meta.analysis = j.result; rcRenderReport();
    if (j.status === 'done') { rcPickSuggested(j.result); loadRecordings(); }
  }
  let html = `<div class="muted">${esc(j.label)} · ${j.status === 'running' ? 'working…' : j.status === 'done' ? `done in ${j.elapsed}s` : 'failed'}</div>`;
  if (j.error) html += `<div class="ev"><span class="k warn">ERROR</span><div class="m">${esc(j.error)}</div></div>`;
  const r = j.result || {};
  if (r.summary && r.summary.label) html += `<div class="rep-big" style="font-size:14px;margin-top:8px">${esc(r.summary.label)}</div>`;
  if (r.note) html += `<div class="iq-note" style="color:var(--amber)">${esc(r.note)}</div>`;
  if (r.audio) html += `<audio controls src="${esc(r.audio)}"></audio>`;
  if (r.images) html += r.images.map((u) => `<img class="now-img" style="margin-top:8px" src="${esc(u)}">`).join('');
  if (j.kind !== 'analyze') {
    if (j.events.length) html += j.events.slice(-60).reverse().map((ev) => dtItem({ dec: j.kind, ...ev })).join('');
    else if (j.status === 'done') html += `<div class="muted" style="margin-top:6px">Nothing decoded${r.frames != null ? ` (${r.frames} LoRa frames, ${r.crc_errors || 0} bad CRC)` : ''}. ${j.kind === 'mesh' || j.kind === 'dmr' ? 'If the traffic is encrypted, add the key above and decode again.' : ''}</div>`;
  }
  $('#iq-job').innerHTML = html;
}

/* AES-256 key generator (browser crypto) */
$('#kg-gen').onclick = () => {
  const k = crypto.getRandomValues(new Uint8Array(32));
  $('#kg-b64').value = btoa(String.fromCharCode(...k));
  $('#kg-hex').value = [...k].map((b) => b.toString(16).padStart(2, '0')).join('').toUpperCase();
};
$('#v-item').addEventListener('click', async (e) => {
  const id = e.target.dataset.copy; if (!id) return;
  const v = $('#' + id).value; if (!v) return toast('Generate a key first');
  try { await navigator.clipboard.writeText(v); toast('Copied'); } catch { $('#' + id).select(); document.execCommand('copy'); toast('Copied'); }
});
$('#kg-mesh').onclick = () => {
  if (!$('#kg-b64').value) $('#kg-gen').click();
  $('#iq-kind').value = 'mesh'; rcOpts(); $('#iq-mkey').value = $('#kg-b64').value;
  if (!$('#iq-mchan').value) $('#iq-mchan').focus();
};
$('#kg-dmr').onclick = () => {
  if (!$('#kg-hex').value) $('#kg-gen').click();
  $('#iq-kind').value = 'dmr'; rcOpts(); $('#iq-dtype').value = 'aes'; $('#iq-dkey').value = $('#kg-hex').value;
};
$('#reciq').onchange = (e) => send({ t: 'set', rec_iq: e.target.checked });

/* ------------------------------------------------------------------ maps (Leaflet; tiles come from this box, which caches them) */
const HAS_L = typeof L !== 'undefined';
const LM = { st: null, maps: [], setMap: null, areaLayer: null, md: null };
const fmtBytes = (b) => (b >= 1e9 ? (b / 1e9).toFixed(2) + ' GB' : b >= 1e6 ? (b / 1e6).toFixed(1) + ' MB' : Math.round((b || 0) / 1e3) + ' kB');
const tileSrc = () => (LM.st ? LM.st.source : 'topo');
function tileLayer() {
  return L.tileLayer(`/api/tiles/{z}/{x}/{y}.png?s=${tileSrc()}`, {
    maxZoom: 19, maxNativeZoom: LM.st?.max_zoom || 19, attribution: esc(LM.st?.attribution || '© OpenStreetMap contributors'),
  });
}
const defaultCenter = () => (S.station.lat != null ? [S.station.lat, S.station.lon] : [39.5, -98.35]);
const defaultZoom = () => (S.station.lat != null ? 9 : 4);
function makeMap(el, view) {
  if (!HAS_L) { el.innerHTML = '<div class="empty">The map library didn’t load.</div>'; return null; }
  const m = L.map(el, { worldCopyJump: true, zoomSnap: 0.5, tap: true });
  m.attributionControl.setPrefix(false);
  m._wlTiles = tileLayer().addTo(m); m._wlSrc = tileSrc();
  m.setView(view?.center || defaultCenter(), view?.zoom || defaultZoom());
  new ResizeObserver(() => { if (el.offsetParent) m.invalidateSize(); }).observe(el);
  LM.maps.push(m);
  return m;
}
function dropMap(m) { if (!m) return; m.remove(); LM.maps = LM.maps.filter((x) => x !== m); }
function mapsRefreshSize() { for (const m of LM.maps) if (m.getContainer().offsetParent) m.invalidateSize(); }

/* ADS-B map */
const AM = { map: null, view: 'map', planes: {}, station: null, fitted: false };
function adsbMapInit() {
  if (AM.view !== 'map') return;
  if (AM.map) { AM.map.invalidateSize(); renderAdsbMap(); return; }
  AM.map = makeMap($('#a-map'));
  if (!AM.map) return;
  adsbStation(); renderAdsbMap();
}
$('#a-view').addEventListener('click', (e) => {
  const v = e.target.dataset.v; if (!v) return;
  AM.view = v; $$('#a-view button').forEach((b) => b.classList.toggle('active', b.dataset.v === v));
  $('#a-map').hidden = v !== 'map'; $('#radar').hidden = v !== 'radar'; $('#a-hint').hidden = v !== 'radar';
  if (v === 'map') adsbMapInit(); else requestAnimationFrame(drawRadar);
});
function adsbStation() {
  if (!AM.map) return;
  if (AM.station) { AM.station.remove(); AM.station = null; }
  const st = S.station; if (st.lat == null) return;
  const g = L.layerGroup();
  for (const nm of [25, 50, 100, 150, 200]) {
    L.circle([st.lat, st.lon], { radius: nm * 1852, color: '#9bbd4a', weight: 1, opacity: 0.28, fill: false, interactive: false }).addTo(g);
    L.marker([st.lat + nm / 60, st.lon], { interactive: false, icon: L.divIcon({ className: 'ring-lbl', html: `${nm} nm`, iconSize: [44, 14], iconAnchor: [22, 7] }) }).addTo(g);
  }
  L.circleMarker([st.lat, st.lon], { radius: 6, color: '#0c0d09', weight: 2, fillColor: '#9bbd4a', fillOpacity: 1 }).bindTooltip('Receiver').addTo(g);
  AM.station = g.addTo(AM.map);
}
const PLANE = 'M0,-11 L2,-4 L10,1 L10,3 L2,1 L1.5,7 L4.5,9.5 L4.5,11 L0,9.8 L-4.5,11 L-4.5,9.5 L-1.5,7 L-2,1 L-10,3 L-10,1 L-2,-4 Z';
function planeIcon(a, sel) {
  return L.divIcon({ className: 'plane-ic' + (sel ? ' sel' : ''), iconSize: [28, 28], iconAnchor: [14, 14],
    html: `<svg viewBox="-13 -13 26 26" style="transform:rotate(${Math.round(a.track || 0)}deg)"><path d="${PLANE}" fill="${altColor(a.alt)}"/></svg><span>${esc(a.flight || a.hex)}</span>` });
}
function planePopup(a) {
  const alt = a.alt == null ? '' : a.alt === 'ground' ? 'on the ground' : `${a.alt.toLocaleString()} ft`;
  return `<b>${esc(a.flight || a.hex)}</b><br><span class="pm">hex ${a.hex}${a.squawk ? ' · squawk ' + a.squawk : ''}</span><br>` +
    [alt, a.gs != null && Math.round(a.gs) + ' kt', a.track != null && Math.round(a.track) + '°'].filter(Boolean).join(' · ') +
    (a.dist != null ? `<br>${a.dist} nm away` : '') + (a.rssi != null ? ` · ${a.rssi.toFixed(1)} dBFS` : '');
}
function renderAdsbMap() {
  if (!AM.map || S.view !== 'adsb' || AM.view !== 'map') return;
  const ac = (S.adsb?.aircraft || []).filter((a) => a.lat != null);
  const alive = new Set();
  for (const a of ac) {
    alive.add(a.hex);
    const sel = a.hex === selHex, key = [Math.round(a.track || 0), a.alt, a.flight, sel].join('|');
    let p = AM.planes[a.hex];
    if (!p) {
      p = AM.planes[a.hex] = {
        trail: L.polyline([], { weight: 2, opacity: 0.55, interactive: false }).addTo(AM.map),
        m: L.marker([a.lat, a.lon], { icon: planeIcon(a, sel), riseOnHover: true }).addTo(AM.map).bindPopup('', { autoPan: false }),
        key,
      };
      p.m.on('click', () => { selHex = a.hex; renderAdsb(); });
    } else if (p.key !== key) { p.m.setIcon(planeIcon(a, sel)); p.key = key; }
    p.m.setLatLng([a.lat, a.lon]); p.m.setZIndexOffset(sel ? 1000 : 0); p.m.setPopupContent(planePopup(a));
    p.trail.setLatLngs(a.trail || []); p.trail.setStyle({ color: altColor(a.alt) });
  }
  for (const h of Object.keys(AM.planes)) if (!alive.has(h)) { AM.planes[h].m.remove(); AM.planes[h].trail.remove(); delete AM.planes[h]; }
  if (!AM.fitted && S.station.lat == null && ac.length) {
    AM.map.fitBounds(L.latLngBounds(ac.map((a) => [a.lat, a.lon])).pad(0.3), { maxZoom: 10 }); AM.fitted = true;
  }
}

/* Meshtastic map (Data page, Meshtastic decoder → Map) */
DT.meshView = 'nodes';
const MM = { map: null, nodes: {}, fitted: false };
function meshMapInit() {
  if (MM.map) { requestAnimationFrame(() => MM.map.invalidateSize()); return; }
  MM.map = makeMap($('#dt-map'));
}
const ago2 = (t) => { const s = Math.max(0, Date.now() / 1000 - t); return s < 90 ? Math.round(s) + ' s ago' : s < 5400 ? Math.round(s / 60) + ' min ago' : s < 172800 ? Math.round(s / 3600) + ' h ago' : Math.round(s / 86400) + ' days ago'; };
function nodePopup(n) {
  return `<b>${esc(n.long_name || n.id)}</b>${n.short_name ? ` <span class="pm">${esc(n.short_name)}</span>` : ''}<br><span class="pm">${esc(n.id)}${n.hw ? ' · ' + esc(n.hw) : ''}</span><br>` +
    `${n.lat.toFixed(5)}, ${n.lon.toFixed(5)}${n.alt != null ? ' · ' + n.alt + ' m' : ''}<br>` +
    [n.battery != null && 'battery ' + n.battery + '%', n.hops != null && n.hops + ' hop' + (n.hops === 1 ? '' : 's'), n.snr != null && 'SNR ' + n.snr].filter(Boolean).join(' · ') +
    `<br><span class="pm">position ${n.pos_time ? ago2(n.pos_time) : ''} · heard ${n.last ? ago2(n.last) : ''}</span>`;
}
function meshMapRender() {
  if (!MM.map) return;
  const pos = DT.nodes.filter((n) => n.lat != null && n.lon != null);
  const alive = new Set();
  for (const n of pos) {
    alive.add(n.id);
    const old = Date.now() / 1000 - (n.pos_time || n.last || 0) > 3 * 3600;
    const key = `${n.short_name || n.long_name || n.id}|${old}`;
    let o = MM.nodes[n.id];
    const icon = () => L.divIcon({ className: 'node-ic' + (old ? ' old' : ''), iconSize: [16, 16], iconAnchor: [8, 8],
      html: `<i></i><span>${esc(n.short_name || n.long_name || n.id)}</span>` });
    if (!o) {
      o = MM.nodes[n.id] = {
        t: L.polyline([], { color: '#c8a2ff', weight: 2, opacity: 0.6, dashArray: '4 5', interactive: false }).addTo(MM.map),
        m: L.marker([n.lat, n.lon], { icon: icon() }).addTo(MM.map).bindPopup(''), key,
      };
    } else if (o.key !== key) { o.m.setIcon(icon()); o.key = key; }
    o.m.setLatLng([n.lat, n.lon]); o.m.setPopupContent(nodePopup(n));
    o.t.setLatLngs((n.track || []).map((p) => [p[0], p[1]]));
  }
  for (const id of Object.keys(MM.nodes)) if (!alive.has(id)) { MM.nodes[id].m.remove(); MM.nodes[id].t.remove(); delete MM.nodes[id]; }
  if (!MM.fitted && pos.length && MM.map.getContainer().offsetParent) {
    MM.map.fitBounds(L.latLngBounds(pos.map((n) => [n.lat, n.lon])).pad(0.4), { maxZoom: 13 }); MM.fitted = true;
  }
}
function meshView(v) {
  DT.meshView = v; $$('#dt-meshview button').forEach((b) => b.classList.toggle('active', b.dataset.v === v)); dtRenderNow();
}
$('#dt-meshview').addEventListener('click', (e) => { if (e.target.dataset.v) meshView(e.target.dataset.v); });
$('#dt-now-body').addEventListener('click', (e) => {
  const tr = e.target.closest('tr[data-node].haspos'); if (!tr) return;
  meshView('map');
  setTimeout(() => {
    const o = MM.nodes[tr.dataset.node]; if (!o || !MM.map) return;
    MM.map.setView(o.m.getLatLng(), Math.max(MM.map.getZoom(), 13)); o.m.openPopup();
  }, 120);
});
$('#dt-forget').onclick = () => { if (confirm('Forget every Meshtastic node heard so far, including their positions?')) send({ t: 'mesh_nodes_clear' }); };
$('#dt-expand').onclick = () => cardFull($('#dt-now'));
$('#dt-decexp').onclick = () => cardFull($('#dt-deccard'));
function cardFull(card, on) {
  const full = on ?? !card.classList.contains('fs');
  if (full) $$('.card.fs').forEach((c) => c !== card && cardFull(c, false));
  card.classList.toggle('fs', full);
  document.body.classList.toggle('has-fs', !!$('.card.fs'));
  const b = card.querySelector('.fs-btn'); if (b) b.textContent = full ? '✕' : '⤢';
  requestAnimationFrame(mapsRefreshSize);
}
/* filter the decoded list (works the same for every decoder) */
function dtFilterMatch(el, q) { return !q || el.textContent.toLowerCase().includes(q); }
function dtApplyFilter() {
  const q = $('#dt-filter').value.trim().toLowerCase();
  let n = 0;
  for (const el of $$('#dt-feed .ev')) { const ok = dtFilterMatch(el, q); el.hidden = !ok; n += ok; }
  $('#dt-count').textContent = q ? `${n} of ${DT.events.filter((e) => e.event !== 'progress').length}` : DT.events.filter((e) => e.event !== 'progress').length;
}
$('#dt-filter').addEventListener('input', dtApplyFilter);

/* a decoded item, big */
function openEvent(e) {
  const s = dtSummary(e);
  if (LM.md) { dropMap(LM.md); LM.md = null; }
  $('#md-title').innerHTML = `<span class="sig-tag ${s.warn ? 't-same' : ''}">${esc(s.k)}</span><span class="muted">${e.ts ? new Date(e.ts * 1000).toLocaleString() : ''}</span>`;
  const flat = [];
  const walk = (o, pre) => {
    for (const [k, v] of Object.entries(o)) {
      if (!pre && ['t', '_id', 'event', 'dec', 'ts'].includes(k)) continue;
      if (v == null || v === '') continue;
      if (typeof v === 'object' && !Array.isArray(v)) walk(v, pre + k + '.');
      else flat.push([pre + k, Array.isArray(v) ? v.join(', ') : v]);
    }
  };
  walk(e, '');
  const lat = e.data?.lat ?? e.lat, lon = e.data?.lon ?? e.lon;
  $('#md-body').innerHTML = `<div class="md-main">${esc(s.m)}</div>${s.d ? `<div class="md-sub">${esc(s.d)}</div>` : ''}
    ${s.img ? `<a href="${esc(s.img)}" target="_blank"><img class="md-img" src="${esc(s.img)}"></a>` : ''}
    ${lat != null && lon != null ? '<div class="map md-map" id="md-map"></div>' : ''}
    ${flat.length ? `<dl class="kvs md-kvs">${flat.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl>` : ''}
    <div class="row tight"><button class="btn" id="md-copy">Copy</button><span class="spacer"></span></div>`;
  $('#md-copy').onclick = () => {
    const txt = [s.k, s.m, s.d, ...flat.map(([k, v]) => `${k}: ${v}`)].filter(Boolean).join('\n');
    (navigator.clipboard ? navigator.clipboard.writeText(txt) : Promise.reject()).then(() => toast('Copied'), () => toast('Copy not available here'));
  };
  $('#modal').hidden = false;
  document.body.classList.add('has-modal');
  if (lat != null && lon != null && HAS_L) {
    LM.md = makeMap($('#md-map'), { center: [lat, lon], zoom: 13 });
    L.circleMarker([lat, lon], { radius: 8, color: '#0c0d09', weight: 2, fillColor: '#c8a2ff', fillOpacity: 1 }).addTo(LM.md);
  }
  $('#md-close').focus();
}
function closeModal() {
  $('#modal').hidden = true; document.body.classList.remove('has-modal');
  if (LM.md) { dropMap(LM.md); LM.md = null; }
}
document.addEventListener('click', (e) => {
  const el = e.target.closest('.ev[data-ev]');
  if (!el || e.target.closest('a, button, audio, input, select, #modal')) return;
  const ev = EVMAP.get(+el.dataset.ev); if (ev) openEvent(ev);
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && e.target.matches?.('.ev[data-ev]')) { const ev = EVMAP.get(+e.target.dataset.ev); if (ev) openEvent(ev); }
  if (e.key !== 'Escape') return;
  if (!$('#modal').hidden) closeModal();
  else if ($('.card.fs')) cardFull($('.card.fs'), false);
});
$('#md-close').onclick = closeModal;
$('#modal').addEventListener('click', (e) => { if (e.target.id === 'modal') closeModal(); });

/* settings page */
let ACC = null;
const goView = (v) => $(`#nav button[data-view="${v}"]`)?.click();
async function postJson(url, body) {
  const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || r.statusText);
  return j;
}
function accRender() {
  $('#pwwarn').hidden = !(ACC && ACC.default);
  if (!ACC) return;
  $('#ac-user').textContent = ACC.user;
  if (!editing($('#ac-name'))) $('#ac-name').value = ACC.user;
}
$('#pwwarn-go').onclick = (e) => { e.preventDefault(); goView('settings'); setTimeout(() => $('#ac-new').focus(), 100); };
$('#ac-save').onclick = async () => {
  const pw = $('#ac-new').value;
  if (pw !== $('#ac-new2').value) return toast('The new passwords don’t match');
  if (!$('#ac-cur').value) return toast('Enter your current password');
  try {
    ACC = { ...(await postJson('/api/account', { current: $('#ac-cur').value, user: $('#ac-name').value, password: pw })), tls: ACC?.tls };
    ['#ac-new', '#ac-new2', '#ac-cur'].forEach((s) => { $(s).value = ''; });
    accRender(); toast(pw ? 'Password changed' : 'Account saved');
  } catch (err) { toast(err.message); }
};
$('#ac-logout').onclick = async () => { await fetch('/api/logout', { method: 'POST' }).catch(() => null); location.href = '/login'; };

async function tlsLoad() {
  const t = await fetch('/api/tls').then((r) => r.json()).catch(() => null);
  if (t) tlsRender(t);
}
function tlsRender(t) {
  const pill = $('#tls-pill');
  pill.textContent = location.protocol !== 'https:' && !t.enabled ? 'HTTPS off (TLS=0)' : !t.present ? 'no certificate' : t.self_signed ? 'self-signed' : 'your certificate';
  pill.className = 'pill ' + (t.enabled && !t.self_signed ? 'fix' : t.enabled ? 'tracking' : 'searching');
  if (!t.present) { $('#tls-info').innerHTML = ''; return; }
  const exp = new Date(t.expires * 1000).toLocaleDateString();
  const rows = [['Subject', t.subject], ['Issuer', t.self_signed ? 'self-signed' : t.issuer], ['Names', t.names.join(', ')],
    ['Expires', `${exp} (${t.days_left} days)`], ['Chain', t.chain > 1 ? `${t.chain} certificates` : 'server certificate only'], ['SHA-256', t.fingerprint]];
  $('#tls-info').innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join('');
}
const readInto = (fileSel, areaSel) => { $(fileSel).onchange = async (e) => { const f = e.target.files[0]; if (f) $(areaSel).value = await f.text(); }; };
readInto('#tls-certf', '#tls-cert'); readInto('#tls-keyf', '#tls-key');
$('#tls-save').onclick = async () => {
  const cert = $('#tls-cert').value.trim(), key = $('#tls-key').value.trim();
  if (!cert || !key) return toast('Choose or paste both the certificate and the private key');
  try {
    tlsRender(await postJson('/api/tls', { cert, key }));
    $('#tls-key').value = ''; $('#tls-keyf').value = '';
    toast('Certificate installed. Reload the page to use it.');
  } catch (err) { toast(err.message); }
};
$('#tls-reset').onclick = async () => {
  if (!confirm('Replace the current certificate with a new self-signed one?')) return;
  try { tlsRender(await postJson('/api/tls/reset')); toast('New self-signed certificate. Reload the page to use it.'); } catch (err) { toast(err.message); }
};

function mapsOnStatus(m) {
  LM.st = m;
  if (HAS_L) for (const mp of LM.maps) {
    if (mp._wlSrc === m.source) continue;
    mp._wlTiles.remove(); mp._wlTiles = tileLayer().addTo(mp); mp._wlSrc = m.source;
  }
  opts($('#mp-src'), [...Object.entries(m.sources), ['custom', 'Custom tile server…']], m.settings.source);
  $('#mp-url').hidden = m.settings.source !== 'custom';
  if (!editing($('#mp-url'))) $('#mp-url').value = m.settings.custom_url || '';
  $('#mp-off').checked = !!m.settings.offline;
  $('#mp-usage').textContent = `${m.tiles.toLocaleString()} tiles stored · ${fmtBytes(m.bytes)}`;
  const zs = Array.from({ length: m.max_zoom + 1 }, (_, i) => [i, i]);
  opts($('#mp-zmin'), zs, $('#mp-zmin').value || 0);
  opts($('#mp-zmax'), zs, Math.min(+($('#mp-zmax').value || 14), m.max_zoom));
  $('#mp-areas').innerHTML = m.areas.length ? m.areas.slice().reverse().map((a) => `<li data-area="${esc(a.name)}">
      <span class="n">${esc(a.name)}</span>${a.complete ? '' : '<span class="m" title="Some tiles failed or the download was cancelled">partial</span>'}
      <div class="meta">zoom ${a.zmin}–${a.zmax} · ${a.total.toLocaleString()} tiles · ${fmtBytes(a.bytes)} · ${esc(m.sources[a.source] || a.source)}</div>
      <div class="acts"><button data-act="view">Show</button><button data-act="del" class="del">Delete</button></div></li>`).join('')
    : '<li class="muted" style="cursor:default">None yet.</li>';
  $('#mp-note').textContent = m.source === 'custom' ? '' :
    `${m.label} tiles come from volunteer-run servers, so downloads are kept small (up to ${m.max_tiles.toLocaleString()} tiles per area) and slow. For large areas, use your own tile server (Custom).`;
  if (LM.areaLayer) {
    LM.areaLayer.clearLayers();
    for (const a of m.areas) L.rectangle([[a.bbox[0], a.bbox[1]], [a.bbox[2], a.bbox[3]]], { color: '#9bbd4a', weight: 1, fillOpacity: 0.06, interactive: false }).addTo(LM.areaLayer);
  }
  if (m.job) mapsOnJob(m.job);
  mpEstimate();
}
function mapsOnJob(j) {
  const run = j.state === 'running' || j.state === 'cancelling';
  $('#mp-pbar').hidden = !run; $('#mp-cancel').hidden = !run; $('#mp-dl').disabled = run;
  $('#mp-pbar i').style.width = (100 * j.done / Math.max(1, j.total)).toFixed(1) + '%';
  $('#mp-prog').textContent = run
    ? `Downloading “${j.name}”: ${j.done.toLocaleString()} / ${j.total.toLocaleString()} tiles · ${fmtBytes(j.bytes)}${j.failed ? ` · ${j.failed} failed` : ''}`
    : j.state === 'done' ? `“${j.name}” ready offline: ${j.total.toLocaleString()} tiles, ${fmtBytes(j.bytes)}${j.failed ? ` (${j.failed} failed; download again to retry)` : ''}`
      : j.state === 'cancelled' ? `Download of “${j.name}” cancelled (${j.done.toLocaleString()} tiles kept)` : '';
}
let mpEstT;
function mpBbox() {
  const b = LM.setMap.getBounds();
  const c = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  return [c(b.getSouth(), -85, 85), c(b.getWest(), -180, 180), c(b.getNorth(), -85, 85), c(b.getEast(), -180, 180)];
}
function mpEstimate() {
  if (!LM.setMap || !LM.st || !$('#mp-map').offsetParent) return;
  clearTimeout(mpEstT);
  mpEstT = setTimeout(async () => {
    const [s, w, n, e] = mpBbox(), zmin = +$('#mp-zmin').value, zmax = +$('#mp-zmax').value;
    if (zmin > zmax) { $('#mp-est').textContent = 'The first zoom must not be above the second.'; $('#mp-dl').disabled = true; return; }
    const r = await fetch(`/api/maps/estimate?s=${s}&w=${w}&n=${n}&e=${e}&zmin=${zmin}&zmax=${zmax}`).then((x) => x.json()).catch(() => null);
    if (!r) return;
    const over = r.tiles > r.max_tiles;
    $('#mp-est').innerHTML = `Visible area, zoom ${zmin}–${r.zmax}: <b>${r.tiles.toLocaleString()}</b> tiles (about ${fmtBytes(r.tiles * 40000)})` +
      (over ? ` <span class="warn">· over the ${r.max_tiles.toLocaleString()} limit: zoom in or lower the max zoom</span>` : '');
    const running = LM.st.job && (LM.st.job.state === 'running' || LM.st.job.state === 'cancelling');
    $('#mp-dl').disabled = over || running || LM.st.settings.offline;
  }, 250);
}
$('#mp-zmin').onchange = mpEstimate; $('#mp-zmax').onchange = mpEstimate;
const mapsSet = (body) => postJson('/api/maps', body).catch((err) => toast(err.message));
$('#mp-src').onchange = (e) => { if (e.target.value === 'custom') { $('#mp-url').hidden = false; $('#mp-url').focus(); if (!$('#mp-url').value) return; } mapsSet({ source: e.target.value, custom_url: $('#mp-url').value }); };
$('#mp-url').onchange = (e) => mapsSet({ source: 'custom', custom_url: e.target.value });
$('#mp-off').onchange = (e) => mapsSet({ offline: e.target.checked });
$('#mp-dl').onclick = async () => {
  const name = $('#mp-name').value.trim() || `Area ${new Date().toLocaleDateString()}`;
  try { mapsOnJob(await postJson('/api/maps/download', { name, bbox: mpBbox(), zmin: +$('#mp-zmin').value, zmax: +$('#mp-zmax').value })); $('#mp-name').value = ''; }
  catch (err) { toast(err.message); }
};
$('#mp-cancel').onclick = () => postJson('/api/maps/cancel').catch(() => {});
$('#mp-clear').onclick = () => { if (confirm('Delete every stored map tile, including downloaded areas?')) postJson('/api/maps/clear').catch((err) => toast(err.message)); };
$('#mp-areas').addEventListener('click', (e) => {
  const li = e.target.closest('li[data-area]'), act = e.target.dataset.act; if (!li || !act) return;
  const a = LM.st.areas.find((x) => x.name === li.dataset.area); if (!a) return;
  if (act === 'view' && LM.setMap) LM.setMap.fitBounds([[a.bbox[0], a.bbox[1]], [a.bbox[2], a.bbox[3]]]);
  if (act === 'del' && confirm(`Delete the offline map “${a.name}”?`)) postJson('/api/maps/area/delete', { name: a.name }).catch((err) => toast(err.message));
});
function setShow() {
  tlsLoad(); accRender();
  if (!LM.setMap && HAS_L) {
    LM.setMap = makeMap($('#mp-map'));
    LM.areaLayer = L.layerGroup().addTo(LM.setMap);
    LM.setMap.on('moveend', mpEstimate);
    if (!$('#mp-zmax').dataset.set) { $('#mp-zmax').dataset.set = 1; }
  }
  fetch('/api/maps').then((r) => r.json()).then(mapsOnStatus).catch(() => {});
  requestAnimationFrame(mapsRefreshSize);
}
$('#set-loc').onclick = () => send({ t: 'station', lat: $('#set-lat').value, lon: $('#set-lon').value });
$('#set-geo').onclick = () => {
  if (!navigator.geolocation) return toast('Location isn’t available in this browser');
  navigator.geolocation.getCurrentPosition(
    (p) => { $('#set-lat').value = p.coords.latitude.toFixed(4); $('#set-lon').value = p.coords.longitude.toFixed(4); $('#set-loc').click(); },
    () => toast('Location unavailable (allow location access for this site)'));
};

/* ------------------------------------------------------------------ export lists: TXT / CSV / PDF (all made in the browser) */
const tstr = (t) => (t ? new Date(t * 1000).toLocaleString([], { dateStyle: 'short', timeStyle: 'medium' }) : '');
const fq = (f) => (f ? String(+(f / 1e6).toFixed(6)) : '');
const CHAN_COLS = ['Frequency (MHz)', 'Name', 'Band', 'Mode', 'Bandwidth (kHz)', 'SNR (dB)', 'Heard', 'Last heard'];
const chanRows = (items) => items.map((c) => [fq(c.freq), c.name || '', c.band || '', c.mode || '', c.bw ? +(c.bw / 1000).toFixed(2) : '',
  c.snr ?? '', c.hits ?? '', tstr(c.last)]);
function evFields(e) {
  const out = [];
  const walk = (o, pre) => {
    for (const [k, v] of Object.entries(o)) {
      if (!pre && ['t', '_id', 'event', 'dec', 'ts'].includes(k)) continue;
      if (v == null || v === '') continue;
      if (typeof v === 'object' && !Array.isArray(v)) walk(v, pre + k + '.');
      else out.push(`${pre}${k}=${Array.isArray(v) ? v.join(',') : v}`);
    }
  };
  walk(e, '');
  return out.join('; ');
}
function decodedTable(title, evs) {
  return { title, cols: ['Time', 'Decoder', 'Type', 'Message', 'Details', { h: 'All fields', pdf: false }],
    rows: evs.map((e) => { const s = dtSummary(e); return [tstr(e.ts), (e.dec || '').toUpperCase(), s.k, s.m || '', (s.d || '').replace(/\s*\n\s*/g, ' · '), evFields(e)]; }) };
}
const EXPORTS = {
  scan: () => ({ title: 'Scan results', cols: CHAN_COLS, rows: chanRows(scanRows()), note: $('#sc-filter').value ? `filter “${$('#sc-filter').value}”` : '' }),
  radiolist: () => ({ title: 'Channel list – ' + ($('#ls-pick').selectedOptions[0]?.textContent || 'channels'), cols: CHAN_COLS, rows: chanRows(lsFiltered()),
    note: $('#ls-filter').value ? `filter “${$('#ls-filter').value}”` : '' }),
  bookmarks: () => ({ title: 'Bookmarks', cols: CHAN_COLS, rows: chanRows(S.bookmarks) }),
  hits: () => ({ title: 'Auto scan hits', cols: ['Time', 'Frequency (MHz)', 'Channel', 'Length (s)', 'Peak (dB)', 'Signal', 'Audio file', 'I/Q file'],
    rows: AU.hits.filter((h) => !AU.hidden || h.start > AU.hidden).map((h) => [tstr(h.start), fq(h.freq), h.name || '', h.duration ?? '', h.peak ?? '',
      [h.type, h.label].filter(Boolean).join(' '), h.audio || '', h.iq || '']) }),
  decoded: () => {
    const q = $('#dt-filter').value.trim().toLowerCase();
    const evs = DT.events.filter((e) => e.event !== 'progress');
    const t = decodedTable('Decoded data' + (DT.dec && DT.status ? ' – ' + DT.status.decoders[DT.dec].label : ''), evs.slice().reverse());
    if (q) { t.rows = t.rows.filter((r) => r.join(' ').toLowerCase().includes(q)); t.note = `filter “${q}”`; }
    return t;
  },
  meshnodes: () => ({ title: 'Meshtastic nodes', cols: ['Name', 'Short', 'Node', 'Hardware', 'Hops', 'Battery (%)', 'Latitude', 'Longitude', 'Altitude (m)', 'SNR', 'Packets', 'Last heard'],
    rows: DT.nodes.slice().sort((a, b) => b.last - a.last).map((n) => [n.long_name || '', n.short_name || '', n.id, n.hw || '', n.hops ?? '', n.battery ?? '',
      n.lat ?? '', n.lon ?? '', n.alt ?? '', n.snr ?? '', n.packets ?? '', tstr(n.last)]) }),
  aircraft: () => ({ title: 'ADS-B aircraft', cols: ['Flight', 'Hex', 'Squawk', 'Altitude (ft)', 'Speed (kt)', 'Track (°)', 'Latitude', 'Longitude', 'Distance (nm)', 'RSSI'],
    rows: (S.adsb?.aircraft || []).slice().sort((a, b) => (a.dist ?? 1e9) - (b.dist ?? 1e9)).map((a) => [a.flight || '', a.hex, a.squawk ?? '', a.alt ?? '',
      a.gs != null ? Math.round(a.gs) : '', a.track != null ? Math.round(a.track) : '', a.lat ?? '', a.lon ?? '', a.dist ?? '', a.rssi ?? '']) }),
  recordings: () => RC.tab === 'iq'
    ? { title: 'I/Q captures', cols: ['Recorded', 'Frequency (MHz)', 'From', 'Length (s)', 'Size (bytes)', 'Signal', 'File'],
      rows: RC.iq.map((f) => [tstr(f.mtime), fq(f.freq), [f.source, f.label].filter(Boolean).join(' · '), f.duration ?? '', f.size, [f.type, f.type_label].filter(Boolean).join(' '), f.name]) }
    : { title: 'Audio recordings', cols: ['Recorded', 'Frequency (MHz)', 'Mode', 'Length (s)', 'Size (bytes)', 'Signal', 'File'],
      rows: RC.audio.map((f) => { const m = /^(\d{8})-(\d{6})_([\d.]+)MHz_(\w+)\.wav$/.exec(f.name);
        return [tstr(f.mtime), m ? m[3] : '', m ? m[4] : '', f.duration ?? '', f.size, [f.type, f.type_label].filter(Boolean).join(' '), f.name]; }) },
  itemresults: () => {
    const j = RC.job; if (!j || !j.events) return null;
    return { ...decodedTable(`Decoded from ${RC.sel || 'recording'}`, j.events.slice().reverse().map((ev) => ({ dec: j.kind, ...ev }))), note: j.label || '' };
  },
};
function exportGet(key) {
  if (key.startsWith('list:')) {
    const l = S.lists.find((x) => x.name === key.slice(5)); if (!l) return null;
    return { title: 'Saved list – ' + l.name, cols: CHAN_COLS, rows: chanRows(l.items.slice().sort((a, b) => a.freq - b.freq)), note: l.note || '' };
  }
  return EXPORTS[key] ? EXPORTS[key]() : null;
}

/* layout shared by TXT and PDF: wrap each cell into its column */
function wrapCell(s, w, maxLines = 8) {
  s = String(s ?? '').replace(/\s+/g, ' ').trim();
  if (s.length <= w) return [s];
  const out = []; let line = '';
  for (let word of s.split(' ')) {
    while (word.length > w) { if (line) { out.push(line); line = ''; } out.push(word.slice(0, w)); word = word.slice(w); }
    if (!line) line = word; else if (line.length + 1 + word.length <= w) line += ' ' + word; else { out.push(line); line = word; }
  }
  if (line) out.push(line);
  if (out.length > maxLines) { out.length = maxLines; out[maxLines - 1] = out[maxLines - 1].slice(0, w - 1) + '…'; }
  return out;
}
function colWidths(heads, rows, maxTotal, cap) {
  const w = heads.map((h, j) => Math.min(cap, rows.reduce((m, r) => Math.max(m, String(r[j] ?? '').length), Math.min(h.length, 14))));
  const total = () => w.reduce((a, b) => a + b, 0) + 2 * (w.length - 1);
  while (total() > maxTotal) { const i = w.indexOf(Math.max(...w)); if (w[i] <= 6) break; w[i]--; }
  return w;
}
const padR = (s, n) => s + ' '.repeat(Math.max(0, n - s.length));

function toTxt(t, stamp) {
  const heads = t.cols.map((c) => c.h || c);
  const w = colWidths(heads, t.rows, 400, 60);
  const line = (cells) => {
    const parts = cells.map((c, j) => wrapCell(c, w[j], 50));
    const n = Math.max(...parts.map((p) => p.length));
    return Array.from({ length: n }, (_, i) => parts.map((p, j) => padR(p[i] || '', w[j])).join('  ').trimEnd()).join('\r\n');
  };
  return [`${t.title}`, `Waveline SDR · ${stamp} · ${t.rows.length} rows${t.note ? ' · ' + t.note : ''}`, '',
    line(heads), w.map((n) => '-'.repeat(n)).join('  '), ...t.rows.map(line), ''].join('\r\n');
}
function toCsv(t) {
  const q = (v) => {
    let s = String(v ?? '');
    if (/^[=+\-@\t]/.test(s) && isNaN(+s)) s = "'" + s;  // keep spreadsheets from treating text as a formula
    return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  return '﻿' + [t.cols.map((c) => q(c.h || c)), ...t.rows.map((r) => r.map(q))].map((r) => r.join(',')).join('\r\n') + '\r\n';
}
/* a small PDF writer: landscape Letter, Courier table, header row repeated on every page */
function toPdf(t, stamp) {
  const keep = t.cols.map((c, j) => (c.pdf === false ? -1 : j)).filter((j) => j >= 0);
  const heads = keep.map((j) => t.cols[j].h || t.cols[j]);
  const rows = t.rows.map((r) => keep.map((j) => r[j]));
  const PW = 792, PH = 612, M = 36, FS = 7.5, CW = FS * 0.6, LH = FS * 1.4;
  const w = colWidths(heads, rows, Math.floor((PW - 2 * M) / CW), 70);
  const xs = w.map((_, j) => M + CW * (w.slice(0, j).reduce((a, b) => a + b, 0) + 2 * j));
  const tableW = CW * (w.reduce((a, b) => a + b, 0) + 2 * (w.length - 1));
  const enc = (s) => String(s ?? '').replace(/[→⇒]/g, '->').replace(/[—–−]/g, '-').replace(/[“”„]/g, '"').replace(/[‘’]/g, "'").replace(/…/g, '...')
    .replace(/[\u0000-\u001f\u007f-  -​ ]/g, ' ').replace(/[^\u0000-ÿ]/g, '?').replace(/[\\()]/g, '\\$&');
  const txt = (font, size, x, y, s) => `BT /${font} ${size} Tf ${x.toFixed(2)} ${y.toFixed(2)} Td (${enc(s)}) Tj ET\n`;
  // lay rows out into pages
  const top = PH - M - 34, bottom = M + 16, pages = [];
  let cur = [], y = top - LH * 1.6;
  rows.forEach((r) => {
    const cells = r.map((c, j) => wrapCell(c, w[j]));
    const h = Math.max(1, ...cells.map((c) => c.length)) * LH + 2;
    if (y - h < bottom && cur.length) { pages.push(cur); cur = []; y = top - LH * 1.6; }
    cur.push({ cells, y, h }); y -= h;
  });
  pages.push(cur);
  const streams = pages.map((pg, pi) => {
    let s = '';
    s += txt('F3', 13, M, PH - M - 6, t.title);
    s += txt('F4', 8, M, PH - M - 20, `Waveline SDR · ${stamp} · ${rows.length} rows${t.note ? ' · ' + t.note : ''}`);
    s += '0.85 0.88 0.80 rg ' + `${M - 2} ${(top - LH * 1.1).toFixed(2)} ${(tableW + 4).toFixed(2)} ${(LH * 1.5).toFixed(2)} re f 0 g\n`;
    heads.forEach((hd, j) => { s += txt('F2', FS, xs[j], top - LH * 0.55, String(hd).slice(0, w[j])); });
    pg.forEach((r, i) => {
      if (i % 2) s += `0.95 0.95 0.93 rg ${M - 2} ${(r.y - r.h + LH * 0.75).toFixed(2)} ${(tableW + 4).toFixed(2)} ${r.h.toFixed(2)} re f 0 g\n`;
      r.cells.forEach((lines, j) => lines.forEach((ln, k) => { if (ln) s += txt('F1', FS, xs[j], r.y - k * LH, ln); }));
    });
    if (!rows.length) s += txt('F4', 9, M, top - LH * 3, 'No rows.');
    s += '0.5 g' + '\n' + txt('F4', 7, M, M - 4, `Page ${pi + 1} of ${pages.length}`) + '0 g\n';
    return s;
  });
  const objs = ['<< /Type /Catalog /Pages 2 0 R >>', null,
    '<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Courier-Bold /Encoding /WinAnsiEncoding >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>'];
  const kids = [];
  for (const s of streams) {
    objs.push(`<< /Length ${s.length} >>\nstream\n${s}endstream`);
    objs.push(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${PW} ${PH}] /Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R /F4 6 0 R >> >> /Contents ${objs.length} 0 R >>`);
    kids.push(`${objs.length} 0 R`);
  }
  objs[1] = `<< /Type /Pages /Kids [${kids.join(' ')}] /Count ${kids.length} >>`;
  let out = '%PDF-1.4\n%âãÏÓ\n';
  const offs = objs.map((o, i) => { const at = out.length; out += `${i + 1} 0 obj\n${o}\nendobj\n`; return at; });
  const xref = out.length;
  out += `xref\n0 ${objs.length + 1}\n0000000000 65535 f \n${offs.map((o) => String(o).padStart(10, '0') + ' 00000 n \n').join('')}`;
  out += `trailer\n<< /Size ${objs.length + 1} /Root 1 0 R /Info << /Title (${enc(t.title)}) /Producer (Waveline SDR) >> >>\nstartxref\n${xref}\n%%EOF\n`;
  const bytes = new Uint8Array(out.length);
  for (let i = 0; i < out.length; i++) bytes[i] = out.charCodeAt(i) & 255;
  return bytes;
}
function saveFile(data, name, type) {
  const url = URL.createObjectURL(new Blob([data], { type }));
  const a = document.createElement('a'); a.href = url; a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}
function exportRun(key, fmt) {
  const t = exportGet(key);
  if (!t) return toast('Nothing to export yet');
  const now = new Date(), stamp = now.toLocaleString();
  const slug = t.title.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 50) || 'export';
  const p2 = (n) => String(n).padStart(2, '0');
  const name = `waveline-${slug}-${now.getFullYear()}${p2(now.getMonth() + 1)}${p2(now.getDate())}-${p2(now.getHours())}${p2(now.getMinutes())}.${fmt}`;
  if (fmt === 'txt') saveFile(toTxt(t, stamp), name, 'text/plain;charset=utf-8');
  else if (fmt === 'csv') saveFile(toCsv(t), name, 'text/csv;charset=utf-8');
  else saveFile(toPdf(t, stamp), name, 'application/pdf');
  toast(`Saved ${t.rows.length} row${t.rows.length === 1 ? '' : 's'} as ${fmt.toUpperCase()}`);
}
const expMenu = document.createElement('div');
expMenu.className = 'expmenu'; expMenu.hidden = true;
expMenu.innerHTML = '<div class="em-h">Export as</div><button data-fmt="txt">Text (.txt)</button><button data-fmt="csv">Spreadsheet (.csv)</button><button data-fmt="pdf">PDF (.pdf)</button>';
document.body.appendChild(expMenu);
document.addEventListener('click', (e) => {
  const fmtB = e.target.closest('.expmenu button');
  if (fmtB) { expMenu.hidden = true; return exportRun(expMenu.dataset.key, fmtB.dataset.fmt); }
  const b = e.target.closest('[data-exp]');
  if (!b) { expMenu.hidden = true; return; }
  e.stopPropagation();
  if (!expMenu.hidden && expMenu.dataset.key === b.dataset.exp) { expMenu.hidden = true; return; }
  expMenu.dataset.key = b.dataset.exp; expMenu.hidden = false;
  const r = b.getBoundingClientRect(), mw = expMenu.offsetWidth, mh = expMenu.offsetHeight;
  expMenu.style.left = Math.max(6, Math.min(innerWidth - mw - 6, r.right - mw)) + 'px';
  expMenu.style.top = (r.bottom + mh + 6 > innerHeight ? Math.max(6, r.top - mh - 4) : r.bottom + 4) + 'px';
}, true);
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') expMenu.hidden = true; });

connect();
if (location.hash.startsWith('#rec')) setTimeout(route, 300);  // deep link to the Recordings list or one recording
