'use strict';

const { app, BrowserWindow, ipcMain, dialog, net, clipboard, shell } = require('electron');
const { spawn, execFile } = require('child_process');
const http = require('http');
const os = require('os');
const fs = require('fs');
const path = require('path');
const Papa = require('papaparse');

// Where the Python backend + its data files (config.json, operators.csv,
// messages.csv, certs) live. In development that's one level up from this
// electron/ folder; in a packaged build they are shipped as extraResources and
// land in the install's writable resources/ folder (process.resourcesPath).
const PROJECT_DIR = app.isPackaged
  ? process.resourcesPath
  : path.resolve(__dirname, '..');
const CONFIG_PATH = path.join(PROJECT_DIR, 'config.json');

const CSV_HEADERS = [
  'mobile', 'operator', 'target_num', 'message', 'status', 'sent_at',
  'reply', 'reply_at', 'lat', 'long', 'maps_link',
  'request_id', 'requester_mobile', 'assignment_code',
];
const EDITABLE = ['mobile'];
// Columns the UI owns and writes back on Save (the rest — target_num/message/
// status/replies/location — are written by the Python backend and preserved
// from disk). The user supplies the mobile; the UI can pre-fetch its operator.
const UI_COLUMNS = ['mobile', 'operator'];

let mainWindow = null;
let backend = null; // the spawned python child process

// ---------------------------------------------------------------- helpers

function readConfig() {
  if (!fs.existsSync(CONFIG_PATH)) {
    throw new Error('config.json is missing. Copy config.example.json to config.json and configure the Android gateway.');
  }
  let cfg;
  try {
    cfg = JSON.parse(fs.readFileSync(CONFIG_PATH, 'utf8'));
  } catch (e) {
    throw new Error(`Could not parse config.json: ${e.message}`);
  }
  if (!cfg || typeof cfg !== 'object' || Array.isArray(cfg)
      || !cfg.gateway || typeof cfg.gateway !== 'object' || Array.isArray(cfg.gateway)) {
    throw new Error('config.json must contain a gateway object.');
  }
  return cfg;
}

function writeConfig(cfg) {
  const tmp = CONFIG_PATH + '.tmp';
  fs.writeFileSync(tmp, JSON.stringify(cfg, null, 2) + '\n', 'utf8');
  fs.renameSync(tmp, CONFIG_PATH);
}

async function withSharedFileLock(targetPath, callback, timeoutMs = 20000) {
  // Same lock-file protocol as sms_tool.py. This prevents the desktop grid and
  // the Python worker from colliding while they update messages.csv.
  const lockPath = `${targetPath}.lock`;
  const token = `${process.pid}:${Date.now()}:${Math.random().toString(16).slice(2)}`;
  const started = Date.now();
  let fd = null;

  while (fd === null) {
    try {
      fd = fs.openSync(lockPath, 'wx', 0o600);
      fs.writeFileSync(fd, JSON.stringify({ pid: process.pid, token, created: Date.now() }), 'utf8');
      fs.fsyncSync(fd);
    } catch (e) {
      if (fd !== null) {
        try { fs.closeSync(fd); } catch {}
        fd = null;
      }
      if (e.code !== 'EEXIST') throw e;

      try {
        const state = JSON.parse(fs.readFileSync(lockPath, 'utf8'));
        const pid = Number(state.pid);
        let ownerAlive = false;
        if (Number.isInteger(pid) && pid > 0) {
          try { process.kill(pid, 0); ownerAlive = true; }
          catch (probeError) { ownerAlive = probeError.code === 'EPERM'; }
        }
        if (!ownerAlive) {
          try { fs.unlinkSync(lockPath); } catch (unlinkError) { if (unlinkError.code !== 'ENOENT') throw unlinkError; }
          continue;
        }
      } catch (readError) {
        if (readError.code === 'ENOENT') continue;
        try {
          const age = Date.now() - fs.statSync(lockPath).mtimeMs;
          if (age > 300000) { fs.unlinkSync(lockPath); continue; }
        } catch (statError) { if (statError.code === 'ENOENT') continue; }
      }

      if (Date.now() - started >= timeoutMs) {
        throw new Error(`Timed out waiting for ${path.basename(targetPath)} to finish saving in the other application.`);
      }
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
  }

  try {
    return await callback();
  } finally {
    try { fs.closeSync(fd); } catch {}
    try {
      const state = JSON.parse(fs.readFileSync(lockPath, 'utf8'));
      if (state.token === token) fs.unlinkSync(lockPath);
    } catch {}
  }
}

function dataPath(cfg) {
  return path.join(PROJECT_DIR, cfg.file_path || cfg.xlsx_path || 'messages.csv');
}

function assertCsvDataPath(cfg) {
  const file = dataPath(cfg);
  if (path.extname(file).toLowerCase() !== '.csv') {
    throw new Error('The Electron grid currently edits CSV files only. The Python command-line backend supports XLSX. Set file_path to messages.csv before using the desktop grid; the XLSX file was not changed.');
  }
  return file;
}

function send(channel, payload) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send(channel, payload);
  }
}

// Probe host:port for the SMS Gateway specifically. Its /health endpoint
// answers 200 (open) or 401 (auth required); other devices on 8080 return 404
// or something else, so we reject those to avoid false positives.
function probe(host, port, timeoutMs) {
  return new Promise((resolve) => {
    const req = http.get({ host, port, path: '/health', timeout: timeoutMs }, (res) => {
      const isGateway = res.statusCode === 200 || res.statusCode === 401;
      res.destroy();
      resolve(isGateway);
    });
    req.on('timeout', () => { req.destroy(); resolve(false); });
    req.on('error', () => resolve(false));
  });
}

// GET /health with Basic auth; returns the parsed JSON or throws.
function httpGetJson(host, port, pathname, user, password, timeoutMs) {
  return new Promise((resolve, reject) => {
    const auth = 'Basic ' + Buffer.from(`${user}:${password}`).toString('base64');
    const req = http.get(
      { host, port, path: pathname, timeout: timeoutMs, headers: { Authorization: auth } },
      (res) => {
        let body = '';
        res.on('data', (c) => (body += c));
        res.on('end', () => {
          if (res.statusCode === 401) return reject(new Error('Wrong password (401)'));
          if (res.statusCode >= 400) return reject(new Error(`HTTP ${res.statusCode}`));
          try { resolve(JSON.parse(body)); }
          catch { reject(new Error('Bad response from gateway')); }
        });
      }
    );
    req.on('timeout', () => { req.destroy(); reject(new Error('Timed out — phone unreachable')); });
    req.on('error', (e) => reject(e));
  });
}

function execFileAsync(cmd, args) {
  return new Promise((resolve) => {
    execFile(cmd, args, { windowsHide: true, timeout: 8000 }, (err, stdout) => {
      resolve(err ? '' : String(stdout));
    });
  });
}

function isPrivateIPv4(address) {
  const octets = String(address || '').split('.').map(Number);
  if (octets.length !== 4 || octets.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) return false;
  return octets[0] === 10
    || (octets[0] === 172 && octets[1] >= 16 && octets[1] <= 31)
    || (octets[0] === 192 && octets[1] === 168);
}

// ---------------------------------------------------------------- IPC: network

ipcMain.handle('get-network-info', async () => {
  // PC LAN IPv4 (first non-internal private address)
  let pcIp = '';
  for (const addrs of Object.values(os.networkInterfaces())) {
    for (const a of addrs || []) {
      if (a.family === 'IPv4' && !a.internal && isPrivateIPv4(a.address) && !pcIp) {
        pcIp = a.address;
      }
    }
  }
  const subnet = pcIp ? pcIp.split('.').slice(0, 3).join('.') : '';

  // Router (default gateway) from ipconfig
  let routerIp = '';
  const ipcfg = await execFileAsync('ipconfig', []);
  const gw = ipcfg.split(/\r?\n/).find((l) => /Default Gateway/i.test(l) && /\d+\.\d+\.\d+\.\d+/.test(l));
  if (gw) routerIp = (gw.match(/(\d+\.\d+\.\d+\.\d+)/) || [])[1] || '';

  // Wi-Fi SSID (empty when the PC is on Ethernet)
  let ssid = '';
  const wlan = await execFileAsync('netsh', ['wlan', 'show', 'interfaces']);
  const m = wlan.split(/\r?\n/).find((l) => /^\s*SSID\s*:/i.test(l));
  if (m) ssid = m.split(':').slice(1).join(':').trim();

  return { pcIp, subnet, routerIp, ssid };
});

ipcMain.handle('scan-gateway', async (_e, { subnet, port }) => {
  if (!subnet) return { found: null };
  const found = [];
  const CONCURRENCY = 32;
  const ips = Array.from({ length: 254 }, (_, i) => `${subnet}.${i + 1}`);
  for (let i = 0; i < ips.length; i += CONCURRENCY) {
    const batch = ips.slice(i, i + CONCURRENCY);
    const results = await Promise.all(batch.map((ip) => probe(ip, port, 1500).then((ok) => (ok ? ip : null))));
    for (const ip of results) if (ip) found.push(ip);
    if (found.length) break; // first responders are enough
  }
  return { found: found[0] || null, all: found };
});

ipcMain.handle('test-connection', async (_e, { host, port, user, password }) => {
  try {
    const h = await httpGetJson(host, port, '/health', user, password, 8000);
    const checks = h.checks || {};
    const val = (k) => (checks[k] ? checks[k].observedValue : undefined);
    const healthStatus = String(h.status || 'unknown').toLowerCase();
    if (healthStatus === 'fail') {
      return { ok: false, error: 'Gateway responded, but its health status is FAIL.', status: h.status, version: h.version };
    }
    return {
      ok: true,
      status: h.status,
      warning: healthStatus === 'warn',
      battery: val('battery:level'),
      charging: val('battery:charging') === 1,
      connection: val('connection:status') === 1,
      version: h.version,
    };
  } catch (e) {
    return { ok: false, error: e.message };
  }
});

// ---------------------------------------------------------------- IPC: config

ipcMain.handle('load-config', async () => {
  const cfg = readConfig();
  return {
    host: cfg.gateway.host,
    port: cfg.gateway.port,
    username: cfg.gateway.username,
    password: cfg.gateway.password,
  };
});

ipcMain.handle('save-config', async (_e, { host, password }) => {
  const cfg = readConfig(); // preserve every key the UI does not edit
  if (host !== undefined) cfg.gateway.host = String(host).trim();
  if (password !== undefined) cfg.gateway.password = String(password);
  writeConfig(cfg);
  return { ok: true };
});

// ---------------------------------------------------------------- IPC: csv

function parseCsv(text) {
  const out = Papa.parse(text.replace(/^﻿/, ''), { skipEmptyLines: true });
  const data = out.data;
  if (!data.length) return [];
  const header = data[0].map((h) => String(h).trim().toLowerCase());
  return data.slice(1).map((raw) => {
    const row = {};
    CSV_HEADERS.forEach((h) => {
      const idx = header.indexOf(h);
      row[h] = idx >= 0 && raw[idx] != null ? String(raw[idx]) : '';
    });
    return row;
  });
}

function readCsvRows(cfg) {
  const p = assertCsvDataPath(cfg);
  if (!fs.existsSync(p)) return [];
  return parseCsv(fs.readFileSync(p, 'utf8'));
}

function writeCsvRows(cfg, rows) {
  const p = assertCsvDataPath(cfg);
  const body = Papa.unparse(
    { fields: CSV_HEADERS, data: rows.map((r) => CSV_HEADERS.map((h) => r[h] || '')) },
    { newline: '\r\n' }
  );
  const tmp = `${p}.tmp.${process.pid}.${Date.now()}`;
  fs.writeFileSync(tmp, '﻿' + body, 'utf8'); // BOM so Excel opens it cleanly
  fs.renameSync(tmp, p);
}

ipcMain.handle('load-csv', async () => readCsvRows(readConfig()));

// Clear the result columns of the given row indices so the backend re-sends
// them (mobile + operator are kept; the user may have just corrected operator).
ipcMain.handle('reset-rows', async (_e, indices) => {
  const cfg = readConfig();
  const p = assertCsvDataPath(cfg);
  return withSharedFileLock(p, () => {
    const disk = readCsvRows(cfg);
    const set = new Set((Array.isArray(indices) ? indices : []).filter((i) => Number.isInteger(i) && i >= 0));
    const wipe = ['target_num', 'message', 'status', 'sent_at',
      'reply', 'reply_at', 'lat', 'long', 'maps_link', 'request_id', 'requester_mobile', 'assignment_code'];
    disk.forEach((r, i) => { if (set.has(i)) wipe.forEach((k) => (r[k] = '')); });
    writeCsvRows(cfg, disk);
    return { ok: true, count: set.size };
  });
});

// ---------------------------------------------------------------- IPC: operators table

const OPERATORS_PATH = path.join(PROJECT_DIR, 'operators.csv');
const OPERATOR_FIELDS = ['operator', 'format', 'target_num'];

function readOperators() {
  if (!fs.existsSync(OPERATORS_PATH)) return [];
  const out = Papa.parse(fs.readFileSync(OPERATORS_PATH, 'utf8').replace(/^﻿/, ''), { skipEmptyLines: true });
  const data = out.data;
  if (!data.length) return [];
  const header = data[0].map((h) => String(h).trim().toLowerCase());
  return data.slice(1).map((raw) => {
    const row = {};
    OPERATOR_FIELDS.forEach((h) => {
      const idx = header.indexOf(h);
      row[h] = idx >= 0 && raw[idx] != null ? String(raw[idx]) : '';
    });
    return row;
  }).filter((r) => r.operator.trim());
}

ipcMain.handle('load-operators', async () => readOperators());

ipcMain.handle('save-operators', async (_e, rows) => {
  const clean = (rows || [])
    .map((r) => ({
      operator: String(r.operator || '').trim(),
      format: String(r.format || '{num}').trim() || '{num}',
      target_num: String(r.target_num || '').replace(/\D/g, ''),
    }))
    .filter((r) => r.operator);
  const body = Papa.unparse(
    { fields: OPERATOR_FIELDS, data: clean.map((r) => OPERATOR_FIELDS.map((h) => r[h])) },
    { newline: '\r\n' }
  );
  const tmp = OPERATORS_PATH + '.tmp';
  fs.writeFileSync(tmp, body + '\r\n', 'utf8');
  fs.renameSync(tmp, OPERATORS_PATH);
  return { ok: true, count: clean.length };
});

// Last 10 digits of a number — the identity we compare rows by.
function last10(v) {
  return String(v || '').replace(/\D/g, '').slice(-10);
}

// Decide whether the backend-written columns on disk row `base` actually belong
// to the grid row now showing `mobile`. The merge below is positional, so when
// a row's mobile is edited/reordered the disk slot can hold ANOTHER number's
// sent/replied data — inheriting it produces a row stamped "sent" that was
// never sent for this number. So we only inherit when:
//   (a) the disk slot is the same number, AND
//   (b) if it was already processed, the request the backend built (`message`)
//       ends with this number — otherwise the slot is internally inconsistent
//       (a stale merge) and must be reset so the backend re-sends it.
function diskColumnsMatch(base, mobile) {
  const m = last10(mobile);
  if (!m || last10(base.mobile) !== m) return false;
  if (base.status && base.message && !last10(base.message).endsWith(m)) return false;
  return true;
}

// Merge: editable columns come from the grid, tool-written columns come from
// disk (so replies captured by the backend are never clobbered) — but only when
// the disk slot is still the same number (see diskColumnsMatch). Rows beyond
// what's on disk, or whose number changed, start fresh so the backend sends them.
ipcMain.handle('save-csv', async (_e, gridRows) => {
  const cfg = readConfig();
  const p = assertCsvDataPath(cfg);
  if (!Array.isArray(gridRows)) throw new Error('Invalid grid data: expected an array of rows.');
  return withSharedFileLock(p, () => {
    // Read, merge and write under one shared lock, so a concurrent Python save
    // cannot be lost between reading the backend-owned status/reply columns
    // and writing the user's edited mobile/operator fields.
    const disk = readCsvRows(cfg);
    const merged = gridRows.map((g, i) => {
      const base = disk[i] || {};
      const keep = diskColumnsMatch(base, g.mobile);
      const row = {};
      CSV_HEADERS.forEach((h) => {
        row[h] = UI_COLUMNS.includes(h) ? (g[h] || '') : (keep ? (base[h] || '') : '');
      });
      return row;
    });
    writeCsvRows(cfg, merged);
    return { ok: true, count: merged.length };
  });
});

// ---------------------------------------------------------------- IPC: operator lookup

// Normalise a number to E.164. Bare 10-digit numbers are assumed Indian (+91).
function toE164(raw) {
  const digits = String(raw || '').replace(/\D/g, '');
  if (!digits) return '';
  if (String(raw).trim().startsWith('+')) return '+' + digits;
  if (digits.length === 10) return '+91' + digits;
  if (digits.startsWith('91') && digits.length === 12) return '+' + digits;
  return '+' + digits;
}

// Query recharge.com's MNP-aware HLR lookup for the current operator of a number.
// Uses Electron's net module (Chromium stack) so it honours the system/corporate
// certificate store — same path the browser uses. Returns the brand name or null.
function lookupOperator(rawNumber) {
  return new Promise((resolve) => {
    const phone = toE164(rawNumber);
    if (!phone) return resolve({ operator: null, error: 'empty' });

    const body = JSON.stringify({
      query:
        'query op($phoneNumber:String!,$localeSlug:LocaleSlug!){' +
        'productByAttributes(phoneNumber:$phoneNumber,localeSlug:$localeSlug){id brandName slug}}',
      variables: { phoneNumber: phone, localeSlug: 'en' },
    });

    let settled = false;
    const done = (r) => { if (!settled) { settled = true; resolve(r); } };

    const request = net.request({ method: 'POST', url: 'https://www.recharge.com/v2/graphql' });
    request.setHeader('Content-Type', 'application/json');
    request.setHeader('recharge-label', 'recharge.com');
    request.setHeader('Origin', 'https://www.recharge.com');
    request.setHeader('User-Agent', 'Mozilla/5.0');

    const timer = setTimeout(() => { try { request.abort(); } catch {} done({ operator: null, error: 'timeout' }); }, 20000);

    request.on('response', (response) => {
      let data = '';
      response.on('data', (c) => (data += c));
      response.on('end', () => {
        clearTimeout(timer);
        try {
          const json = JSON.parse(data);
          if (json.errors) return done({ operator: null, error: json.errors[0].message });
          const p = json.data && json.data.productByAttributes;
          if (!p) return done({ operator: null, error: 'not found' });
          done({ operator: p.brandName, slug: p.slug, error: null });
        } catch (e) {
          done({ operator: null, error: 'bad response' });
        }
      });
    });
    request.on('error', (e) => { clearTimeout(timer); done({ operator: null, error: e.message }); });
    request.write(body);
    request.end();
  });
}

ipcMain.handle('lookup-operator', async (_e, number) => lookupOperator(number));

// ---------------------------------------------------------------- IPC: export csv

ipcMain.handle('export-csv', async (_e, rows) => {
  const body = Papa.unparse(
    { fields: CSV_HEADERS, data: (rows || []).map((r) => CSV_HEADERS.map((h) => r[h] || '')) },
    { newline: '\r\n' }
  );
  const { canceled, filePath } = await dialog.showSaveDialog(mainWindow, {
    title: 'Export messages as CSV',
    defaultPath: 'messages_export.csv',
    filters: [{ name: 'CSV', extensions: ['csv'] }],
  });
  if (canceled || !filePath) return { ok: false, canceled: true };
  fs.writeFileSync(filePath, '﻿' + body, 'utf8'); // BOM for Excel
  return { ok: true, filePath };
});

ipcMain.handle('copy-text', async (_e, text) => {
  clipboard.writeText(String(text || ''));
  return { ok: true };
});

ipcMain.handle('open-external', async (_e, url) => {
  if (/^https?:\/\//i.test(String(url || ''))) shell.openExternal(url);
  return { ok: true };
});

ipcMain.handle('open-workflow-dashboard', async () => {
  const cfg = readConfig();
  const wf = cfg.workflow || {};
  const host = wf.host || '127.0.0.1';
  const port = Number(wf.port || 8787);
  if (!['127.0.0.1', 'localhost', '::1'].includes(host)) throw new Error('Dashboard must use a loopback host.');
  if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error('Invalid dashboard port in config.json.');
  await shell.openExternal(`http://${host}:${port}/`);
  return { ok: true };
});

// ---------------------------------------------------------------- IPC: backend

function pipeLines(stream, label) {
  let buf = '';
  stream.on('data', (chunk) => {
    buf += chunk.toString();
    const lines = buf.split(/\r?\n/);
    buf = lines.pop();
    for (const line of lines) if (line.trim()) send('backend-log', { label, line });
  });
}

ipcMain.handle('start-backend', async (_e, { host, password }) => {
  if (backend) return { ok: false, error: 'Backend is already running.' };
  if (!String(host || '').trim()) return { ok: false, error: 'Enter the Android phone IP address first.' };
  if (!String(password || '')) return { ok: false, error: 'Enter the Local Server password from the Android app.' };

  let cfg;
  try {
    cfg = readConfig();
    cfg.gateway.host = String(host).trim();
    cfg.gateway.password = String(password);
    writeConfig(cfg);
  } catch (e) {
    return { ok: false, error: `Could not save configuration: ${e.message}` };
  }

  if (cfg.use_webhook) {
    const certOk = fs.existsSync(path.join(PROJECT_DIR, cfg.webhook?.certfile || 'server.crt'))
      && fs.existsSync(path.join(PROJECT_DIR, cfg.webhook?.keyfile || 'server.key'));
    if (!certOk) send('backend-log', { label: 'ui', line: 'Webhook is enabled but TLS files are missing. Inbox polling will continue; run setup_webhook.py only if you need webhook delivery.' });
  }

  let child;
  try {
    child = spawn(process.env.PYTHON || 'python', ['sms_tool.py'], { cwd: PROJECT_DIR, windowsHide: true });
    backend = child;
    await new Promise((resolve, reject) => {
      const onSpawn = () => { child.removeListener('error', onError); resolve(); };
      const onError = (err) => { child.removeListener('spawn', onSpawn); reject(err); };
      child.once('spawn', onSpawn);
      child.once('error', onError);
    });
  } catch (e) {
    if (backend === child) backend = null;
    send('backend-state', { running: false });
    return { ok: false, error: `Could not start Python backend: ${e.message}` };
  }

  if (child.stdout) pipeLines(child.stdout, 'out');
  if (child.stderr) pipeLines(child.stderr, 'err');
  child.on('error', (e) => {
    send('backend-log', { label: 'err', line: `Python backend error: ${e.message}` });
  });
  child.on('exit', (code, signal) => {
    send('backend-log', { label: 'ui', line: `Backend stopped (exit ${code}${signal ? `, signal ${signal}` : ''}).` });
    if (backend === child) backend = null;
    send('backend-state', { running: false });
  });

  send('backend-state', { running: true });
  return { ok: true };
});

ipcMain.handle('stop-backend', async () => {
  if (!backend) return { ok: true };
  backend.kill();
  return { ok: true };
});

ipcMain.handle('backend-running', async () => ({ running: !!backend }));

// ---------------------------------------------------------------- window

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1100,
    height: 780,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  mainWindow.setMenuBarVisibility(false);
  mainWindow.loadFile(path.join(__dirname, 'renderer', 'index.html'));
}

app.whenReady().then(createWindow);

app.on('window-all-closed', () => {
  if (backend) backend.kill();
  if (process.platform !== 'darwin') app.quit();
});

app.on('before-quit', () => {
  if (backend) backend.kill();
});
