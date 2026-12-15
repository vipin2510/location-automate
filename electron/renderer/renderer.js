'use strict';

const EDITABLE = ['mobile'];
// Read-only columns shown in the grid, in display order after the editable ones.
const READONLY = ['operator', 'target_num', 'message', 'status', 'sent_at',
  'reply', 'lat', 'long', 'maps_link'];
const $ = (id) => document.getElementById(id);

let port = 8080;
let username = 'sms';
let subnet = '';
let running = false;
let mode = 'local';
let cloudUrl = 'https://api.sms-gate.app/3rdparty/v1';
const dirtyRows = new Set(); // grid row indices the user is editing (don't auto-overwrite)

// ------------------------------------------------------------- connection

async function loadNetwork() {
  const net = await window.api.getNetworkInfo();
  subnet = net.subnet;
  $('netRouter').textContent = net.routerIp || '(unknown)';
  $('netPc').textContent = net.pcIp ? `${net.pcIp}  (network ${net.subnet}.x)` : '(unknown)';
  $('netSsid').textContent = net.ssid || 'PC is on Ethernet — connect the phone to the Wi-Fi from the router above';
}

async function loadConn() {
  const cfg = await window.api.loadConfig();
  port = cfg.port || 8080;
  username = cfg.username || 'sms';
  mode = cfg.mode || 'local';
  cloudUrl = cfg.cloudUrl || cloudUrl;
  $('host').value = cfg.host || '';
  $('password').value = cfg.password || '';
  $('cloudUser').value = cfg.username || '';
  $('cloudUrl').value = cloudUrl;
  $('mode').value = mode;
  applyMode();
}

// Show the fields that belong to the selected mode.
function applyMode() {
  mode = $('mode').value;
  $('localFields').style.display = mode === 'cloud' ? 'none' : '';
  $('cloudFields').style.display = mode === 'cloud' ? '' : 'none';
}
$('mode').addEventListener('change', applyMode);

// The connection settings to send to the main process. `user` is read by
// test-connection; `username` is what gets persisted into config.json.
function connParams() {
  const m = $('mode').value;
  if (m === 'cloud') {
    const user = $('cloudUser').value.trim() || 'sms';
    return { mode: m, user, username: user, password: $('password').value,
             cloudUrl: $('cloudUrl').value.trim() || cloudUrl };
  }
  return { mode: m, host: $('host').value.trim(), port, user: username, username,
           password: $('password').value };
}

$('scanBtn').addEventListener('click', async () => {
  const status = $('connStatus');
  if (!subnet) { status.className = 'status bad'; status.textContent = 'No local network detected.'; return; }
  status.className = 'status'; status.textContent = `Scanning ${subnet}.1–254 for the phone…`;
  $('scanBtn').disabled = true;
  const res = await window.api.scanGateway({ subnet, port });
  $('scanBtn').disabled = false;
  if (res.found) {
    $('host').value = res.found;
    status.className = 'status ok';
    status.textContent = `Found a device at ${res.found}. Enter the password and Test.`;
  } else {
    status.className = 'status bad';
    status.textContent = 'No device found on port 8080. Is the app’s Local Server "Online" and on this Wi-Fi?';
  }
});

$('testBtn').addEventListener('click', async () => {
  const status = $('connStatus');
  const p = connParams();
  if (p.mode === 'local' && !p.host) { status.className = 'status bad'; status.textContent = 'Enter the phone IP first.'; return; }
  if (p.mode === 'cloud' && !p.user) { status.className = 'status bad'; status.textContent = 'Enter the cloud username first.'; return; }
  status.className = 'status'; status.textContent = 'Testing…';
  const r = await window.api.testConnection(p);
  if (r.ok) {
    await window.api.saveConfig(p);
    status.className = 'status ok';
    if (r.cloud && r.battery === undefined) {
      status.textContent = `Connected to cloud ✓${r.version ? ` (app v${r.version})` : ''}. Settings saved.`;
    } else {
      const chg = r.charging ? ', charging' : '';
      status.textContent = `Connected ✓  battery ${r.battery}%${chg}, internet ${r.connection ? 'up' : 'down'} (app v${r.version}). Settings saved.`;
    }
  } else {
    status.className = 'status bad';
    status.textContent = `Failed: ${r.error}`;
  }
});

// ------------------------------------------------------------- numbers grid

function statusBadge(s) {
  const v = (s || '').toLowerCase();
  let cls = 'pending', text = s || 'pending';
  if (v.startsWith('replied')) cls = 'replied';
  else if (v.startsWith('sent')) cls = 'sent';
  else if (v.startsWith('error')) { cls = 'error'; text = 'error'; }
  else if (v.startsWith('no route') || v.startsWith('operator unknown')) { cls = 'error'; }
  return `<span class="badge ${cls}">${text}</span>`;
}

// Render a single read-only display cell for the given key.
function readonlyCell(row, key) {
  const td = document.createElement('td');
  td.className = 'readonly';
  td.dataset.key = key;
  if (key === 'status') td.innerHTML = statusBadge(row[key]);
  else if (key === 'maps_link') setMapCell(td, row[key]);
  else td.textContent = row[key] || '';
  return td;
}

// The map column shows a short "open" link (Google Maps opens in the browser).
function setMapCell(td, url) {
  td.textContent = '';
  if (!url) return;
  const a = document.createElement('a');
  a.href = '#';
  a.textContent = 'map';
  a.title = url;
  a.addEventListener('click', (e) => { e.preventDefault(); window.api.openExternal(url); });
  td.appendChild(a);
}

function renderRow(row, index) {
  const tr = document.createElement('tr');
  tr.dataset.index = index;
  const status = (row.status || '').trim();
  const pending = !status;                                  // never sent yet
  const replied = status.toLowerCase().startsWith('replied'); // finished
  if (!pending) tr.classList.add('sent');

  // mobile — editable while the row is still pending, otherwise locked
  const mobileTd = document.createElement('td');
  if (pending) {
    const inp = document.createElement('input');
    inp.type = 'text';
    inp.value = row.mobile || '';
    inp.dataset.key = 'mobile';
    mobileTd.appendChild(inp);
  } else {
    mobileTd.className = 'readonly';
    mobileTd.dataset.key = 'mobile';
    mobileTd.textContent = row.mobile || '';
  }
  tr.appendChild(mobileTd);

  // operator — a manual dropdown you can change any time until the row is
  // answered, so you can fix it when the automatic fetch fails or is wrong.
  if (!replied) {
    const opTd = document.createElement('td');
    opTd.appendChild(operatorChoice(row.operator || ''));
    tr.appendChild(opTd);
  } else {
    tr.appendChild(readonlyCell(row, 'operator'));
  }

  for (const key of READONLY) {
    if (key === 'operator') continue; // handled above
    tr.appendChild(readonlyCell(row, key));
  }

  // action cell: delete a pending row, or resend an already-sent/failed one
  // (so a corrected operator can be tried again). Replied rows have no action.
  const act = document.createElement('td');
  if (pending) {
    const b = document.createElement('button');
    b.className = 'del'; b.title = 'Remove row'; b.textContent = '×';
    b.addEventListener('click', () => { tr.remove(); });
    act.appendChild(b);
  } else if (!replied) {
    const b = document.createElement('button');
    b.className = 'resend'; b.title = 'Resend with the current operator'; b.textContent = '↻';
    b.addEventListener('click', () => resendRow(tr));
    act.appendChild(b);
  }
  tr.appendChild(act);

  tr.addEventListener('input', () => dirtyRows.add(index));
  return tr;
}

// Clear a sent/failed row's result fields so the backend sends it again — using
// whatever operator is currently selected in its dropdown.
async function resendRow(tr) {
  const idx = [...$('gridBody').children].indexOf(tr);
  if (idx < 0) return;
  const status = $('saveStatus');
  await window.api.saveCsv(gridToRows()); // persist any operator change first
  const r = await window.api.resetRows([idx]);
  await loadGrid();
  status.className = r.ok ? 'status ok' : 'status bad';
  status.textContent = r.ok
    ? 'Row queued to resend — it goes out on the next pass while running.'
    : 'Resend failed.';
  setTimeout(() => (status.textContent = ''), 4000);
}

// A blank-allowed operator dropdown for the numbers grid. Blank = "(auto)":
// let the backend look the operator up. A fetched/custom value is kept as an
// extra option so it survives even if it isn't one of the known operators.
function operatorChoice(value) {
  const sel = document.createElement('select');
  sel.dataset.key = 'operator';
  const opts = ['', ...KNOWN_OPERATORS];
  if (value && !opts.includes(value)) opts.push(value);
  for (const o of opts) {
    const opt = document.createElement('option');
    opt.value = o;
    opt.textContent = o || '(auto)';
    if (o === value) opt.selected = true;
    sel.appendChild(opt);
  }
  return sel;
}

// Select `value` in a dropdown, adding it as an option first if it isn't one of
// the presets (e.g. a fetched brand like "Vodafone", which the backend aliases).
function setSelectValue(sel, value) {
  if (value && ![...sel.options].some((o) => o.value === value)) {
    const opt = document.createElement('option');
    opt.value = value; opt.textContent = value;
    sel.appendChild(opt);
  }
  sel.value = value;
  sel.dispatchEvent(new Event('input', { bubbles: true })); // mark the row dirty
}

function gridToRows() {
  const rows = [];
  for (const tr of $('gridBody').querySelectorAll('tr')) {
    const row = {};
    for (const el of tr.querySelectorAll('input[data-key]')) row[el.dataset.key] = el.value;
    for (const el of tr.querySelectorAll('select[data-key]')) row[el.dataset.key] = el.value;
    for (const td of tr.querySelectorAll('td.readonly[data-key]')) {
      if (td.dataset.key === 'status') continue;     // badge, recovered on reload
      if (td.dataset.key === 'maps_link') continue;  // link element, recovered on reload
      row[td.dataset.key] = td.textContent;
    }
    const badge = tr.querySelector('td .badge');
    row.status = badge ? (badge.textContent === 'pending' ? '' : badge.textContent) : '';
    const mapTd = tr.querySelector('td.readonly[data-key="maps_link"] a');
    if (mapTd) row.maps_link = mapTd.title;
    rows.push(row);
  }
  return rows;
}

async function loadGrid() {
  const rows = await window.api.loadCsv();
  const body = $('gridBody');
  body.innerHTML = '';
  rows.forEach((row, i) => body.appendChild(renderRow(row, i)));
  dirtyRows.clear();
}

// Refresh read-only columns (operator/status/reply/location) without disturbing edits.
async function refreshStatuses() {
  if (!running) return;
  const rows = await window.api.loadCsv();
  const trs = $('gridBody').querySelectorAll('tr');
  rows.forEach((row, i) => {
    const tr = trs[i];
    if (!tr || dirtyRows.has(i)) return;
    const set = (key, val) => {
      const td = tr.querySelector(`td.readonly[data-key="${key}"]`);
      if (!td) return;
      if (key === 'status') td.innerHTML = statusBadge(val);
      else if (key === 'maps_link') setMapCell(td, val);
      else td.textContent = val || '';
    };
    for (const key of READONLY) set(key, row[key]);
    // If a row became sent, lock its mobile input visually.
    if (row.status && row.status.trim() && !tr.classList.contains('sent')) tr.classList.add('sent');
  });
}

const EMPTY_ROW = () => ({
  mobile: '', operator: '', target_num: '', message: '', status: '', sent_at: '',
  reply: '', reply_at: '', lat: '', long: '', maps_link: '',
});

$('addBtn').addEventListener('click', () => {
  const body = $('gridBody');
  const index = body.querySelectorAll('tr').length;
  const tr = renderRow(EMPTY_ROW(), index);
  body.appendChild(tr);
  dirtyRows.add(index);
  const first = tr.querySelector('input');
  if (first) first.focus();
});

$('saveBtn').addEventListener('click', async () => {
  const status = $('saveStatus');
  const rows = gridToRows();
  const r = await window.api.saveCsv(rows);
  if (r.ok) {
    status.className = 'status ok';
    status.textContent = `Saved ${r.count} row(s).`;
    dirtyRows.clear();
    setTimeout(() => (status.textContent = ''), 3000);
  } else {
    status.className = 'status bad';
    status.textContent = 'Save failed.';
  }
});

// ------------------------------------------------------------- bulk add

$('bulkAddBtn').addEventListener('click', () => {
  const status = $('bulkStatus');
  const raw = $('bulkNumbers').value;
  // One number per line; commas/semicolons also split; spaces inside a number
  // (e.g. "+91 98765 43210") are stripped so it stays a single number.
  const tokens = raw.split(/[\n,;]+/).map((s) => s.replace(/\s+/g, '')).filter(Boolean);
  if (!tokens.length) {
    status.className = 'status bad';
    status.textContent = 'Enter at least one number.';
    return;
  }
  const body = $('gridBody');
  let index = body.querySelectorAll('tr').length;
  for (const t of tokens) {
    const row = EMPTY_ROW();
    row.mobile = t;
    body.appendChild(renderRow(row, index));
    dirtyRows.add(index);
    index++;
  }
  status.className = 'status ok';
  status.textContent = `Added ${tokens.length} row(s). Review and click Save numbers.`;
  $('bulkNumbers').value = '';
});

// ------------------------------------------------------------- operators + export

// Read a cell's value whether it is an editable input or a read-only cell.
function cellValue(tr, key) {
  const inp = tr.querySelector(`input[data-key="${key}"]`);
  if (inp) return inp.value.trim();
  const td = tr.querySelector(`td.readonly[data-key="${key}"]`);
  return td ? td.textContent.trim() : '';
}

$('fetchOpBtn').addEventListener('click', async () => {
  const btn = $('fetchOpBtn');
  const status = $('saveStatus');
  const trs = [...$('gridBody').querySelectorAll('tr')];
  btn.disabled = true;
  let done = 0;
  for (const tr of trs) {
    const num = cellValue(tr, 'mobile');
    const opSel = tr.querySelector('select[data-key="operator"]');     // pending row
    const opTd = tr.querySelector('td.readonly[data-key="operator"]'); // sent row
    if (!opSel && !opTd) continue;
    const current = opSel ? opSel.value.trim() : opTd.textContent.trim();
    if (!num) { if (opSel) setSelectValue(opSel, ''); else opTd.textContent = ''; continue; }
    if (current) continue; // already set (fetched or chosen manually) — skip
    status.className = 'status';
    status.textContent = `Looking up operators… (${done + 1})`;
    const r = await window.api.lookupOperator(num);
    const val = r.operator || '';
    if (opSel) setSelectValue(opSel, val);
    else opTd.textContent = val || `? (${r.error || 'unknown'})`;
    done++;
    await new Promise((res) => setTimeout(res, 300)); // be gentle on the endpoint
  }
  // Persist the fetched operators (they live in a UI-owned column).
  await window.api.saveCsv(gridToRows());
  btn.disabled = false;
  status.className = 'status ok';
  status.textContent = `Fetched operators for ${done} number(s) and saved.`;
  setTimeout(() => (status.textContent = ''), 4000);
});

const CSV_HEADERS = ['mobile', 'operator', 'target_num', 'message', 'status', 'sent_at',
  'reply', 'reply_at', 'lat', 'long', 'maps_link'];

// Merge UI-owned columns (grid) with tool-written columns (disk) so exports
// include replies/location captured by the backend.
async function currentRowsForExport() {
  const grid = gridToRows();
  const disk = await window.api.loadCsv();
  return grid.map((g, i) => {
    const base = disk[i] || {};
    const row = {};
    for (const h of CSV_HEADERS) {
      // mobile/operator come from the grid; everything else from disk.
      row[h] = (h === 'mobile' || h === 'operator') ? (g[h] || '') : (base[h] || '');
    }
    return row;
  });
}

function rowsToCsv(rows) {
  const esc = (v) => {
    const s = String(v == null ? '' : v);
    return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  };
  const lines = [CSV_HEADERS.join(',')];
  for (const r of rows) lines.push(CSV_HEADERS.map((h) => esc(r[h])).join(','));
  return lines.join('\r\n');
}

$('copyBtn').addEventListener('click', async () => {
  const status = $('saveStatus');
  try {
    const rows = await currentRowsForExport();
    await window.api.copyText(rowsToCsv(rows));
    status.className = 'status ok';
    status.textContent = `Copied ${rows.length} row(s) as CSV to clipboard.`;
  } catch (e) {
    status.className = 'status bad';
    status.textContent = 'Copy failed: ' + e.message;
  }
  setTimeout(() => (status.textContent = ''), 4000);
});

$('downloadBtn').addEventListener('click', async () => {
  const status = $('saveStatus');
  const rows = await currentRowsForExport();
  const r = await window.api.exportCsv(rows);
  if (r.ok) {
    status.className = 'status ok';
    status.textContent = `Saved CSV to ${r.filePath}`;
  } else if (!r.canceled) {
    status.className = 'status bad';
    status.textContent = 'Export failed.';
  }
  setTimeout(() => (status.textContent = ''), 5000);
});

// ------------------------------------------------------------- operator routing table

const KNOWN_OPERATORS = ['Jio', 'Airtel', 'idea', 'Bsnl'];

function operatorSelect(value) {
  const sel = document.createElement('select');
  sel.dataset.key = 'operator';
  const opts = [...KNOWN_OPERATORS];
  if (value && !opts.includes(value)) opts.unshift(value); // keep a custom value
  for (const o of opts) {
    const opt = document.createElement('option');
    opt.value = o; opt.textContent = o;
    if (o === value) opt.selected = true;
    sel.appendChild(opt);
  }
  return sel;
}

function opRow(row) {
  const tr = document.createElement('tr');
  const tdOp = document.createElement('td');
  tdOp.appendChild(operatorSelect(row.operator || ''));
  tr.appendChild(tdOp);

  for (const key of ['format', 'target_num']) {
    const td = document.createElement('td');
    const inp = document.createElement('input');
    inp.type = 'text';
    inp.value = row[key] || '';
    inp.dataset.key = key;
    if (key === 'format') inp.placeholder = '{num}  or  CEL {num}';
    if (key === 'target_num') inp.placeholder = 'service number';
    td.appendChild(inp);
    tr.appendChild(td);
  }

  const del = document.createElement('td');
  const b = document.createElement('button');
  b.className = 'del'; b.title = 'Remove operator'; b.textContent = '×';
  b.addEventListener('click', () => tr.remove());
  del.appendChild(b);
  tr.appendChild(del);
  return tr;
}

async function loadOperatorsGrid() {
  const rows = await window.api.loadOperators();
  const body = $('opGridBody');
  body.innerHTML = '';
  (rows.length ? rows : KNOWN_OPERATORS.map((o) => ({ operator: o, format: '{num}', target_num: '' })))
    .forEach((row) => body.appendChild(opRow(row)));
}

function opGridToRows() {
  const rows = [];
  for (const tr of $('opGridBody').querySelectorAll('tr')) {
    const row = {};
    const sel = tr.querySelector('select[data-key="operator"]');
    row.operator = sel ? sel.value : '';
    for (const inp of tr.querySelectorAll('input[data-key]')) row[inp.dataset.key] = inp.value.trim();
    if (row.operator) rows.push(row);
  }
  return rows;
}

$('opAddBtn').addEventListener('click', () => {
  $('opGridBody').appendChild(opRow({ operator: KNOWN_OPERATORS[0], format: '{num}', target_num: '' }));
});

$('opSaveBtn').addEventListener('click', async () => {
  const status = $('opStatus');
  const r = await window.api.saveOperators(opGridToRows());
  if (r.ok) {
    status.className = 'status ok';
    status.textContent = `Saved ${r.count} operator route(s).`;
  } else {
    status.className = 'status bad';
    status.textContent = 'Save failed.';
  }
  setTimeout(() => (status.textContent = ''), 3000);
});

// ------------------------------------------------------------- run / log

function appendLog(payload) {
  const log = $('log');
  const span = document.createElement('span');
  if (payload.label === 'err') span.className = 'err';
  else if (payload.label === 'ui') span.className = 'ui';
  span.textContent = payload.line + '\n';
  log.appendChild(span);
  log.scrollTop = log.scrollHeight;
}

function setRunning(on) {
  running = on;
  $('runState').textContent = on ? 'Running' : 'Stopped';
  $('runState').className = 'pill ' + (on ? 'running' : 'stopped');
  $('startBtn').disabled = on;
  $('stopBtn').disabled = !on;
}

$('startBtn').addEventListener('click', async () => {
  const p = connParams();
  if (p.mode === 'local' && !p.host) { $('connStatus').className = 'status bad'; $('connStatus').textContent = 'Set the phone IP first.'; return; }
  if (p.mode === 'cloud' && !p.user) { $('connStatus').className = 'status bad'; $('connStatus').textContent = 'Set the cloud username first.'; return; }
  $('log').textContent = '';
  const r = await window.api.startBackend(p);
  if (!r.ok) { appendLog({ label: 'err', line: r.error }); }
});

$('stopBtn').addEventListener('click', () => window.api.stopBackend());

window.api.onLog(appendLog);
window.api.onBackendState((s) => setRunning(s.running));

// ------------------------------------------------------------- WhatsApp intake

function waSetStatus(text, cls) {
  const s = $('waStatus');
  s.className = 'status ' + (cls || '');
  s.textContent = text;
}

async function refreshWaStatus() {
  const st = await window.api.waStatus();
  if (!st.available) {
    waSetStatus('whatsapp-web.js is not installed — run "npm install" in the electron folder.', 'bad');
    $('waStartBtn').disabled = true;
    return;
  }
  if (st.connected) {
    waSetStatus('Connected ✓', 'ok');
    $('waQrWrap').style.display = 'none';
    $('waStartBtn').disabled = true;
  } else if (st.qr) {
    waSetStatus('Scan the QR to link a WhatsApp number.', '');
    $('waQr').src = st.qr;
    $('waQrWrap').style.display = '';
    $('waStartBtn').disabled = true;
  } else if (st.status === 'starting') {
    waSetStatus('Starting WhatsApp…', '');
    $('waStartBtn').disabled = true;
  } else if (st.status === 'error') {
    waSetStatus('Error: ' + (st.error || 'unknown'), 'bad');
    $('waQrWrap').style.display = 'none';
    $('waStartBtn').disabled = false;
  } else if (st.status === 'disconnected') {
    waSetStatus('Disconnected — click Connect to re-link.', 'bad');
    $('waQrWrap').style.display = 'none';
    $('waStartBtn').disabled = false;
  } else {
    waSetStatus('Not connected.', '');
    $('waStartBtn').disabled = false;
  }
}

$('waStartBtn').addEventListener('click', async () => {
  waSetStatus('Starting WhatsApp…', '');
  $('waStartBtn').disabled = true;
  const r = await window.api.waStart();
  if (!r.ok) waSetStatus('Error: ' + r.error, 'bad');
  await refreshWaStatus();
});

function waSelectedMobiles() {
  return [...$('waGridBody').querySelectorAll('input.wa-check:checked')].map((c) => c.dataset.mobile);
}

async function loadWaPending() {
  const rows = await window.api.waPending();
  const body = $('waGridBody');
  body.innerHTML = '';
  if (!rows.length) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 5; td.className = 'muted'; td.textContent = 'No numbers waiting for review.';
    tr.appendChild(td); body.appendChild(tr);
    $('waCheckAll').checked = false;
    return;
  }
  for (const r of rows) {
    const tr = document.createElement('tr');
    const c = document.createElement('td');
    const cb = document.createElement('input');
    cb.type = 'checkbox'; cb.className = 'wa-check'; cb.dataset.mobile = r.mobile;
    c.appendChild(cb); tr.appendChild(c);
    for (const k of ['mobile', 'operator', 'from_wa', 'received_at']) {
      const td = document.createElement('td');
      td.textContent = k === 'operator' ? (r[k] || '(unknown)') : (r[k] || '');
      tr.appendChild(td);
    }
    body.appendChild(tr);
  }
}

$('waCheckAll').addEventListener('change', (e) => {
  for (const cb of $('waGridBody').querySelectorAll('input.wa-check')) cb.checked = e.target.checked;
});

$('waApproveBtn').addEventListener('click', async () => {
  const mob = waSelectedMobiles();
  const s = $('waListStatus');
  if (!mob.length) { s.className = 'status bad'; s.textContent = 'Select at least one number.'; return; }
  const r = await window.api.waApprove(mob);
  s.className = 'status ok';
  s.textContent = `Approved ${r.count} → added to the locate list in section 3.`;
  await loadWaPending();
  await loadGrid();
  setTimeout(() => (s.textContent = ''), 5000);
});

$('waRejectBtn').addEventListener('click', async () => {
  const mob = waSelectedMobiles();
  const s = $('waListStatus');
  if (!mob.length) { s.className = 'status bad'; s.textContent = 'Select at least one number.'; return; }
  await window.api.waReject(mob);
  s.className = 'status ok';
  s.textContent = `Rejected ${mob.length}.`;
  await loadWaPending();
  setTimeout(() => (s.textContent = ''), 4000);
});

$('waRefreshBtn').addEventListener('click', () => { loadWaPending(); refreshWaStatus(); });
window.api.onWaStatusChanged(() => refreshWaStatus());
window.api.onWaPendingChanged(() => loadWaPending());

// ------------------------------------------------------------- received SMS

const CLOUD_RX = {
  idle: 'Not receiving yet — click “Enable cloud receiving”.',
  tunneling: 'Opening secure tunnel…',
  registering: 'Registering webhook with the gateway…',
  listening: 'Receiving ✓ — new SMS appear below automatically.',
  error: 'Error',
};

function renderCloudReceiver(receiver) {
  // Show the cloud controls only in cloud mode (fetch result says cloud:true).
  $('cloudInboxRow').style.display = '';
  $('cloudInboxHint').style.display = '';
  const st = $('cloudInboxStatus');
  const r = receiver || { status: 'idle' };
  const busy = r.status === 'tunneling' || r.status === 'registering';
  $('cloudInboxBtn').disabled = busy || r.status === 'listening';
  $('cloudInboxBtn').textContent = r.status === 'listening' ? 'Receiving' : 'Enable cloud receiving';
  if (r.status === 'error') { st.className = 'status bad'; st.textContent = `Error: ${r.error || 'failed'}`; }
  else if (r.status === 'listening') { st.className = 'status ok'; st.textContent = CLOUD_RX.listening; }
  else { st.className = 'status'; st.textContent = CLOUD_RX[r.status] || ''; }
}

async function loadInbox() {
  const status = $('inboxStatus');
  const limit = $('inboxLimit').value;
  status.className = 'status';
  status.textContent = 'Loading…';
  const r = await window.api.inboxFetch({ limit });
  const body = $('inboxGridBody');
  body.innerHTML = '';
  if (r.cloud) renderCloudReceiver(r.receiver);
  else { $('cloudInboxRow').style.display = 'none'; $('cloudInboxHint').style.display = 'none'; }
  if (!r.ok) {
    status.className = 'status bad';
    status.textContent = `Could not read inbox: ${r.error}`;
    return;
  }
  const msgs = r.messages || [];
  if (!msgs.length) {
    status.className = 'status';
    status.textContent = r.cloud && (!r.receiver || r.receiver.status !== 'listening')
      ? 'No messages yet — enable cloud receiving above.'
      : 'No received messages yet.';
    return;
  }
  for (const m of msgs) {
    const tr = document.createElement('tr');
    const fromTd = document.createElement('td');
    fromTd.textContent = m.from || '(unknown)';
    const textTd = document.createElement('td');
    textTd.textContent = m.text || '';
    const atTd = document.createElement('td');
    atTd.className = 'small';
    atTd.textContent = m.at ? String(m.at).replace('T', ' ').replace(/\.\d+Z?$/, '') : '';
    tr.appendChild(fromTd); tr.appendChild(textTd); tr.appendChild(atTd);
    body.appendChild(tr);
  }
  status.className = 'status ok';
  status.textContent = `${msgs.length} message(s).`;
}

$('inboxRefreshBtn').addEventListener('click', loadInbox);
$('inboxLimit').addEventListener('change', loadInbox);
$('cloudInboxBtn').addEventListener('click', async () => {
  $('cloudInboxBtn').disabled = true;
  $('cloudInboxStatus').className = 'status';
  $('cloudInboxStatus').textContent = 'Starting…';
  await window.api.cloudInboxStart();
  await loadInbox();
});
window.api.onInboxChanged(() => loadInbox());

// ------------------------------------------------------------- init

(async function init() {
  await loadNetwork();
  await loadConn();
  await loadOperatorsGrid();
  await loadGrid();
  const st = await window.api.backendRunning();
  setRunning(st.running);
  await refreshWaStatus();
  await loadWaPending();
  await loadInbox();
  setInterval(refreshStatuses, 3000);
  setInterval(refreshWaStatus, 5000);
  setInterval(loadInbox, 10000);
})();
