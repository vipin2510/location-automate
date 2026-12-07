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
  $('host').value = cfg.host || '';
  $('password').value = cfg.password || '';
}

$('dashboardBtn').addEventListener('click', async () => {
  try {
    await window.api.openWorkflowDashboard();
    appendLog({ label: 'ui', line: 'Opened operator dashboard. If this is the first run, create an admin account with workflow_admin.py.' });
  } catch (e) {
    appendLog({ label: 'err', line: `Could not open operator dashboard: ${e.message}` });
  }
});

$('scanBtn').addEventListener('click', async () => {
  const status = $('connStatus');
  if (!subnet) { status.className = 'status bad'; status.textContent = 'No local network detected.'; return; }
  status.className = 'status'; status.textContent = `Scanning ${subnet}.1–254 for the phone…`;
  $('scanBtn').disabled = true;
  try {
    const res = await window.api.scanGateway({ subnet, port });
    if (res.found) {
      $('host').value = res.found;
      status.className = 'status ok';
      status.textContent = `Found a device at ${res.found}. Enter the password and Test.`;
    } else {
      status.className = 'status bad';
      status.textContent = `No device found on port ${port}. Is Local Server Online and on this Wi-Fi?`;
    }
  } catch (e) {
    status.className = 'status bad';
    status.textContent = `Gateway scan failed: ${e.message}`;
  } finally {
    $('scanBtn').disabled = false;
  }
});

$('testBtn').addEventListener('click', async () => {
  const status = $('connStatus');
  const host = $('host').value.trim();
  const password = $('password').value;
  if (!host) { status.className = 'status bad'; status.textContent = 'Enter the phone IP first.'; return; }
  status.className = 'status'; status.textContent = 'Testing…';
  try {
    const r = await window.api.testConnection({ host, port, user: username, password });
    if (r.ok) {
      await window.api.saveConfig({ host, password });
      status.className = r.warning ? 'status' : 'status ok';
      const chg = r.charging ? ', charging' : '';
      status.textContent = `Connected ✓  gateway health ${r.status || 'unknown'}, battery ${r.battery ?? 'unknown'}%${chg}, internet ${r.connection ? 'up' : 'down'} (app v${r.version || 'unknown'}). Settings saved.`;
    } else {
      status.className = 'status bad';
      status.textContent = `Failed: ${r.error}`;
    }
  } catch (e) {
    status.className = 'status bad';
    status.textContent = `Connection test failed: ${e.message}`;
  }
});

// ------------------------------------------------------------- numbers grid

function escapeHtml(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

function statusBadge(s) {
  const v = String(s || '').toLowerCase();
  let cls = 'pending', text = s || 'pending';
  if (v.startsWith('replied')) cls = 'replied';
  else if (v.startsWith('sent') || v.startsWith('sending')) cls = 'sent';
  else if (v.startsWith('error') || v.startsWith('unknown') || v.startsWith('no route') || v.startsWith('operator unknown')) cls = 'error';
  return `<span class="badge ${cls}">${escapeHtml(text)}</span>`;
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
  const workflowManaged = Boolean(row.request_id);
  if (!pending) tr.classList.add('sent');

  // mobile — editable while the row is still pending, otherwise locked
  const mobileTd = document.createElement('td');
  if (pending && !workflowManaged) {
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
  if (!replied && !workflowManaged) {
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
  if (workflowManaged) {
    const tag = document.createElement('span');
    tag.className = 'badge sent'; tag.textContent = 'workflow';
    tag.title = 'Managed from the operator dashboard';
    act.appendChild(tag);
  } else if (pending) {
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
  const rowStatus = tr.querySelector('td[data-key="status"]')?.textContent || '';
  if (!window.confirm(`The previous SMS may already have been accepted. Check the phone gateway before retrying. Resend row ${idx + 2}?`)) return;
  const status = $('saveStatus');
  try {
    const saved = await window.api.saveCsv(gridToRows()); // persist any operator change first
    if (!saved.ok) throw new Error(saved.error || 'Could not save the row before retrying.');
    const r = await window.api.resetRows([idx]);
    await loadGrid();
    status.className = r.ok ? 'status ok' : 'status bad';
    status.textContent = r.ok
      ? 'Row queued to resend — it goes out on the next pass while running.'
      : 'Resend failed.';
  } catch (e) {
    status.className = 'status bad';
    status.textContent = `Resend failed: ${e.message}`;
  }
  setTimeout(() => (status.textContent = ''), 5000);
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
  try {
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
  } catch (e) {
    $('saveStatus').className = 'status bad';
    $('saveStatus').textContent = `Refresh failed: ${e.message}`;
  }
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
  try {
    const rows = gridToRows();
    const r = await window.api.saveCsv(rows);
    if (!r.ok) throw new Error(r.error || 'Save failed.');
    status.className = 'status ok';
    status.textContent = `Saved ${r.count} row(s).`;
    dirtyRows.clear();
    setTimeout(() => (status.textContent = ''), 3000);
  } catch (e) {
    status.className = 'status bad';
    status.textContent = `Save failed: ${e.message}`;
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
  try {
    for (const tr of trs) {
      const num = cellValue(tr, 'mobile');
      const opSel = tr.querySelector('select[data-key="operator"]');
      const opTd = tr.querySelector('td.readonly[data-key="operator"]');
      if (!opSel && !opTd) continue;
      const current = opSel ? opSel.value.trim() : opTd.textContent.trim();
      if (!num) { if (opSel) setSelectValue(opSel, ''); else opTd.textContent = ''; continue; }
      if (current) continue;
      status.className = 'status';
      status.textContent = `Looking up operators… (${done + 1})`;
      const r = await window.api.lookupOperator(num);
      const val = r.operator || '';
      if (opSel) setSelectValue(opSel, val);
      else opTd.textContent = val || `? (${r.error || 'unknown'})`;
      done++;
      await new Promise((res) => setTimeout(res, 300));
    }
    const saved = await window.api.saveCsv(gridToRows());
    if (!saved.ok) throw new Error(saved.error || 'Could not save operator results.');
    status.className = 'status ok';
    status.textContent = `Fetched operators for ${done} number(s) and saved.`;
  } catch (e) {
    status.className = 'status bad';
    status.textContent = `Operator lookup failed: ${e.message}`;
  } finally {
    btn.disabled = false;
  }
  setTimeout(() => (status.textContent = ''), 5000);
});

const CSV_HEADERS = ['mobile', 'operator', 'target_num', 'message', 'status', 'sent_at',
  'reply', 'reply_at', 'lat', 'long', 'maps_link', 'request_id', 'requester_mobile', 'assignment_code'];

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
  try {
    const rows = await currentRowsForExport();
    const r = await window.api.exportCsv(rows);
    if (r.ok) {
      status.className = 'status ok';
      status.textContent = `Saved CSV to ${r.filePath}`;
    } else if (!r.canceled) {
      status.className = 'status bad';
      status.textContent = 'Export failed.';
    }
  } catch (e) {
    status.className = 'status bad';
    status.textContent = `Export failed: ${e.message}`;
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
  try {
    const r = await window.api.saveOperators(opGridToRows());
    if (!r.ok) throw new Error(r.error || 'Save failed.');
    status.className = 'status ok';
    status.textContent = `Saved ${r.count} operator route(s).`;
  } catch (e) {
    status.className = 'status bad';
    status.textContent = `Operator save failed: ${e.message}`;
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
  const host = $('host').value.trim();
  const password = $('password').value;
  if (!host) { $('connStatus').className = 'status bad'; $('connStatus').textContent = 'Set the phone IP first.'; return; }
  $('log').textContent = '';
  try {
    const r = await window.api.startBackend({ host, password });
    if (!r.ok) {
      appendLog({ label: 'err', line: r.error });
      $('connStatus').className = 'status bad';
      $('connStatus').textContent = r.error;
    }
  } catch (e) {
    appendLog({ label: 'err', line: e.message });
  }
});

$('stopBtn').addEventListener('click', async () => {
  try {
    await window.api.stopBackend();
  } catch (e) {
    appendLog({ label: 'err', line: `Could not stop backend: ${e.message}` });
  }
});

window.api.onLog(appendLog);
window.api.onBackendState((s) => setRunning(s.running));

// ------------------------------------------------------------- init

(async function init() {
  try {
    await loadNetwork();
    await loadConn();
    await loadOperatorsGrid();
    await loadGrid();
    const st = await window.api.backendRunning();
    setRunning(st.running);
    setInterval(() => { refreshStatuses(); }, 3000);
  } catch (e) {
    $('connStatus').className = 'status bad';
    $('connStatus').textContent = `Application setup error: ${e.message}`;
    appendLog({ label: 'err', line: `Application setup error: ${e.message}` });
  }
})();
