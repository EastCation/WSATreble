/* WSATreble web UI */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));

const state = {
  view: 'library',
  roms: [],
  instances: [],
  selected: null,
  engines: {},
  status: null,
  detailRom: null,
  screenBusy: false,
  screenUrl: null,
  screenMisses: 0,
  bootlogES: null,
  bootlogFor: null,
  bootlogBuf: '',
  logcatTimer: null,
  pkgsAll: false,
  fillCfgFor: null,
  cfgVersion: 0,
};

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function fmtSize(n) {
  if (n === null || n === undefined) return '—';
  n = Number(n);
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return (i === 0 ? n.toFixed(0) : n.toFixed(1)) + ' ' + u[i];
}
function fmtTime(ts) {
  if (!ts) return '—';
  try { return new Date(ts * 1000).toLocaleString(); } catch { return String(ts); }
}
function toast(msg, kind = '') {
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.textContent = msg;
  $('#toasts').appendChild(el);
  setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .3s'; setTimeout(() => el.remove(), 350); }, 4200);
}
async function api(url, opts = {}) {
  if (opts.json !== undefined) {
    opts.body = JSON.stringify(opts.json);
    opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
    delete opts.json;
  }
  const r = await fetch(url, opts);
  if (!r.ok) {
    let msg = 'HTTP ' + r.status;
    try {
      const t = await r.text();
      try { const j = JSON.parse(t); msg = j.error || t; } catch { msg = t || msg; }
    } catch { }
    throw new Error(msg);
  }
  return r.json();
}

/* ---------------- navigation ---------------- */
function showView(name) {
  state.view = name;
  $$('.nav-item').forEach(b => b.classList.toggle('active', b.dataset.view === name));
  $$('.view').forEach(v => v.classList.toggle('active', v.id === 'view-' + name));
  if (name === 'devices') refreshInstances();
  if (name === 'engines') refreshStatus();
  if (name === 'library') refreshRoms();
}

/* ---------------- status / sidebar ---------------- */
async function refreshStatus() {
  try {
    const st = await api('/api/status');
    state.status = st;
    state.engines = st.engines || {};
    $('#app-version').textContent = st.version;
    const dot = $('#side-dot');
    const engs = Object.values(state.engines);
    const anyEngine = engs.some(e => e && e.available);
    dot.className = 'dot ' + (anyEngine ? (st.running > 0 ? 'ok' : 'ok') : 'err');
    $('#side-state').textContent = st.running > 0 ? `${st.running} running · ${st.instances} device${st.instances === 1 ? '' : 's'}` : `${st.instances} device${st.instances === 1 ? '' : 's'} · idle`;
    $('#side-meta').textContent = `ROMs ${st.roms} · ${anyEngine ? 'engines ready' : 'engines unavailable'}`;
    $('#nav-rom-count').textContent = st.roms;
    $('#nav-inst-count').textContent = st.instances;
    renderEngines();
  } catch (e) { /* server briefly unavailable */ }
}

/* ---------------- library ---------------- */
async function refreshRoms() {
  try {
    const r = await api('/api/roms');
    state.roms = r.roms || [];
    renderRoms();
  } catch (e) { toast('Failed to load ROMs: ' + e.message, 'err'); }
}

function abiBadge(abi) {
  const a = (abi || 'unknown').toLowerCase();
  const cls = a.includes('x86') ? 'x86' : (a.includes('arm') ? 'arm' : 'neutral');
  return `<span class="badge ${cls}">${esc(abi || 'unknown ABI')}</span>`;
}
function compatLabel(support) {
  if (support === 'no') return '✕';
  if (support === 'experimental') return '◐';
  return '✓';
}
function renderRoms() {
  const grid = $('#rom-grid');
  const empty = $('#rom-empty');
  $('#rom-count-label').textContent = state.roms.length ? `${state.roms.length} image${state.roms.length === 1 ? '' : 's'}` : '';
  if (!state.roms.length) {
    grid.innerHTML = '';
    empty.classList.remove('hidden');
    return;
  }
  empty.classList.add('hidden');
  grid.innerHTML = state.roms.map(r => {
    const a = r.analysis || {};
    const comp = (r.compat || []).map(c => {
      const cls = c.support === 'no' ? 'no' : 'yes';
      return `<div class="${cls}">${compatLabel(c.support)} <strong>${esc(c.engine)}</strong> — ${esc(c.support)}</div>`;
    }).join('');
    const warn = (r.warnings || []).length ? `<span class="badge warn" title="${esc((r.warnings || []).join('\n'))}">⚠ ${(r.warnings || []).length} note${(r.warnings || []).length === 1 ? '' : 's'}</span>` : '';
    return `<article class="rom-card" data-id="${esc(r.id)}">
      <div class="rom-top">
        ${abiBadge(a.abi)}
        <span class="badge android">Android ${esc(a.android || '?')}</span>
        <span class="badge neutral">SDK ${esc(a.sdk || '?')}</span>
        ${a.is_gsi ? '<span class="badge neutral">GSI</span>' : ''}
        ${a.treble ? '<span class="badge neutral">Treble</span>' : ''}
        ${warn}
      </div>
      <div>
        <div class="rom-name">${esc(r.name)}</div>
        <div class="rom-device">${esc([a.brand, a.model].filter(Boolean).join(' ') || 'Unknown device')} <span class="muted">· ${esc(a.device || '—')}</span></div>
      </div>
      <div class="rom-fp" title="${esc(a.fingerprint || '')}">${esc(a.fingerprint || 'fingerprint unavailable')}</div>
      <div class="metrics">
        <div class="metric"><div class="k">Size</div><div class="v">${esc(fmtSize(r.system_size || r.source_size))}</div></div>
        <div class="metric"><div class="k">Layout</div><div class="v">${esc(a.layout || '—')}</div></div>
        <div class="metric"><div class="k">Security</div><div class="v">${esc(a.security_patch || '—')}</div></div>
      </div>
      <div class="rom-compat">${comp}</div>
      <div class="rom-foot">
        <button class="btn primary sm" data-action="create" data-id="${esc(r.id)}">＋ Create device</button>
        <button class="btn ghost sm" data-action="detail" data-id="${esc(r.id)}">Details</button>
        <button class="btn ghost sm icon" data-action="delete" data-id="${esc(r.id)}" title="Delete ROM">🗑</button>
      </div>
    </article>`;
  }).join('');
}

function jobFollow(jobId, els, onDone) {
  const bar = $(els.bar), pct = $(els.pct), msg = $(els.msg), box = $(els.box);
  let evBox = els.events ? $(els.events) : null;
  if (box) box.classList.remove('hidden');
  if (evBox) evBox.innerHTML = '';
  const es = new EventSource(`/api/jobs/${jobId}/events`);
  let finished = false;
  const handle = (d) => {
    const p = Math.round((d.p || 0) * 100);
    bar.style.width = p + '%';
    pct.textContent = p + '%';
    if (d.m !== undefined && d.m !== null) msg.textContent = d.m;
    if (evBox && d.m) {
      evBox.textContent += (evBox.textContent ? '\n' : '') + d.m;
      evBox.scrollTop = evBox.scrollHeight;
    }
  };
  es.onmessage = (e) => { try { handle(JSON.parse(e.data)); } catch { } };
  es.addEventListener('end', (e) => {
    finished = true; es.close();
    let d = {};
    try { d = JSON.parse(e.data); } catch { }
    handle(d);
    if (box) box.classList.add('hidden');
    if (onDone) onDone(d);
  });
  es.onerror = () => {
    if (finished) return;
    es.close();
    if (box) box.classList.add('hidden');
    if (onDone) onDone({ state: 'error', error: 'connection lost' });
  };
}

async function doImport(path, name, uploadFile) {
  try {
    let res;
    if (uploadFile) {
      const fd = new FormData();
      fd.append('file', uploadFile);
      if (name) fd.append('name', name);
      const r = await fetch('/api/import/upload', { method: 'POST', body: fd });
      res = await r.json();
      if (!r.ok || !res.ok) throw new Error(res.error || 'upload failed');
    } else {
      res = await api('/api/import', { method: 'POST', json: { path, name } });
    }
    jobFollow(res.job_id, {
      bar: '#import-job-bar', pct: '#import-job-pct', msg: '#import-job-msg',
      box: '#import-job', events: '#import-job-events',
    }, (d) => {
      if (d.state === 'done') {
        toast('Firmware imported', 'ok');
        refreshRoms(); refreshStatus();
      } else {
        toast('Import failed: ' + (d.error || 'unknown error'), 'err');
      }
    });
  } catch (e) { toast(e.message, 'err'); }
}

/* ---------------- modals ---------------- */
function openModal(id) {
  $$('.modal').forEach(m => m.classList.add('hidden'));
  $('#modal-back').classList.remove('hidden');
  $(id).classList.remove('hidden');
}
function closeModal() {
  $('#modal-back').classList.add('hidden');
  $$('.modal').forEach(m => m.classList.add('hidden'));
}
function backendHint() {
  const romId = $('#new-rom').value;
  const backend = $('#new-backend').value;
  const rom = state.roms.find(r => r.id === romId);
  const abi = ((rom && rom.analysis && rom.analysis.abi) || '').toLowerCase();
  const eff = backend || (abi.includes('x86') ? 'wsa-native' : 'emulator-arm64');
  const hint = $('#new-backend-hint');
  if (eff === 'emulator-arm64') {
    hint.textContent = 'ARM64 engine: firmware boots under QEMU ARM64 (TCG software emulation, slow first boot). The imported GSI is wrapped into an emulator super/GPT system disk and displayed with the WSATreble host layer (window, input, clipboard, notifications).';
  } else {
    hint.textContent = 'Native WSA engine: uses the installed Microsoft WSA (WsaClient windows / graphics / input) on x86/x86_64. Arbitrary imported x86_64 GSIs require a WSA-compatible slot (WSA-Reborn conversion); existing stock WSA and registered slots are listed in Engines.';
  }
}
function openNewDeviceModal(romId) {
  const sel = $('#new-rom');
  if (!state.roms.length) { toast('Import a firmware image first', 'err'); return; }
  sel.innerHTML = state.roms.map(r => `<option value="${esc(r.id)}">${esc(r.name)} — ${esc(r.analysis.abi)} / Android ${esc(r.analysis.android)}</option>`).join('');
  if (romId) sel.value = romId;
  $('#new-name').value = '';
  $('#new-backend').value = '';
  backendHint();
  openModal('#modal-new');
}
async function openDetail(romId) {
  try {
    const r = await api('/api/roms/' + encodeURIComponent(romId));
    const m = r.rom, a = m.analysis || {};
    state.detailRom = romId;
    $('#detail-title').textContent = m.name;
    const compat = (m.compat || []).map(c => `<div style="margin:3px 0"><strong>${esc(c.engine)}</strong> <span class="badge ${c.support === 'no' ? 'warn' : 'neutral'}">${esc(c.support)}</span> — <span class="muted">${esc(c.detail)}</span></div>`).join('');
    const warns = (m.warnings || []).map(w => `<div>⚠ ${esc(w)}</div>`).join('') || '<span class="muted">none</span>';
    const props = Object.entries(a.props || {}).map(([k, v]) => `${k}=${v}`).join('\n');
    const parts = (m.parts || []).map(p => `<div class="list-item"><span>${esc(p.name)}</span><span class="muted">${esc(fmtSize(p.size))}</span></div>`).join('');
    $('#detail-body').innerHTML = `
      <div class="chips">${abiBadge(a.abi)}<span class="badge android">Android ${esc(a.android)}</span><span class="badge neutral">SDK ${esc(a.sdk)}</span>
        ${a.is_gsi ? '<span class="badge neutral">GSI</span>' : ''}${a.treble ? '<span class="badge neutral">Treble</span>' : ''}
        <span class="badge neutral">${esc(fmtSize(m.system_size))}</span></div>
      <div class="info-grid">
        <div class="info-item"><div class="k">Device</div><div class="v">${esc(a.brand)} ${esc(a.model)}</div></div>
        <div class="info-item"><div class="k">Codename</div><div class="v mono">${esc(a.device)}</div></div>
        <div class="info-item"><div class="k">Build ID</div><div class="v mono">${esc(a.build_id)}</div></div>
        <div class="info-item"><div class="k">Layout</div><div class="v">${esc(a.layout)}</div></div>
        <div class="info-item"><div class="k">Nested product / system_ext</div><div class="v">${a.nested_product ? 'yes' : 'no'} / ${a.nested_system_ext ? 'yes' : 'no'}</div></div>
        <div class="info-item"><div class="k">APEX modules</div><div class="v">${esc(a.apex_count ?? '—')}</div></div>
      </div>
      <div class="detail-props">${esc(a.fingerprint || '')}</div>
      <div class="detail-section"><h4>Compatibility routing</h4>${compat}</div>
      <div class="detail-section"><h4>Warnings</h4><div class="muted">${warns}</div></div>
      <div class="detail-section"><h4>Extracted parts</h4><div class="list-box">${parts || '<span class="muted">—</span>'}</div></div>
      <div class="detail-section"><h4>Build properties</h4><div class="detail-props">${esc(props)}</div></div>
      <div class="muted small">Source: ${esc(m.source)}</div>`;
    openModal('#modal-detail');
  } catch (e) { toast('Failed to load ROM details: ' + e.message, 'err'); }
}

/* ---------------- instances ---------------- */
async function refreshInstances(render = true) {
  try {
    const r = await api('/api/instances');
    state.instances = r.instances || [];
    $('#nav-inst-count').textContent = state.instances.length;
    if (render) renderInstList();
    updateConsoleStatus();
  } catch (e) { /* ignore poll errors */ }
}
function backendText(b) {
  if (b === 'emulator-arm64') return 'ARM64 · QEMU/TCG';
  if (b === 'wsa-native') return 'x86 · Native WSA';
  return b || 'auto';
}
function backendShort(b) { return b === 'emulator-arm64' ? 'ARM64 QEMU' : (b === 'wsa-native' ? 'Native WSA' : b || 'auto'); }
function dotClass(st) {
  if (!st.running) return '';
  if (st.state === 'running') return 'ok';
  if (st.state === 'error') return 'err';
  return 'busy';
}
function renderInstList() {
  const list = $('#inst-list');
  if (!state.instances.length) {
    list.innerHTML = `<div class="empty" style="padding:22px 12px"><div class="empty-ico">▣</div><h3>No devices</h3><p>Create one from a ROM.</p></div>`;
    return;
  }
  list.innerHTML = state.instances.map(i => {
    const st = i.status || {};
    const sel = i.id === state.selected ? ' active' : '';
    return `<div class="inst-card${sel}" data-id="${esc(i.id)}">
      <div class="inst-top"><span class="dot ${dotClass(st)}"></span><span class="inst-name">${esc(i.name)}</span></div>
      <div class="inst-meta"><span class="b">${esc(backendShort(i.backend))}</span><span>${esc(st.state || 'stopped')}</span></div>
      <div class="inst-meta"><span>${esc((i.rom && i.rom.name) || 'unknown ROM')}</span><span>${esc(i.abi || '')}</span></div>
    </div>`;
  }).join('');
}
function selectedInstance() {
  return state.instances.find(i => i.id === state.selected) || null;
}
function selectInstance(id) {
  if (state.selected === id) return;
  state.selected = id;
  state.fillCfgFor = null;
  state.screenMisses = 0;
  closeBootLog();
  stopLogcatTimer();
  const img = $('#screen-img');
  img.removeAttribute('src');
  if (state.screenUrl) { URL.revokeObjectURL(state.screenUrl); state.screenUrl = null; }
  renderInstList();
  renderConsole(true);
  refreshInstances(false);
}
function renderConsole(fillCfg = false) {
  const inst = selectedInstance();
  const empty = $('#console-empty'), con = $('#console');
  if (!inst) {
    empty.classList.remove('hidden'); con.classList.add('hidden');
    return;
  }
  empty.classList.add('hidden'); con.classList.remove('hidden');
  const st = inst.status || {};
  const cfg = inst.config || {};
  const rom = inst.rom || {};
  $('#con-name').textContent = inst.name || inst.id;
  $('#con-sub').textContent = `${rom.name || 'unknown ROM'} · ${inst.abi || '?'} · ${inst.id}`;
  $('#con-backend').textContent = backendText(inst.backend);
  const chip = $('#con-state');
  chip.textContent = st.state || 'stopped';
  chip.className = 'chip state ' + (st.state || 'stopped');
  $('#con-dot').className = 'dot ' + dotClass(st);
  const running = !!st.running;
  $('#btn-start').classList.toggle('hidden', running);
  $('#btn-stop').classList.toggle('hidden', !running);
  $('#btn-start').disabled = false;

  // overview info
  const overlay = st.system_overlay ? (st.system_overlay.mode || 'overlay') : (inst.backend === 'emulator-arm64' ? 'stock (no GSI overlay)' : 'native WSA slot');
  const accel = st.acceleration === 'tcg' ? 'TCG (software)' : (st.acceleration || (inst.backend === 'emulator-arm64' ? 'TCG (software)' : 'WHPX / Hyper-V'));
  const oi = [
    ['State', st.state || 'stopped'],
    ['ADB state', st.adb_state || (running ? 'connecting…' : '—')],
    ['Android boot', st.boot_completed ? 'completed' : (running ? 'in progress' : '—')],
    ['ADB serial', st.serial || '—', 'mono'],
    ['Console / ADB port', st.console_port ? `${st.console_port} / ${st.adb_port}` : '—'],
    ['PID', st.pid || '—'],
    ['Acceleration', accel],
    ['System image', overlay],
    ['Host layer', st.window_stack || (inst.backend === 'emulator-arm64' ? 'QEMU framebuffer + WSATreble host' : 'WSA host (WsaClient)')],
    ['Resolution', `${cfg.width || 1080} × ${cfg.height || 2400} @ ${cfg.dpi || 440} dpi`],
    ['Memory / cores', `${cfg.memory_mb || 3072} MB / ${cfg.cores || 4}`],
    ['GPU', cfg.gpu || 'swiftshader_indirect'],
    ['Started', st.started_at ? new Date(st.started_at * 1000).toLocaleTimeString() : '—'],
    ['Instance dir', inst.id, 'mono'],
  ].map(([k, v, cls]) => `<div class="info-item"><div class="k">${esc(k)}</div><div class="v ${cls || ''}">${esc(v)}</div></div>`).join('');
  $('#overview-info').innerHTML = oi;
  const r = inst.rom || {};
  $('#overview-rom').innerHTML = [
    ['ROM', r.name || '—'], ['Android', r.android || '—'], ['ABI', r.abi || '—'], ['Model', r.model || '—'],
  ].map(([k, v]) => `<div class="info-item"><div class="k">${esc(k)}</div><div class="v">${esc(v)}</div></div>`).join('');

  if (fillCfg || state.fillCfgFor !== inst.id) {
    state.fillCfgFor = inst.id;
    $('#cfg-memory').value = cfg.memory_mb || 3072;
    $('#cfg-cores').value = cfg.cores || 4;
    $('#cfg-gpu').value = cfg.gpu || 'swiftshader_indirect';
    if (!$('#cfg-gpu').value) $('#cfg-gpu').value = 'swiftshader_indirect';
    $('#cfg-width').value = cfg.width || 1080;
    $('#cfg-height').value = cfg.height || 2400;
    $('#cfg-dpi').value = cfg.dpi || 440;
    $('#cfg-nowindow').value = (cfg.no_window === false) ? 'false' : 'true';
  }

  // screen overlay
  const ov = $('#screen-overlay');
  if (!running) {
    ov.classList.remove('hidden');
    ov.textContent = 'Stopped — press Start to boot this device';
  } else if (!st.boot_completed) {
    ov.classList.remove('hidden');
    ov.innerHTML = `Android is booting…<br><span class="muted" style="font-size:11.5px">${st.adb_state === 'device' ? 'adb connected, waiting for boot_completed' : 'TCG software emulation — first boot can take a few minutes'}</span>`;
  } else if (!$('#screen-img').getAttribute('src')) {
    ov.classList.remove('hidden');
    ov.textContent = 'Waiting for framebuffer…';
  } else {
    ov.classList.add('hidden');
  }
  if (state.view === 'devices' && state.bootlogFor === inst.id && $('#tab-bootlog-active')) { /* keep stream */ }
}
async function updateConsoleStatus() {
  renderInstList();
  if (state.selected) renderConsole(false);
}

function screenMap(ev, img) {
  const rect = img.getBoundingClientRect();
  const iw = img.naturalWidth || 1080, ih = img.naturalHeight || 2400;
  const scale = Math.min(rect.width / iw, rect.height / ih);
  const dw = iw * scale, dh = ih * scale;
  const ox = rect.left + (rect.width - dw) / 2, oy = rect.top + (rect.height - dh) / 2;
  const x = Math.max(0, Math.min(iw - 1, Math.round((ev.clientX - ox) / dw * iw)));
  const y = Math.max(0, Math.min(ih - 1, Math.round((ev.clientY - oy) / dh * ih)));
  return { x, y };
}

function initPhoneInput() {
  const img = $('#screen-img');
  let down = null;
  const screen = $('#phone-screen');
  screen.addEventListener('pointerdown', (ev) => {
    if (!img.getAttribute('src')) return;
    down = { x: ev.clientX, y: ev.clientY, t: Date.now(), p: screenMap(ev, img) };
    screen.setPointerCapture && screen.setPointerCapture(ev.pointerId);
  });
  screen.addEventListener('pointerup', (ev) => {
    if (!down || !state.selected) { down = null; return; }
    const a = down.p; const b = screenMap(ev, img);
    const dist = Math.hypot(ev.clientX - down.x, ev.clientY - down.y);
    const dur = Math.min(1500, Math.max(120, Date.now() - down.t));
    down = null;
    let body;
    if (dist < 9) body = { action: 'tap', x: b.x, y: b.y };
    else body = { action: 'swipe', x1: a.x, y1: a.y, x2: b.x, y2: b.y, ms: dur };
    api(`/api/instances/${state.selected}/input`, { method: 'POST', json: body }).catch(e => toast(e.message, 'err'));
  });
  screen.addEventListener('pointercancel', () => { down = null; });
  screen.addEventListener('wheel', (ev) => {
    ev.preventDefault();
    if (!state.selected) return;
    const x = Math.round((img.naturalWidth || 1080) / 2);
    const h = img.naturalHeight || 2400;
    if (ev.deltaY > 0) api(`/api/instances/${state.selected}/input`, { method: 'POST', json: { action: 'swipe', x1: x, y1: Math.round(h * 0.72), x2: x, y2: Math.round(h * 0.32), ms: 260 } }).catch(() => { });
    else api(`/api/instances/${state.selected}/input`, { method: 'POST', json: { action: 'swipe', x1: x, y1: Math.round(h * 0.32), x2: x, y2: Math.round(h * 0.72), ms: 260 } }).catch(() => { });
  }, { passive: false });
}

async function screenTick() {
  const inst = selectedInstance();
  if (!inst || !inst.status || !inst.status.running) return;
  if (state.view !== 'devices' || state.selected !== inst.id) return;
  if (state.screenBusy) return;
  state.screenBusy = true;
  try {
    const r = await fetch(`/api/instances/${encodeURIComponent(inst.id)}/screenshot?max_age=0.5&t=${Date.now()}`);
    if (!r.ok) throw new Error('no frame');
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    const img = $('#screen-img');
    const old = state.screenUrl;
    img.onload = () => {
      if (old) URL.revokeObjectURL(old);
      if (selectedInstance() && selectedInstance().status && selectedInstance().status.boot_completed) $('#screen-overlay').classList.add('hidden');
    };
    img.src = url;
    state.screenUrl = url;
    state.screenMisses = 0;
    const st = selectedInstance();
    if (st && st.status && st.status.boot_completed) $('#screen-overlay').classList.add('hidden');
  } catch {
    state.screenMisses++;
    const st = selectedInstance();
    const ov = $('#screen-overlay');
    if (st && st.status && st.status.running && state.screenMisses > 2) {
      const img = $('#screen-img');
      if (!img.getAttribute('src')) {
        ov.classList.remove('hidden');
        if (st.status.adb_state === 'device') ov.textContent = 'adb connected — capturing framebuffer…';
      }
    }
  } finally {
    state.screenBusy = false;
  }
}

async function startSelected() {
  const inst = selectedInstance();
  if (!inst) return;
  const btn = $('#btn-start'); btn.disabled = true;
  try {
    const r = await api(`/api/instances/${encodeURIComponent(inst.id)}/start`, { method: 'POST' });
    jobFollow(r.job_id, {
      bar: '#start-job-bar', pct: '#start-job-pct', msg: '#start-job-msg', box: '#start-job',
    }, (d) => {
      btn.disabled = false;
      if (d.state === 'done') {
        toast('Device launched', 'ok');
        refreshInstances();
      } else {
        toast('Start failed: ' + (d.error || 'error'), 'err');
      }
    });
  } catch (e) { btn.disabled = false; toast(e.message, 'err'); }
}
async function stopSelected() {
  const inst = selectedInstance();
  if (!inst) return;
  try {
    await api(`/api/instances/${encodeURIComponent(inst.id)}/stop`, { method: 'POST' });
    toast('Device stopped');
    closeBootLog();
    refreshInstances();
  } catch (e) { toast(e.message, 'err'); }
}
async function deleteSelected() {
  const inst = selectedInstance();
  if (!inst) return;
  if (!confirm(`Delete device "${inst.name}" and its AVD/userdata?`)) return;
  try {
    await api(`/api/instances/${encodeURIComponent(inst.id)}/delete`, { method: 'POST' });
    state.selected = null;
    closeBootLog();
    toast('Device deleted');
    refreshInstances();
    renderConsole();
    refreshStatus();
  } catch (e) { toast(e.message, 'err'); }
}

/* ---------------- tabs ---------------- */
function switchTab(name) {
  $$('#con-tabs .tab').forEach(t => t.classList.toggle('active', t.dataset.tab === name));
  $$('.tabpane').forEach(p => p.classList.toggle('active', p.dataset.pane === name));
  const inst = selectedInstance();
  if (!inst) return;
  const iid = encodeURIComponent(inst.id);
  if (name === 'apps') refreshPackages();
  if (name === 'notifications') refreshNotifs();
  if (name === 'logcat') { refreshLogcat(); syncLogcatTimer(); }
  if (name === 'bootlog') openBootLog(inst.id);
  if (name === 'props') refreshProps();
  if (name !== 'bootlog') closeBootLog();
  if (name !== 'logcat') stopLogcatTimer();
}

/* ---------------- apps ---------------- */
async function refreshPackages() {
  const inst = selectedInstance(); if (!inst) return;
  const box = $('#pkg-list');
  box.innerHTML = '<div class="list-item"><span class="muted">Loading packages…</span></div>';
  try {
    const r = await api(`/api/instances/${encodeURIComponent(inst.id)}/packages?all=${state.pkgsAll ? 1 : 0}`);
    const pkgs = r.packages || [];
    box.innerHTML = pkgs.length ? pkgs.map(p => `<div class="list-item"><span>${esc(p)}</span><button class="btn ghost sm" data-uninstall="${esc(p)}">Uninstall</button></div>`).join('') : '<div class="list-item"><span class="muted">No packages (is the device booted?)</span></div>';
  } catch (e) {
    box.innerHTML = `<div class="list-item"><span class="muted">${esc(e.message)}</span></div>`;
  }
}
async function installApk() {
  const inst = selectedInstance(); if (!inst) return;
  const st = $('#apk-status');
  const f = $('#apk-file').files[0];
  const path = $('#apk-path').value.trim();
  if (!f && !path) { toast('Choose an APK or enter a local path', 'err'); return; }
  st.textContent = 'Installing…';
  try {
    let res;
    if (f) {
      const fd = new FormData(); fd.append('file', f);
      const r = await fetch(`/api/instances/${encodeURIComponent(inst.id)}/install`, { method: 'POST', body: fd });
      res = await r.json(); if (!r.ok) throw new Error(res.error || 'install failed');
    } else {
      res = await api(`/api/instances/${encodeURIComponent(inst.id)}/install`, { method: 'POST', json: { path } });
    }
    st.textContent = res.ok ? 'Installed successfully' : 'Install failed';
    toast(res.ok ? 'APK installed' : 'Install failed: ' + (res.output || '').slice(-160), res.ok ? 'ok' : 'err');
    if (res.ok) { $('#apk-file').value = ''; $('#apk-path').value = ''; refreshPackages(); }
  } catch (e) { st.textContent = e.message; toast(e.message, 'err'); }
}

/* ---------------- files ---------------- */
async function pushFile() {
  const inst = selectedInstance(); if (!inst) return;
  const st = $('#push-status');
  const f = $('#push-file').files[0];
  const path = $('#push-path').value.trim();
  const remote = $('#push-remote').value.trim();
  if (!f && !path) { toast('Choose a file or enter a local path', 'err'); return; }
  st.textContent = 'Pushing…';
  try {
    let res;
    if (f) {
      const fd = new FormData(); fd.append('file', f); if (remote) fd.append('remote', remote);
      const r = await fetch(`/api/instances/${encodeURIComponent(inst.id)}/push`, { method: 'POST', body: fd });
      res = await r.json(); if (!r.ok) throw new Error(res.error || 'push failed');
    } else {
      res = await api(`/api/instances/${encodeURIComponent(inst.id)}/push`, { method: 'POST', json: { path, remote: remote || undefined } });
    }
    st.textContent = res.ok ? ('Pushed → ' + res.remote) : ('Push failed: ' + (res.output || ''));
    toast(res.ok ? 'File pushed to ' + res.remote : 'Push failed', res.ok ? 'ok' : 'err');
    if (res.ok) { $('#push-file').value = ''; $('#push-path').value = ''; }
  } catch (e) { st.textContent = e.message; toast(e.message, 'err'); }
}

/* ---------------- clipboard ---------------- */
async function clipLoadPc() {
  try { const r = await api('/api/clipboard'); $('#clip-text').value = r.text || ''; $('#clip-status').textContent = 'Loaded from Windows clipboard'; }
  catch (e) { $('#clip-status').textContent = e.message; }
}
async function clipSetPc() {
  try { await api('/api/clipboard', { method: 'POST', json: { text: $('#clip-text').value } }); $('#clip-status').textContent = 'Copied to Windows clipboard'; }
  catch (e) { $('#clip-status').textContent = e.message; }
}
async function clipSend() {
  const inst = selectedInstance(); if (!inst) return;
  const text = $('#clip-text').value; if (!text) { toast('Nothing to send', 'err'); return; }
  try {
    const r = await api(`/api/instances/${encodeURIComponent(inst.id)}/clipboard`, { method: 'POST', json: { text } });
    $('#clip-status').textContent = `Sent ${r.sent} characters to Android`;
  } catch (e) { $('#clip-status').textContent = e.message; toast(e.message, 'err'); }
}

/* ---------------- notifications ---------------- */
async function refreshNotifs() {
  const inst = selectedInstance(); if (!inst) return;
  const box = $('#notif-list'), st = $('#notif-status');
  st.textContent = 'Loading…';
  try {
    const r = await api(`/api/instances/${encodeURIComponent(inst.id)}/notifications`);
    state.notifs = r.notifications || [];
    st.textContent = `${state.notifs.length} active`;
    box.innerHTML = state.notifs.length ? state.notifs.map((n, i) => `<div class="notif-item" data-ni="${i}">
        <div class="notif-pkg">${esc(n.package || 'unknown')}</div>
        ${n.title ? `<div class="notif-title">${esc(n.title)}</div>` : ''}
        ${n.text ? `<div class="notif-text">${esc(n.text)}</div>` : ''}
      </div>`).join('') : '<div class="empty" style="padding:26px"><p>No active notifications (or device not booted).</p></div>';
  } catch (e) { st.textContent = e.message; box.innerHTML = ''; }
}
async function copyNotifs() {
  const txt = (state.notifs || []).map(n => `${n.package}: ${n.title || ''} ${n.text || ''}`.trim()).join('\n');
  if (!txt) { toast('No notifications to copy', 'err'); return; }
  await api('/api/clipboard', { method: 'POST', json: { text: txt } });
  toast('Notifications copied to Windows clipboard', 'ok');
}

/* ---------------- boot log ---------------- */
function closeBootLog() {
  if (state.bootlogES) { state.bootlogES.close(); state.bootlogES = null; }
  state.bootlogFor = null;
}
function openBootLog(iid) {
  if (state.bootlogFor === iid && state.bootlogES) return;
  closeBootLog();
  state.bootlogFor = iid;
  const pre = $('#bootlog-view');
  pre.textContent = '';
  $('#bootlog-status').textContent = 'streaming kernel / emulator output…';
  const es = new EventSource(`/api/instances/${encodeURIComponent(iid)}/log/stream?tail=160`);
  state.bootlogES = es;
  es.onmessage = (e) => {
    try {
      const d = JSON.parse(e.data);
      if (d.line !== undefined) {
        pre.textContent += d.line + '\n';
        if (pre.textContent.length > 300000) pre.textContent = pre.textContent.slice(-220000);
        pre.scrollTop = pre.scrollHeight;
      }
    } catch { }
  };
  es.addEventListener('end', () => { $('#bootlog-status').textContent = 'stream ended'; if (state.bootlogES === es) { es.close(); state.bootlogES = null; state.bootlogFor = null; } });
  es.onerror = () => { if (state.bootlogES === es) { es.close(); state.bootlogES = null; $('#bootlog-status').textContent = 'stream disconnected'; } };
}

/* ---------------- logcat ---------------- */
async function refreshLogcat() {
  const inst = selectedInstance(); if (!inst) return;
  const st = $('#logcat-status');
  if (!inst.status || !inst.status.running) { $('#logcat-view').textContent = 'Device is not running.'; return; }
  st.textContent = 'loading…';
  try {
    const r = await fetch(`/api/instances/${encodeURIComponent(inst.id)}/logcat?lines=250`);
    const t = await r.text();
    $('#logcat-view').textContent = t || '(empty)';
    st.textContent = 'updated ' + new Date().toLocaleTimeString();
  } catch (e) { st.textContent = e.message; }
}
function syncLogcatTimer() {
  stopLogcatTimer();
  if ($('#logcat-auto').checked) state.logcatTimer = setInterval(() => { if (state.view === 'devices' && $('.tabpane[data-pane="logcat"]').classList.contains('active')) refreshLogcat(); }, 3000);
}
function stopLogcatTimer() { if (state.logcatTimer) { clearInterval(state.logcatTimer); state.logcatTimer = null; } }

/* ---------------- props ---------------- */
async function refreshProps() {
  const inst = selectedInstance(); if (!inst) return;
  const box = $('#props-table'), st = $('#props-status');
  st.textContent = 'loading…';
  try {
    const r = await api(`/api/instances/${encodeURIComponent(inst.id)}/props`);
    const entries = Object.entries(r.props || {});
    box.innerHTML = entries.map(([k, v]) => `<div class="pk">${esc(k)}</div><div class="pv">${esc(v)}</div>`).join('') || '<div class="pk span2 muted">No properties (device not booted?)</div>';
    st.textContent = '';
  } catch (e) { st.textContent = e.message; }
}

/* ---------------- engines ---------------- */
function renderEngines() {
  const grid = $('#engine-grid');
  if (!grid) return;
  const engs = state.engines || {};
  const cards = [];
  const em = engs['emulator-arm64'];
  if (em) {
    cards.push(`<div class="engine-card">
      <div class="engine-head"><div class="engine-name">ARM64 Emulator Engine</div><span class="badge ${em.available ? 'x86' : 'warn'}">${em.available ? 'available' : 'not installed'}</span></div>
      <div class="kv">
        <div class="k">backend id</div><div class="v">emulator-arm64</div>
        <div class="k">firmware</div><div class="v">arm64-v8a / GSI / arm images</div>
        <div class="k">emulator dir</div><div class="v">${esc(em.emulator_dir || '—')}</div>
        <div class="k">version</div><div class="v">${esc(em.emulator_version || '—')}</div>
        <div class="k">image dir</div><div class="v">${esc(em.image_dir || '—')}</div>
        <div class="k">machine</div><div class="v">${esc(em.machine || '—')}</div>
        <div class="k">acceleration</div><div class="v">${esc(em.acceleration || '—')}</div>
        <div class="k">host layer</div><div class="v">${esc(em.window_stack || '—')}</div>
        <div class="k">disabled features</div><div class="v">${esc((em.disabled_features || []).join(', '))}</div>
      </div>
      ${em.error ? `<div class="modal-hint" style="margin-top:10px">${esc(em.error)}</div>` : ''}
      <div class="hint">Boots imported ARM64 firmware by wrapping the system image into an emulator super/GPT disk and launching the bundled QEMU ARM64 backend (TCG).</div>
    </div>`);
  }
  const wsa = engs['wsa-native'];
  if (wsa) {
    const slots = wsa.slots || [];
    cards.push(`<div class="engine-card">
      <div class="engine-head"><div class="engine-name">Native WSA Engine</div><span class="badge ${wsa.available ? 'x86' : 'warn'}">${wsa.available ? 'available' : 'not found'}</span></div>
      <div class="kv">
        <div class="k">backend id</div><div class="v">wsa-native</div>
        <div class="k">firmware</div><div class="v">x86 / x86_64 (amd64) images</div>
        <div class="k">install dir</div><div class="v">${esc(wsa.install_dir || '—')}</div>
        <div class="k">service</div><div class="v">${esc(wsa.service_status || 'Unknown')}</div>
        <div class="k">package family</div><div class="v">${esc(wsa.package_family || '—')}</div>
        <div class="k">adb hostport</div><div class="v">${esc(wsa.adb_hostport || '—')}</div>
      </div>
      <div class="subhead" style="margin-top:14px">WSA-Reborn compatible slots</div>
      <div class="slot-list">${slots.length ? slots.map(s => `<span class="badge ${s.complete ? 'neutral' : 'warn'}">${esc(s.slot)}${s.complete ? '' : ' · incomplete'}</span>`).join('') : '<span class="muted small">No alternate slots installed — stock WSA images are used.</span>'}</div>
      <div class="hint">${esc(wsa.limits || '')}</div>
    </div>`);
  }
  grid.innerHTML = cards.join('');
}

/* ---------------- polling ---------------- */
function boot() {
  // nav
  $$('.nav-item').forEach(b => b.addEventListener('click', () => showView(b.dataset.view)));
  // library
  $('#btn-import').addEventListener('click', () => {
    const p = $('#import-path').value.trim().replace(/^"|"$/g, '');
    if (!p) { toast('Enter a firmware path on this PC', 'err'); return; }
    doImport(p, $('#import-name').value.trim(), null);
  });
  $('#import-path').addEventListener('keydown', e => { if (e.key === 'Enter') $('#btn-import').click(); });
  $('#btn-upload').addEventListener('click', () => $('#file-upload').click());
  $('#file-upload').addEventListener('change', () => {
    const f = $('#file-upload').files[0];
    if (f) doImport(null, $('#import-name').value.trim() || f.name, f);
    $('#file-upload').value = '';
  });
  $('#rom-grid').addEventListener('click', async (ev) => {
    const btn = ev.target.closest('[data-action]'); if (!btn) return;
    const id = btn.dataset.id, action = btn.dataset.action;
    if (action === 'create') openNewDeviceModal(id);
    if (action === 'detail') openDetail(id);
    if (action === 'delete') {
      if (!confirm('Delete this ROM and its extracted images?')) return;
      try { await api('/api/roms/' + encodeURIComponent(id), { method: 'DELETE' }); toast('ROM deleted'); refreshRoms(); refreshStatus(); }
      catch (e) { toast(e.message, 'err'); }
    }
  });
  // modals
  $$('.modal-close').forEach(b => b.addEventListener('click', closeModal));
  $('#modal-back').addEventListener('click', (ev) => { if (ev.target === $('#modal-back')) closeModal(); });
  $('#new-rom').addEventListener('change', backendHint);
  $('#new-backend').addEventListener('change', backendHint);
  $('#btn-create-go').addEventListener('click', async () => {
    const romId = $('#new-rom').value;
    if (!romId) return;
    const cfg = {
      memory_mb: parseInt($('#new-memory').value || '3072', 10),
      cores: parseInt($('#new-cores').value || '4', 10),
      width: parseInt($('#new-width').value || '1080', 10),
      height: parseInt($('#new-height').value || '2400', 10),
      dpi: parseInt($('#new-dpi').value || '440', 10),
      gpu: $('#new-gpu').value,
      no_window: $('#new-nowindow').checked,
    };
    try {
      const r = await api('/api/instances', { method: 'POST', json: { name: $('#new-name').value.trim(), rom_id: romId, backend: $('#new-backend').value || null, config: cfg } });
      closeModal();
      toast('Device created', 'ok');
      await refreshInstances();
      showView('devices');
      selectInstance(r.instance.id);
      refreshStatus();
    } catch (e) { toast(e.message, 'err'); }
  });
  $('#btn-detail-create').addEventListener('click', () => { const id = state.detailRom; closeModal(); if (id) openNewDeviceModal(id); });

  // devices header
  $('#btn-new-device').addEventListener('click', () => openNewDeviceModal());
  $('#inst-list').addEventListener('click', (ev) => { const c = ev.target.closest('.inst-card'); if (c) selectInstance(c.dataset.id); });
  $('#btn-start').addEventListener('click', startSelected);
  $('#btn-stop').addEventListener('click', stopSelected);
  $('#btn-del-inst').addEventListener('click', deleteSelected);
  $('#btn-window').addEventListener('click', async () => {
    const inst = selectedInstance(); if (!inst) return;
    try { const r = await api(`/api/instances/${encodeURIComponent(inst.id)}/window`, { method: 'POST' }); toast('Host window launched (pid ' + r.pid + ')', 'ok'); }
    catch (e) { toast(e.message, 'err'); }
  });
  // phone tools
  $$('.phone-tools .tool[data-key]').forEach(b => b.addEventListener('click', () => {
    if (!state.selected) return;
    api(`/api/instances/${encodeURIComponent(state.selected)}/input`, { method: 'POST', json: { action: 'key', key: parseInt(b.dataset.key, 10) } }).catch(e => toast(e.message, 'err'));
  }));
  $('#btn-refresh-screen').addEventListener('click', () => { state.screenMisses = 0; screenTick(); });
  $('#btn-send-text').addEventListener('click', () => {
    const inst = selectedInstance(); if (!inst) return;
    const t = $('#input-text').value; if (!t) return;
    api(`/api/instances/${encodeURIComponent(inst.id)}/input`, { method: 'POST', json: { action: 'text', text: t } })
      .then(() => { $('#input-text').value = ''; }).catch(e => toast(e.message, 'err'));
  });
  $('#input-text').addEventListener('keydown', e => { if (e.key === 'Enter') $('#btn-send-text').click(); });

  // tabs
  $$('#con-tabs .tab').forEach(t => t.addEventListener('click', () => switchTab(t.dataset.tab)));

  // overview config
  $('#btn-save-cfg').addEventListener('click', async () => {
    const inst = selectedInstance(); if (!inst) return;
    const cfg = {
      memory_mb: parseInt($('#cfg-memory').value || '3072', 10),
      cores: parseInt($('#cfg-cores').value || '4', 10),
      gpu: $('#cfg-gpu').value,
      width: parseInt($('#cfg-width').value || '1080', 10),
      height: parseInt($('#cfg-height').value || '2400', 10),
      dpi: parseInt($('#cfg-dpi').value || '440', 10),
      no_window: $('#cfg-nowindow').value === 'true',
    };
    try {
      await api(`/api/instances/${encodeURIComponent(inst.id)}`, { method: 'PATCH', json: { config: cfg } });
      toast('Configuration saved — restart the device to apply', 'ok');
      refreshInstances();
    } catch (e) { toast(e.message, 'err'); }
  });

  // apps
  $('#btn-apk-browse').addEventListener('click', () => $('#apk-file').click());
  $('#apk-file').addEventListener('change', () => { const f = $('#apk-file').files[0]; if (f) $('#apk-path').value = f.name + '  (browser upload)'; });
  $('#btn-install-apk').addEventListener('click', installApk);
  $('#btn-refresh-pkgs').addEventListener('click', refreshPackages);
  $('#pkgs-all').addEventListener('change', () => { state.pkgsAll = $('#pkgs-all').checked; refreshPackages(); });
  $('#pkg-list').addEventListener('click', async (ev) => {
    const b = ev.target.closest('[data-uninstall]'); if (!b || !state.selected) return;
    const pkg = b.dataset.uninstall;
    try { const r = await api(`/api/instances/${encodeURIComponent(state.selected)}/uninstall`, { method: 'POST', json: { package: pkg } }); toast(r.ok ? 'Uninstalled ' + pkg : 'Uninstall failed', r.ok ? 'ok' : 'err'); refreshPackages(); }
    catch (e) { toast(e.message, 'err'); }
  });

  // files
  $('#btn-push-browse').addEventListener('click', () => $('#push-file').click());
  $('#push-file').addEventListener('change', () => { const f = $('#push-file').files[0]; if (f) $('#push-path').value = f.name + '  (browser upload)'; });
  $('#btn-push').addEventListener('click', pushFile);

  // clipboard
  $('#btn-clip-pc').addEventListener('click', clipLoadPc);
  $('#btn-clip-setpc').addEventListener('click', clipSetPc);
  $('#btn-clip-send').addEventListener('click', clipSend);

  // notifications
  $('#btn-refresh-notifs').addEventListener('click', refreshNotifs);
  $('#btn-copy-notifs').addEventListener('click', copyNotifs);
  $('#notif-list').addEventListener('click', async (ev) => {
    const el = ev.target.closest('[data-ni]'); if (!el) return;
    const n = state.notifs[parseInt(el.dataset.ni, 10)];
    if (!n) return;
    const txt = `${n.title || ''}\n${n.text || ''}`.trim() || n.package;
    try { await api('/api/clipboard', { method: 'POST', json: { text: txt } }); toast('Notification copied to Windows clipboard', 'ok'); } catch { }
  });

  // boot log
  $('#btn-clear-bootlog').addEventListener('click', () => { $('#bootlog-view').textContent = ''; });

  // logcat
  $('#btn-refresh-logcat').addEventListener('click', refreshLogcat);
  $('#logcat-auto').addEventListener('change', syncLogcatTimer);

  // props
  $('#btn-refresh-props').addEventListener('click', refreshProps);

  initPhoneInput();

  // first load
  refreshStatus();
  refreshRoms();
  refreshInstances();
  setInterval(() => { screenTick(); }, 1100);
  setInterval(() => { refreshInstances(); }, 2500);
  setInterval(() => { refreshStatus(); }, 6000);
}
document.addEventListener('DOMContentLoaded', boot);
