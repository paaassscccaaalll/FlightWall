/* FlightWall web UI. Vanilla JS, no build step. All user-visible text lives in i18n.js. */
(() => {
'use strict';

// ------------------------------------------------------------------ strings
const S = (window.FW_STRINGS || {}).en || {};
function t(key, vars) {
  let s = S[key];
  if (s === undefined) { console.warn('missing string:', key); return key; }
  if (vars) s = s.replace(/\{(\w+)\}/g, (_, k) => (vars[k] ?? ''));
  return s;
}

// ------------------------------------------------------------------ dom helpers
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k === 'text') e.textContent = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat(Infinity)) if (c !== null && c !== undefined && c !== false) e.append(c.nodeType ? c : String(c));
  return e;
}
const show = (e, on = true) => e && e.classList.toggle('hidden', !on);

// ------------------------------------------------------------------ state
let cfg = null;          // public config from the server
let meta = { modes: ['overhead', 'board', 'stats', 'destination'], brightness_max: 70 };
let activeTab = 'live';
const dirty = new Set(); // page ids with unsaved changes
const collectors = {};   // page id -> [fn(patch)] for non-input widgets

// ------------------------------------------------------------------ api
class ApiError extends Error {
  constructor(msg, errors, status, data) { super(msg); this.errors = errors || []; this.status = status; this.data = data; }
}
function errText(data, status) {
  const d = data && data.detail;
  if (typeof d === 'string') {
    const key = 'err_' + d;
    return S[key] !== undefined ? t(key, data) : d;
  }
  if (Array.isArray(d)) return t('err_invalid');
  return t('err_status', { status });
}
async function api(method, path, body) {
  const opts = { method, headers: {}, credentials: 'same-origin' };
  opts.headers['X-FlightWall'] = '1';
  if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  let r;
  try { r = await fetch(path, opts); } catch (e) { throw new ApiError(t('err_offline'), null, 0); }
  let data = null;
  try { data = await r.json(); } catch (e) { /* not json */ }
  if (!r.ok) throw new ApiError(errText(data, r.status), data && data.errors, r.status, data);
  return data;
}

// ------------------------------------------------------------------ toast + modal
let toastTimer = null;
function toast(msg, isErr = false, list = null, ms = null) {
  const box = $('#toast');
  box.replaceChildren(msg);
  if (list && list.length) box.append(el('ul', {}, list.map((x) => el('li', { text: x }))));
  box.classList.toggle('err', isErr);
  show(box);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => show(box, false), ms || (isErr ? 7000 : 2800));
}
function fail(e) {
  const list = (e.errors || []).map((x) => (x.field ? `${fieldName(x.field)}: ${x.msg}` : x.msg));
  toast(e.message || String(e), true, list);
}
function fieldName(path) {
  const key = 'f_' + path.replace(/\./g, '_');
  return S[key] !== undefined ? t(key) : path;
}

/* modal({text, ok, cancel, danger, onOk}) -> Promise<boolean>
   onOk() may return a string (error shown, dialog stays open) or nothing (closes). */
function modal(o) {
  return new Promise((resolve) => {
    const m = $('#modal'), okB = $('#modalOk'), cB = $('#modalCancel'), err = $('#modalError');
    $('#modalText').textContent = o.text;
    err.textContent = '';
    okB.textContent = o.ok || t('ok');
    cB.textContent = o.cancel || t('cancel');
    okB.className = 'btn ' + (o.danger ? 'danger' : 'primary');
    show(m);
    cB.focus();
    const close = (v) => { show(m, false); okB.onclick = cB.onclick = null; resolve(v); };
    okB.onclick = async () => {
      if (!o.onOk) return close(true);
      okB.disabled = true;
      try {
        const res = await o.onOk();
        if (typeof res === 'string') err.textContent = res; else close(true);
      } finally { okB.disabled = false; }
    };
    cB.onclick = () => close(false);
  });
}
const confirmBox = (text, ok, danger = false) => modal({ text, ok, danger });

// ------------------------------------------------------------------ path helpers
const getPath = (o, p) => p.split('.').reduce((a, k) => (a == null ? a : a[k]), o);
function setPath(o, p, v) {
  const ks = p.split('.'); let cur = o;
  ks.slice(0, -1).forEach((k) => { cur = cur[k] = cur[k] || {}; });
  cur[ks[ks.length - 1]] = v;
}

// ------------------------------------------------------------------ units
const units = () => (cfg ? cfg.display.units : 'aviation');
const nf = (x, d = 0) => Number(x).toLocaleString(undefined, { maximumFractionDigits: d, minimumFractionDigits: d });
function fmtAlt(ft) {
  if (ft == null) return null;
  if (units() === 'metric') return `${nf(ft * 0.3048)} m`;
  if (units() === 'aviation' && ft >= 5000) return `FL${String(Math.round(ft / 100)).padStart(3, '0')}`;
  return `${nf(ft)} ft`;
}
function fmtSpeed(kt) {
  if (kt == null) return null;
  if (units() === 'metric') return `${nf(kt * 1.852)} km/h`;
  if (units() === 'imperial') return `${nf(kt * 1.15078)} mph`;
  return `${nf(kt)} kt`;
}
function fmtDist(km) {
  if (km == null) return null;
  if (units() === 'imperial') return `${nf(km / 1.609344, 1)} mi`;
  if (units() === 'aviation') return `${nf(km / 1.852, 1)} nm`;
  return `${nf(km, 1)} km`;
}
function fmtDuration(s) {
  if (s == null) return t('na');
  s = Math.floor(s);
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  if (d) return t('dur_dhm', { d, h, m });
  if (h) return t('dur_hm', { h, m });
  return t('dur_m', { m: Math.max(m, 0) });
}
function ago(ts) {
  if (!ts) return t('never');
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 90) return t('ago_s', { n: Math.round(s) });
  if (s < 5400) return t('ago_m', { n: Math.round(s / 60) });
  return t('ago_h', { n: Math.round(s / 3600) });
}
const clockTime = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

// ------------------------------------------------------------------ i18n fill
function applyStrings() {
  $$('[data-t]').forEach((e) => { e.textContent = t(e.dataset.t); });
  $$('[data-tp]').forEach((e) => { e.placeholder = t(e.dataset.tp); });
  document.documentElement.lang = S._lang || 'en';
}

// ------------------------------------------------------------------ tabs
const TABS = ['live', 'location', 'display', 'fun', 'wifi', 'health', 'system'];
function setTab(id) {
  if (!TABS.includes(id)) id = 'live';
  activeTab = id;
  $$('.tabs button').forEach((b) => b.classList.toggle('active', b.dataset.tab === id));
  $$('.page').forEach((p) => p.classList.toggle('active', p.id === 'page-' + id));
  const btn = $(`.tabs button[data-tab="${id}"]`);
  if (btn) btn.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  if (location.hash !== '#' + id) history.replaceState(null, '', '#' + id);
  if (id === 'location') initMap();
  if (id === 'wifi') loadWifi();
  if (id === 'health') loadHealth();
  if (id === 'live') { tickPreview(); tickStatus(); }
}

// ------------------------------------------------------------------ config binding
function fill(root = document) {
  if (!cfg) return;
  $$('[data-k]', root).forEach((inp) => {
    const v = getPath(cfg, inp.dataset.k);
    const opt = inp.closest('[data-optional]');
    if (opt) show(opt, v !== undefined); // setting not offered by this device's software yet
    inp.classList.remove('invalid');
    if (inp.type === 'checkbox') inp.checked = !!v;
    else if (inp.type === 'radio') inp.checked = inp.value === v;
    else if (inp.type === 'color') inp.value = String(v || '#000000').toLowerCase();
    else inp.value = v ?? '';
  });
  radarCustom = false;
  syncRadar();
  renderModes();
  renderChips();
  updateShows();
  syncMap(true);
}
function readInput(inp) {
  if (inp.type === 'checkbox') return inp.checked;
  if (inp.hasAttribute('data-int')) { const n = parseInt(inp.value, 10); return Number.isNaN(n) ? inp.value : n; }
  if (inp.type === 'number' || inp.type === 'range') {
    if (inp.value === '') return null;
    const n = inp.hasAttribute('data-float') ? parseFloat(inp.value) : parseInt(inp.value, 10);
    return Number.isNaN(n) ? inp.value : n;
  }
  if (inp.type === 'color') return inp.value.toUpperCase();
  return inp.value;
}
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
/* Only keys whose value differs from the loaded config go into the patch: the server merges
   partial updates, so two phones editing different settings don't overwrite each other. */
function setIfChanged(patch, key, value) {
  const norm = (v) => (typeof v === 'string' && /^#[0-9a-f]{6}$/i.test(v) ? v.toUpperCase() : v);
  let orig = getPath(cfg, key);
  if (orig == null && typeof value === 'string') orig = '';
  if (!same(norm(value), norm(orig))) setPath(patch, key, value);
}
function collect(pageId, patch) {
  const page = $('#page-' + pageId);
  $$('[data-k]', page).forEach((inp) => {
    if (inp.type === 'radio' && !inp.checked) return;
    if (inp.closest('[data-optional]') && getPath(cfg, inp.dataset.k) === undefined) return;
    setIfChanged(patch, inp.dataset.k, readInput(inp));
  });
  (collectors[pageId] || []).forEach((fn) => fn(patch));
}
function pageOf(node) { const p = node.closest('.page'); return p ? p.id.replace('page-', '') : null; }
function markDirty(pageId) {
  if (!pageId) return;
  dirty.add(pageId);
  $$('.tabs button').forEach((b) => b.classList.toggle('dirty', dirty.has(b.dataset.tab)));
  show($('#saveBar'), dirty.size > 0);
}
function clearDirty() {
  dirty.clear();
  $$('.tabs button').forEach((b) => b.classList.remove('dirty'));
  show($('#saveBar'), false);
}
function updateShows() {
  $$('[data-show]').forEach((b) => {
    const inp = $(`[data-k="${b.dataset.show}"]`);
    if (inp) b.textContent = `${inp.value} ${b.dataset.unit || ''}`.trim();
  });
  $$('[data-alt-hint]').forEach((h) => {
    const v = parseInt($(`[data-k="${h.dataset.altHint}"]`).value, 10);
    h.textContent = Number.isNaN(v) ? '' : t('approx_m', { m: nf(v * 0.3048) });
  });
  renderThemePreview();
}
async function save() {
  const patch = {};
  dirty.forEach((p) => collect(p, patch));
  if (!Object.keys(patch).length) { clearDirty(); toast(t('nothing_changed')); return; }
  const btn = $('#saveBtn');
  btn.disabled = true;
  $$('.invalid').forEach((e) => e.classList.remove('invalid'));
  try {
    cfg = await api('PUT', '/api/config', patch);
    clearDirty();
    fill();
    toast(t('saved'));
  } catch (e) {
    (e.errors || []).forEach((x) => { const inp = $(`[data-k="${x.field}"]`); if (inp) inp.classList.add('invalid'); });
    fail(e);
  } finally { btn.disabled = false; }
}
async function loadConfig() { cfg = await api('GET', '/api/config'); clearDirty(); fill(); }

// ------------------------------------------------------------------ live
let previewUrl = null, previewBusy = false, statusBusy = false, lastStatus = {};
async function tickPreview() {
  if (previewBusy || document.hidden || activeTab !== 'live') return;
  previewBusy = true;
  try {
    const r = await fetch('/api/frame.png?t=' + Date.now(), { cache: 'no-store' });
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    const img = $('#liveImg');
    img.onload = () => { if (previewUrl && previewUrl !== url) URL.revokeObjectURL(previewUrl); previewUrl = url; };
    img.src = url;
  } catch (e) { /* offline: keep last frame */ } finally { previewBusy = false; }
}
async function tickStatus() {
  if (statusBusy || document.hidden) return;
  statusBusy = true;
  try { lastStatus = await api('GET', '/api/status'); renderNow(lastStatus); } catch (e) { $('.led').classList.add('off'); }
  finally { statusBusy = false; }
}
function renderNow(st) {
  $('.led').classList.toggle('off', !!st.stale);
  $('.led').title = st.stale ? t('live_stale') : t('live_running');
  show($('#liveStale'), !!st.stale);
  const body = $('#nowBody');
  /* status.current is what the panel shows right now; older renderers only send mode + flights. */
  const cur = st.current && typeof st.current === 'object' ? st.current : null;
  const f = cur ? (cur.flight && typeof cur.flight === 'object' ? cur.flight : null) : (st.flights || [])[0];
  const screen = (cur && cur.screen) || st.mode;
  const label = (s) => (S['mode_' + s] !== undefined ? t('mode_' + s) : S['screen_' + s] !== undefined ? t('screen_' + s) : s);
  const mode = screen ? label(screen) : t('na');
  const kids = [el('div', { class: 'hint', text: t('now_mode', { mode }) })];
  if (f) {
    const name = [f.airline, f.flight || f.callsign].filter(Boolean).join(' ') || t('now_unknown_flight');
    const route = f.origin || f.destination ? `${f.origin || '???'} → ${f.destination || '???'}` : t('now_no_route');
    const det = [f.type, fmtAlt(f.alt_ft), fmtSpeed(f.speed_kt), fmtDist(f.distance_km)].filter(Boolean).join('  ');
    kids.push(el('div', { class: 'flight', text: name }), el('div', { class: 'route', text: route }),
      el('div', { class: 'details', text: det }));
    if (f.registration) kids.push(el('small', { text: t('now_reg', { reg: f.registration }) }));
  } else if (!st.stale && (!cur || st.aircraft_in_range === 0 || !(st.flights || []).length)) {
    kids.push(el('div', { text: t('now_nothing') }));
  }
  const pills = el('div', { class: 'pills' });
  if (st.online !== undefined) pills.append(el('span', { class: 'pill ' + (st.online ? 'ok' : 'bad'), text: st.online ? t('pill_online') : t('pill_offline') }));
  if (st.aircraft_in_range !== undefined) pills.append(el('span', { class: 'pill', text: t('pill_in_range', { n: st.aircraft_in_range }) }));
  if (st.night) pills.append(el('span', { class: 'pill warn', text: t('pill_night') }));
  if (st.backend === 'emulator') pills.append(el('span', { class: 'pill', text: t('pill_emulator') }));
  kids.push(pills);
  body.replaceChildren(...kids);
}

// ------------------------------------------------------------------ location / map
let map = null, marker = null, circle = null;
function curLatLon() {
  const lat = parseFloat($('[data-k="location.lat"]').value), lon = parseFloat($('[data-k="location.lon"]').value);
  return Number.isFinite(lat) && Number.isFinite(lon) ? [lat, lon] : null;
}
function radiusM() { return (parseFloat($('[data-k="location.radius_km"]').value) || 1) * 1000; }
function initMap() {
  if (map) { setTimeout(() => { map.invalidateSize(); syncMap(true); }, 50); return; }
  if (!window.L || !cfg) { show($('#mapNote'), true); show($('#map'), !!window.L); return; }
  const ll = curLatLon() || [47.3769, 8.5417];
  map = L.map('map', { zoomControl: true, attributionControl: true }).setView(ll, 10);
  const tiles = L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 18, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>',
  });
  let loaded = 0, errors = 0;
  tiles.on('tileload', () => { loaded++; show($('#mapNote'), false); });
  tiles.on('tileerror', () => { if (++errors >= 2 && !loaded) show($('#mapNote'), true); });
  tiles.addTo(map);
  marker = L.marker(ll, { draggable: true, keyboard: true }).addTo(map);
  circle = L.circle(ll, { radius: radiusM(), color: '#ffb000', weight: 2, fillColor: '#ffb000', fillOpacity: 0.08, interactive: false }).addTo(map);
  map.on('click', (e) => setLoc(e.latlng.lat, e.latlng.lng, false));
  marker.on('dragend', () => { const p = marker.getLatLng(); setLoc(p.lat, p.lng, false); });
  setTimeout(() => { map.invalidateSize(); syncMap(true); }, 50);
}
function syncMap(fit) {
  if (!map) return;
  const ll = curLatLon();
  if (!ll) return;
  marker.setLatLng(ll);
  circle.setLatLng(ll).setRadius(radiusM());
  if (fit) map.fitBounds(circle.getBounds(), { padding: [16, 16] });
}
function setLoc(lat, lon, fit = true) {
  $('[data-k="location.lat"]').value = lat.toFixed(5);
  $('[data-k="location.lon"]').value = lon.toFixed(5);
  markDirty('location');
  syncMap(fit);
}
function parseCoords(q) {
  const m = q.replace(/°/g, '').match(/^\s*(-?\d{1,2}(?:\.\d+)?)\s*[,;\s]\s*(-?\d{1,3}(?:\.\d+)?)\s*$/);
  if (!m) return null;
  const lat = parseFloat(m[1]), lon = parseFloat(m[2]);
  return Math.abs(lat) <= 90 && Math.abs(lon) <= 180 ? [lat, lon] : null;
}
async function geoSearch(ev) {
  ev.preventDefault();
  const q = $('#geoQuery').value.trim();
  const out = $('#geoResults');
  out.replaceChildren();
  if (!q) return;
  const c = parseCoords(q);
  if (c) { setLoc(c[0], c[1]); toast(t('loc_set')); return; }
  const btn = $('#geoForm button');
  btn.disabled = true;
  out.append(el('div', { class: 'hint', text: t('loc_searching') }));
  try {
    const lang = (navigator.language || 'en').slice(0, 2);
    const res = await api('GET', `/api/geocode?q=${encodeURIComponent(q)}&lang=${lang}`);
    out.replaceChildren();
    if (!res.results.length) out.append(el('div', { class: 'hint', text: t('loc_no_results') }));
    res.results.forEach((r) => out.append(el('button', {
      type: 'button', text: r.label,
      onclick: () => { setLoc(r.lat, r.lon); out.replaceChildren(); toast(t('loc_set')); },
    })));
    if (res.results.length) out.append(el('div', { class: 'attr', text: t('loc_attribution') }));
  } catch (e) {
    out.replaceChildren(el('div', { class: 'hint', text: e.message }));
  } finally { btn.disabled = false; }
}

// ------------------------------------------------------------------ display: radar orientation
const RADAR_PRESETS = ['0', '45', '90', '135', '180', '225', '270', '315'];
let radarCustom = false;
function syncRadar() {
  const inp = $('[data-k="display.radar_up_deg"]');
  const v = String(parseInt(inp.value, 10) || 0);
  const preset = RADAR_PRESETS.includes(v) && !radarCustom;
  $('#radarDir').value = preset ? v : 'custom';
  show($('#radarCustom'), !preset);
}
function setRadar(deg) {
  const inp = $('[data-k="display.radar_up_deg"]');
  inp.value = String(((Math.round(deg) % 360) + 360) % 360);
  inp.dispatchEvent(new Event('input', { bubbles: true }));  // marks the page dirty
  syncRadar();
}
/* "Use my phone's compass": only where the browser offers it (https or localhost; plain http
   to the Pi usually has no sensor access). Hidden when missing; never throws at the user. */
function compassAvailable() {
  return window.isSecureContext && typeof window.DeviceOrientationEvent !== 'undefined';
}
async function useCompass() {
  const note = $('#radarCompassNote');
  try {
    const DOE = window.DeviceOrientationEvent;
    if (typeof DOE.requestPermission === 'function' && (await DOE.requestPermission()) !== 'granted') throw new Error('denied');
    note.textContent = t('radar_compass_hold'); show(note);
    const evName = 'ondeviceorientationabsolute' in window ? 'deviceorientationabsolute' : 'deviceorientation';
    const heading = await new Promise((resolve, reject) => {
      let timer = null;
      const onEv = (e) => {
        let h = null;
        if (typeof e.webkitCompassHeading === 'number') h = e.webkitCompassHeading;        // iOS
        else if (e.absolute && typeof e.alpha === 'number') h = (360 - e.alpha) % 360;  // Android
        if (h !== null) { window.removeEventListener(evName, onEv); clearTimeout(timer); resolve(h); }
      };
      timer = setTimeout(() => { window.removeEventListener(evName, onEv); reject(new Error('no data')); }, 4000);
      window.addEventListener(evName, onEv);
    });
    radarCustom = !RADAR_PRESETS.includes(String(Math.round(heading) % 360));
    setRadar(heading);
    note.textContent = t('radar_compass_set', { deg: Math.round(heading) % 360 });
  } catch (e) {
    note.textContent = t('radar_compass_unavailable'); show(note);
    show($('#radarCompass'), false);
  }
}

// ------------------------------------------------------------------ display: modes + theme
let modeOrder = null; // [{id, on}]
function renderModes() {
  if (!cfg) return;
  const enabled = cfg.display.modes;
  modeOrder = [...enabled.map((id) => ({ id, on: true })),
    ...meta.modes.filter((m) => !enabled.includes(m)).map((id) => ({ id, on: false }))];
  drawModes();
}
function drawModes() {
  const ul = $('#modeList');
  ul.replaceChildren(...modeOrder.map((m, i) => {
    const cb = el('input', { type: 'checkbox', 'aria-label': t('mode_' + m.id) });
    cb.checked = m.on;
    cb.addEventListener('change', () => { m.on = cb.checked; markDirty('display'); drawModes(); });
    return el('li', { class: m.on ? '' : 'off' },
      el('label', { class: 'name toggle', style: 'border:0;padding:0' }, cb,
        el('span', {}, t('mode_' + m.id), el('small', { text: t('mode_' + m.id + '_d') }))),
      el('button', { type: 'button', class: 'btn mv', 'aria-label': t('move_up'), disabled: i === 0, text: '↑',
        onclick: () => { [modeOrder[i - 1], modeOrder[i]] = [modeOrder[i], modeOrder[i - 1]]; markDirty('display'); drawModes(); } }),
      el('button', { type: 'button', class: 'btn mv', 'aria-label': t('move_down'), disabled: i === modeOrder.length - 1, text: '↓',
        onclick: () => { [modeOrder[i + 1], modeOrder[i]] = [modeOrder[i], modeOrder[i + 1]]; markDirty('display'); drawModes(); } }));
  }));
}
collectors.display = [(patch) => { setIfChanged(patch, 'display.modes', modeOrder.filter((m) => m.on).map((m) => m.id)); }];

const THEME_DEFAULTS = { primary: '#FFB000', secondary: '#00C8FF', accent: '#7CFF4F', muted: '#606060', alert: '#FF3030' };
function renderThemePreview() {
  const box = $('#themePreview');
  if (!box) return;
  const c = (k) => ($(`[data-k="display.theme.${k}"]`) || {}).value || THEME_DEFAULTS[k];
  box.replaceChildren(
    el('div', { style: `color:${c('primary')}`, text: 'SWISS LX 318' }),
    el('div', { style: `color:${c('secondary')}`, text: 'ZRH → LHR' }),
    el('div', { style: `color:${c('accent')}`, text: 'A320  FL120  450kt' }),
    el('div', {}, el('span', { style: `color:${c('muted')}`, text: '12:34  ' }), el('span', { style: `color:${c('alert')}`, text: 'SQUAWK 7700' })));
}

// ------------------------------------------------------------------ fun: watchlist chips
const chipState = {};
function renderChips() {
  if (!cfg) return;
  $$('[data-chips]').forEach((box) => {
    const path = box.dataset.chips, name = path.split('.').pop();
    chipState[path] = [...(getPath(cfg, path) || [])];
    const chips = el('div', { class: 'chips' });
    const input = el('input', { type: 'text', placeholder: t('watch_' + name + '_ph'), autocapitalize: 'characters', maxlength: '12', 'aria-label': t('watch_' + name) });
    const draw = () => {
      chips.replaceChildren(...(chipState[path].length ? chipState[path].map((v, i) => el('span', { class: 'chip' }, v,
        el('button', { type: 'button', 'aria-label': t('remove_x', { x: v }), text: '×',
          onclick: () => { chipState[path].splice(i, 1); markDirty('fun'); draw(); } }))) : [el('span', { class: 'empty', text: t('watch_empty') })]));
    };
    const add = () => {
      const v = input.value.trim().toUpperCase();
      if (!v) return;
      if (!/^[A-Z0-9-]{1,12}$/.test(v)) { toast(t('watch_bad'), true); return; }
      if (!chipState[path].includes(v)) { chipState[path].push(v); markDirty('fun'); }
      input.value = ''; draw(); input.focus();
    };
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); add(); } });
    draw();
    box.replaceChildren(el('h3', { text: t('watch_' + name) }), el('small', { text: t('watch_' + name + '_d') }), chips,
      el('div', { class: 'chip-add' }, input, el('button', { type: 'button', class: 'btn small', text: t('add'), onclick: add })));
  });
}
collectors.fun = [(patch) => { Object.entries(chipState).forEach(([p, v]) => setIfChanged(patch, p, v)); }];

// ------------------------------------------------------------------ wifi
function bars(signal) {
  const n = signal == null ? 0 : signal >= 75 ? 4 : signal >= 50 ? 3 : signal >= 25 ? 2 : 1;
  return el('span', { class: 'bars', title: signal == null ? '' : `${signal} %` }, [1, 2, 3, 4].map((i) => el('i', { class: i <= n ? 'on' : '' })));
}
function kv(box, rows) {
  box.replaceChildren(...rows.filter(Boolean).flatMap(([k, v, cls]) => [
    el('div', { class: 'k', text: k }), el('div', { class: 'v ' + (cls || '') }, v ?? t('na'))]));
}
let wifiData = null;
const netMode = (m) => (S['net_mode_' + m] !== undefined ? t('net_mode_' + m) : m);
async function loadWifi() {
  try { wifiData = await api('GET', '/api/wifi'); } catch (e) { fail(e); return; }
  const w = wifiData, c = w.current, ns = w.state || {};
  show($('#wifiMock'), w.mock);
  show($('#wifiHotspot'), ns.mode === 'hotspot');
  $('#wifiHotspot').textContent = t('wifi_hotspot_note', { ssid: ns.hotspot_ssid || '' });
  kv($('#wifiCurrent'), [
    ns.mode ? [t('net_mode'), netMode(ns.mode), ns.mode === 'client' ? 'ok' : 'warn'] : null,
    [t('wifi_network'), c.connected ? c.ssid : t('wifi_not_connected'), c.connected ? 'ok' : 'bad'],
    [t('wifi_signal'), c.signal == null ? t('na') : el('span', {}, bars(c.signal), ` ${c.signal} %`)],
    [t('wifi_address'), (c.addresses || []).join(', ') || t('na')],
    [t('wifi_method'), c.method === 'manual' ? t('wifi_method_manual') : c.method === 'auto' ? t('wifi_method_auto') : t('na')],
  ]);
  $('#wifiSaved').replaceChildren(...(w.saved.length ? w.saved.map((s) => el('li', {}, el('div', { class: 'row' },
    el('span', { class: 'ssid', text: s.name }),
    s.active ? el('span', { class: 'pill ok', text: t('wifi_in_use') }) : w.hotspot ? null
      : el('button', { type: 'button', class: 'btn small ghost', text: t('wifi_forget'), onclick: () => forgetNet(s) })))) : [el('li', { class: 'hint', style: 'padding:12px', text: t('wifi_none_saved') })]));
  renderStaticChange(w.static_change || {});
  const st = w.static;
  $('#staticOn').checked = st.static_ip_enabled;
  $('#staticIp').value = st.static_ip || (c.addresses || [])[0] || '';
  $('#staticGw').value = st.gateway || c.gateway || '';
  $('#staticDns').value = st.dns || (c.dns || []).join(' ');
  show($('#staticFields'), st.static_ip_enabled);
  const changing = ['applying', 'waiting_confirm'].includes((w.static_change || {}).state);
  ['#staticOn', '#staticApply', '#staticIp', '#staticGw', '#staticDns'].forEach((id) => { $(id).disabled = !!w.hotspot || changing; });
  show($('#staticHotspot'), !!w.hotspot);
  // outcome of the last join (netwatch), shown prominently after the phone reconnects
  const j = ns.join, jb = $('#wifiJoinResult');
  if (j && j.state && Date.now() / 1000 - (j.ts || 0) < 3600) {
    jb.className = 'note ' + (j.state === 'failed' ? 'bad' : j.state === 'ok' ? 'good' : '');
    jb.textContent = t('wifi_join_' + j.state, { ssid: j.ssid || '', error: j.error || t('wifi_join_unknown_err') });
    show(jb);
  } else show(jb, false);
}
async function scanWifi() {
  const btn = $('#wifiScan');
  btn.disabled = true; btn.textContent = t('wifi_scanning');
  try {
    const res = await api('GET', '/api/wifi/scan');
    const ul = $('#wifiList');
    show($('#wifiScanCached'), !!res.from_setup_list);
    ul.replaceChildren(...(res.networks.length ? res.networks.map((n) => netItem(n)) : [el('li', { class: 'hint', style: 'padding:12px', text: t('wifi_none_found') })]));
  } catch (e) { fail(e); } finally { btn.disabled = false; btn.textContent = t('wifi_scan'); }
}
function netItem(n) {
  const li = el('li');
  const secured = !!n.security && !/^(open|none|--)$/i.test(n.security);
  const head = el('button', { type: 'button', class: 'net' },
    bars(n.signal), el('span', { class: 'ssid', text: n.ssid }),
    el('span', { class: 'meta', text: n.in_use ? t('wifi_in_use') : secured ? t('wifi_secured') : t('wifi_open') }));
  head.addEventListener('click', () => {
    const open = $('.join', li);
    $$('#wifiList .join').forEach((j) => j.remove());
    if (!open) li.append(joinForm(n.ssid, secured));
  });
  li.append(head);
  return li;
}
function joinForm(ssid, secured) {
  const ssidIn = ssid === null ? el('input', { type: 'text', placeholder: t('wifi_ssid'), 'aria-label': t('wifi_ssid'), maxlength: '32' }) : null;
  const pw = el('input', { type: 'password', placeholder: t('wifi_password'), 'aria-label': t('wifi_password'), autocomplete: 'off', maxlength: '64' });
  const showPw = el('input', { type: 'checkbox' });
  showPw.addEventListener('change', () => { pw.type = showPw.checked ? 'text' : 'password'; });
  const go = el('button', { type: 'button', class: 'btn primary wide', text: t('wifi_join') });
  go.addEventListener('click', async () => {
    const name = ssid === null ? ssidIn.value : ssid;
    if (!name) { toast(t('wifi_ssid_missing'), true); return; }
    go.disabled = true; go.textContent = t('wifi_connecting');
    try {
      await api('POST', '/api/wifi/connect', { ssid: name, password: pw.value, hidden: ssid === null });
      toast(t('wifi_join_queued', { ssid: name, hotspot: (wifiData && wifiData.state && wifiData.state.hotspot_ssid) || 'FlightWall-Setup' }), false, null, 15000);
      $$('#wifiList .join').forEach((j) => j.remove());
      loadWifi();
    } catch (e) {
      if (e.status === 0) toast(t('wifi_maybe_switched'), true); else fail(e);
    } finally { go.disabled = false; go.textContent = t('wifi_join'); }
  });
  return el('div', { class: 'join' }, ssidIn && el('label', { class: 'field' }, ssidIn),
    (secured || ssid === null) && el('label', { class: 'field' }, pw),
    (secured || ssid === null) && el('label', { class: 'toggle', style: 'border:0' }, showPw, el('span', { text: t('wifi_show_pw') })),
    (secured || ssid === null) && el('p', { class: 'hint', text: t('wifi_join_note') }), go);
}
async function forgetNet(s) {
  if (!(await confirmBox(t('wifi_forget_confirm', { ssid: s.name }), t('wifi_forget'), true))) return;
  try { await api('POST', '/api/wifi/forget', { uuid: s.uuid }); toast(t('wifi_forgotten')); loadWifi(); } catch (e) { fail(e); }
}
async function applyStatic() {
  const on = $('#staticOn').checked;
  const body = { enabled: on, address: $('#staticIp').value.trim(), gateway: $('#staticGw').value.trim(), dns: $('#staticDns').value.trim() };
  const secs = meta.static_confirm_s || 120;
  const msg = on ? t('static_confirm', { url: `http://${body.address.split('/')[0]}/`, min: Math.round(secs / 60) })
    : t('static_off_confirm');
  if (!(await confirmBox(msg, t('static_apply')))) return;
  try {
    await api('POST', '/api/network/static-ip', body);
    if (!on) toast(t('static_off_done'), false, null, 8000);
    loadWifi();
    pollStatic();
  } catch (e) { fail(e); }
}
/* Address change in progress: where to go, and the Keep button (only on the NEW address). */
let staticTimer = null;
function renderStaticChange(sc) {
  const box = $('#staticChange');
  const recent = sc.ts && Date.now() / 1000 - sc.ts < 1800;
  const toDhcp = sc.new && sc.new.method === 'auto';
  if (!sc.state || sc.state === 'idle' || !recent || (toDhcp && sc.state === 'confirmed')) { show(box, false); return; }
  const here = !!sc.new_url && sc.new_url.replace(/[/]$/, '') === location.origin;
  const kids = [];
  let cls = 'note warn';
  if (sc.state === 'applying') kids.push(t('static_applying', { url: sc.new_url || '' }));
  else if (sc.state === 'waiting_confirm') {
    if (here) {
      kids.push(t('static_keep_here', { s: sc.seconds_left ?? '' }));
      kids.push(el('div', { class: 'row-actions', style: 'margin-top:10px' },
        el('button', { type: 'button', class: 'btn primary', text: t('static_keep'), onclick: confirmStatic })));
    } else {
      kids.push(t('static_go_to', { s: sc.seconds_left ?? '' }), ' ', el('a', { href: sc.new_url, text: sc.new_url }));
    }
  } else if (sc.state === 'confirmed') { cls = 'note good'; kids.push(t('static_kept')); }
  else if (sc.state === 'reverted') kids.push(t('static_reverted'));
  else if (sc.state === 'failed') { cls = 'note bad'; kids.push(t('static_failed', { error: sc.error || '' })); }
  box.className = cls;
  box.replaceChildren(...kids);
  show(box);
}
function pollStatic() {
  clearInterval(staticTimer);
  staticTimer = setInterval(async () => {
    let sc;
    try { sc = await api('GET', '/api/network/static-ip'); } catch (e) { return; } // old address gone: expected
    renderStaticChange(sc);
    if (!['applying', 'waiting_confirm'].includes(sc.state)) { clearInterval(staticTimer); loadWifi(); }
  }, 2000);
}
async function confirmStatic() {
  try { await api('POST', '/api/network/static-ip/confirm'); toast(t('static_kept')); loadWifi(); } catch (e) { fail(e); }
}

// ------------------------------------------------------------------ health
const FLAG_BAD = ['undervoltage_now', 'freq_capped_now', 'throttled_now', 'soft_temp_limit_now'];
async function loadHealth() {
  if (activeTab !== 'health' || document.hidden) return;
  let h;
  try { h = await api('GET', '/api/health'); } catch (e) { return; }
  const ipLinks = h.ips.length ? el('span', {}, h.ips.map((ip, i) => [i ? ', ' : '', el('a', { href: `http://${ip}/`, text: ip })])) : t('na');
  const ver = h.version.version + (h.version.git ? ` (${h.version.git})` : '');
  kv($('#healthDevice'), [
    [t('h_hostname'), h.hostname],
    h.network && h.network.mode ? [t('net_mode'), netMode(h.network.mode) + (h.network.ssid ? ` (${h.network.ssid})` : ''),
      h.network.mode === 'client' ? 'ok' : 'warn'] : null,
    [t('h_ip'), ipLinks],
    [t('h_wifi'), h.wifi ? el('span', {}, h.wifi.ssid || '', ' ', bars(h.wifi.signal), h.wifi.signal == null ? '' : ` ${h.wifi.signal} %`) : t('na'),
      h.wifi && h.wifi.signal != null && h.wifi.signal < 30 ? 'warn' : ''],
    [t('h_uptime'), fmtDuration(h.uptime_s)],
    [t('h_load'), h.load ? h.load.join(' / ') : t('na')],
    [t('h_memory'), h.memory ? t('h_memory_v', h.memory) : t('na'), h.memory && h.memory.used_pct > 85 ? 'warn' : ''],
    [t('h_disk'), h.disk ? t('h_disk_v', h.disk) : t('na'), h.disk && h.disk.free_gb < 1 ? 'bad' : ''],
    [t('h_web_rss'), h.web_rss_mb == null ? t('na') : `${h.web_rss_mb} MB`],
    [t('h_version'), ver],
  ]);
  const temp = h.cpu_temp_c;
  const th = h.throttled;
  let thText = t('na'), thCls = '';
  if (th) {
    if (th.ok) { thText = t('h_throttle_ok'); thCls = 'ok'; } else {
      thText = el('span', {}, th.active.map((f, i) => [i ? el('br') : '', t('flag_' + f)]));
      thCls = th.active.some((f) => FLAG_BAD.includes(f)) ? 'bad' : 'warn';
    }
  }
  kv($('#healthPower'), [
    [t('h_temp'), temp == null ? t('na') : `${temp.toFixed(1)} °C`, temp == null ? '' : temp >= 80 ? 'bad' : temp >= 70 ? 'warn' : 'ok'],
    [t('h_throttle'), thText, thCls],
    th && th.flags && (th.flags.undervoltage_now || th.flags.undervoltage_since_boot) ? [t('h_tip'), t('h_undervoltage_tip'), 'warn'] : null,
  ]);
  const r = h.renderer;
  const mode = r.mode ? (S['mode_' + r.mode] !== undefined ? t('mode_' + r.mode) : r.mode) : t('na');
  kv($('#healthRenderer'), [
    [t('h_running'), r.running ? t('yes') : t('h_not_running'), r.running ? 'ok' : 'bad'],
    [t('h_mode'), mode],
    [t('h_backend'), r.backend || t('na')],
    [t('h_fps'), r.fps == null ? t('na') : String(Math.round(r.fps * 10) / 10)],
    [t('h_online'), r.online == null ? t('na') : r.online ? t('yes') : t('no'), r.online === false ? 'bad' : r.online ? 'ok' : ''],
    [t('h_aircraft'), r.aircraft_in_range ?? t('na')],
    [t('h_brightness'), r.brightness == null ? t('na') : `${r.brightness} %${r.night ? ' (' + t('pill_night') + ')' : ''}`],
  ]);
  const provs = Object.entries(r.providers || {});
  if (provs.length) {
    kv($('#healthProviders'), provs.map(([name, p]) => [name,
      el('span', {}, t('h_last_ok', { ago: ago(p.last_success) }),
        p.calls != null ? el('small', { text: t('h_calls', { calls: p.calls, failures: p.failures || 0 }) }) : '',
        p.last_error ? el('small', { text: t('h_last_err', { msg: p.last_error, ago: ago(p.last_error_at) }) }) : ''),
      p.last_success && Date.now() / 1000 - p.last_success < 120 ? 'ok' : p.last_error ? 'warn' : '']));
  } else kv($('#healthProviders'), [[t('h_sources_none'), '']]);
  const errs = (r.errors || []).slice().reverse();
  $('#healthErrors').replaceChildren(...(errs.length ? errs.map((e) => el('li', {}, el('time', { text: clockTime(e.ts) }), e.msg))
    : [el('li', { class: 'hint', text: t('h_no_errors') })]));
}

// ------------------------------------------------------------------ system
async function command(cmd, okMsg) {
  try { await api('POST', '/api/commands', { cmd }); toast(okMsg || t('cmd_sent')); } catch (e) { fail(e); }
}
async function reboot() {
  if (!(await confirmBox(t('reboot_confirm'), t('sys_reboot'), true))) return;
  try {
    const r = await api('POST', '/api/system/reboot');
    toast(r.simulated ? t('reboot_simulated') : t('rebooting'));
  } catch (e) { fail(e); }
}
async function updateCheck() {
  const out = $('#updResult'), btn = $('#btnUpdCheck');
  out.textContent = t('upd_checking'); btn.disabled = true;
  try {
    const r = await api('GET', '/api/update/check');
    if (r.error) out.textContent = t('upd_error', { msg: r.error });
    else out.textContent = (r.available ? t('upd_available', r) : t('upd_none', r)) + (r.simulated ? ' ' + t('upd_simulated') : '');
    show($('#btnUpdInstall'), !!r.available || !!r.simulated);
  } catch (e) { out.textContent = e.message; } finally { btn.disabled = false; }
}
let updTimer = null;
async function updateInstall() {
  if (!(await confirmBox(t('upd_confirm'), t('upd_install')))) return;
  try { await api('POST', '/api/update/install'); } catch (e) { fail(e); return; }
  $('#updResult').textContent = t('upd_started');
  clearInterval(updTimer);
  updTimer = setInterval(updatePoll, 2000);
}
async function updatePoll() {
  const out = $('#updResult');
  let st;
  try { st = await api('GET', '/api/update/status'); } catch (e) { out.textContent = t('upd_restarting'); return; }
  if (st.message) out.textContent = st.message;
  if (st.phase === 'done' || st.phase === 'failed') {
    clearInterval(updTimer); updTimer = null;
    toast(st.message || '', st.phase === 'failed');
    if (st.phase === 'done') setTimeout(() => location.reload(), 4000);
  }
}
async function importCfg(ev) {
  const file = ev.target.files[0];
  ev.target.value = '';
  if (!file) return;
  let data;
  try { data = JSON.parse(await file.text()); } catch (e) { toast(t('import_bad_file'), true); return; }
  if (!(await confirmBox(t('import_confirm'), t('backup_import')))) return;
  try { cfg = await api('POST', '/api/config/import', data); clearDirty(); fill(); toast(t('import_done')); } catch (e) { fail(e); }
}
async function factoryReset() {
  const keep = $('#resetKeepNet').checked;
  if (!(await confirmBox(t('reset_confirm'), t('reset_btn'), true))) return;
  try {
    cfg = await api('POST', '/api/config/factory-reset', { keep_network: keep });
    clearDirty(); fill(); toast(t('reset_done'));
  } catch (e) { fail(e); }
}

// ------------------------------------------------------------------ wiring
function wire() {
  $('#tabs').addEventListener('click', (e) => { const b = e.target.closest('button[data-tab]'); if (b) setTab(b.dataset.tab); });
  window.addEventListener('hashchange', () => setTab(location.hash.slice(1)));
  const onEdit = (e) => {
    const inp = e.target;
    if (!inp.matches('[data-k]')) return;
    inp.classList.remove('invalid');
    markDirty(pageOf(inp));
    updateShows();
    const k = inp.dataset.k;
    if (k === 'location.radius_km') syncMap(false);
    if ((k === 'location.lat' || k === 'location.lon') && e.type === 'change') syncMap(true);
  };
  $('main').addEventListener('input', onEdit);
  $('main').addEventListener('change', onEdit);
  $('#saveBtn').addEventListener('click', save);
  $('#discardBtn').addEventListener('click', () => { clearDirty(); fill(); toast(t('discarded')); });
  $('#geoForm').addEventListener('submit', geoSearch);
  $('#radarDir').addEventListener('change', (e) => {
    radarCustom = e.target.value === 'custom';
    if (!radarCustom) setRadar(parseInt(e.target.value, 10)); else { syncRadar(); $('[data-k="display.radar_up_deg"]').focus(); }
  });
  show($('#radarCompass'), compassAvailable());
  $('#radarCompass').addEventListener('click', useCompass);
  $('#themeReset').addEventListener('click', () => {
    Object.entries(THEME_DEFAULTS).forEach(([k, v]) => { $(`[data-k="display.theme.${k}"]`).value = v.toLowerCase(); });
    markDirty('display'); updateShows();
  });
  $$('[data-cmd]').forEach((b) => b.addEventListener('click', () => command(b.dataset.cmd)));
  $('#wifiScan').addEventListener('click', scanWifi);
  $('#wifiOther').addEventListener('click', () => {
    $$('#wifiList .join').forEach((j) => j.remove());
    $('#wifiList').prepend(el('li', {}, joinForm(null, true)));
  });
  $('#staticOn').addEventListener('change', (e) => show($('#staticFields'), e.target.checked));
  $('#staticApply').addEventListener('click', applyStatic);
  $('#btnRestart').addEventListener('click', async () => {
    try { await api('POST', '/api/commands', { cmd: 'restart' }); toast(t('restart_done')); } catch (e) { fail(e); }
  });
  $('#btnReboot').addEventListener('click', reboot);
  $('#btnUpdCheck').addEventListener('click', updateCheck);
  $('#btnUpdInstall').addEventListener('click', updateInstall);
  $('#importFile').addEventListener('change', importCfg);
  $('#btnReset').addEventListener('click', factoryReset);
  window.addEventListener('beforeunload', (e) => { if (dirty.size) { e.preventDefault(); e.returnValue = ''; } });
  document.addEventListener('visibilitychange', () => { if (!document.hidden && activeTab === 'live') { tickPreview(); tickStatus(); } });
  setInterval(tickPreview, 1000);
  setInterval(() => { if (activeTab === 'live' || Date.now() % 15000 < 1000) tickStatus(); }, 1000);
  setInterval(loadHealth, 5000);
}

async function start() {
  applyStrings();
  wire();
  try {
    meta = await api('GET', '/api/meta');
    $('#brightness').max = meta.brightness_max;
    $('#updVersion').textContent = t('upd_version', { v: meta.version.version + (meta.version.git ? ` (${meta.version.git})` : '') });
    await loadConfig();
  } catch (e) { fail(e); }
  let tab = location.hash.slice(1) || 'live';
  try { // opened on the new fixed address while a change waits for "Keep": go straight there
    const sc = await api('GET', '/api/network/static-ip');
    if (sc.state === 'waiting_confirm' || sc.state === 'applying') { tab = 'wifi'; pollStatic(); }
  } catch (e) { /* ignore */ }
  setTab(tab);
}
document.addEventListener('DOMContentLoaded', start);
})();
