'use strict';

const { app, BrowserWindow, ipcMain, dialog, net, clipboard, shell } = require('electron');
const { spawn, execFile } = require('child_process');
const http = require('http');
const https = require('https');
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
  return JSON.parse(fs.readFileSync(CONFIG_PATH, 'utf8'));
}

function dataPath(cfg) {
  return path.join(PROJECT_DIR, cfg.file_path || cfg.xlsx_path || 'messages.csv');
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

// GET a full https URL with Basic auth. Resolves { status, json } instead of
// throwing on HTTP errors, so the cloud test can tell "wrong password" (401)
// apart from "endpoint shape differs" (e.g. 404) — both mean we reached it.
function httpsGet(baseUrl, pathname, user, password, timeoutMs) {
  return new Promise((resolve, reject) => {
    let u;
    try { u = new URL(baseUrl.replace(/\/$/, '') + pathname); }
    catch { return reject(new Error('Invalid cloud URL')); }
    const auth = 'Basic ' + Buffer.from(`${user}:${password}`).toString('base64');
    const req = https.request(
      { hostname: u.hostname, port: u.port || 443, path: u.pathname + u.search,
        method: 'GET', timeout: timeoutMs, headers: { Authorization: auth, Accept: 'application/json' } },
      (res) => {
        let body = '';
        res.on('data', (c) => (body += c));
        res.on('end', () => {
          let json = null;
          try { json = JSON.parse(body); } catch {}
          resolve({ status: res.statusCode, json });
        });
      }
    );
    req.on('timeout', () => { req.destroy(); reject(new Error('Timed out — cloud unreachable')); });
    req.on('error', (e) => reject(e));
    req.end();
  });
}

// Generic HTTPS JSON call with Basic auth (GET/POST/DELETE). Resolves
// { status, json, text } without throwing on HTTP errors, so callers can act
// on the status. Used to manage webhooks on the cloud gateway.
function httpsJson(method, baseUrl, pathname, user, password, bodyObj, timeoutMs) {
  return new Promise((resolve, reject) => {
    let u;
    try { u = new URL(baseUrl.replace(/\/$/, '') + pathname); }
    catch { return reject(new Error('Invalid cloud URL')); }
    const auth = 'Basic ' + Buffer.from(`${user}:${password}`).toString('base64');
    const data = bodyObj != null ? JSON.stringify(bodyObj) : null;
    const headers = { Authorization: auth, Accept: 'application/json' };
    if (data) { headers['Content-Type'] = 'application/json'; headers['Content-Length'] = Buffer.byteLength(data); }
    const req = https.request(
      { hostname: u.hostname, port: u.port || 443, path: u.pathname + u.search, method, timeout: timeoutMs, headers },
      (res) => {
        let body = '';
        res.on('data', (c) => (body += c));
        res.on('end', () => { let json = null; try { json = JSON.parse(body); } catch {} resolve({ status: res.statusCode, json, text: body }); });
      }
    );
    req.on('timeout', () => { req.destroy(); reject(new Error('Timed out — cloud unreachable')); });
    req.on('error', (e) => reject(e));
    if (data) req.write(data);
    req.end();
  });
}

// Correct a cloud base URL the user typed. The hosted SMS-Gate cloud always
// lives at https://api.sms-gate.app/3rdparty/v1 on the default TLS port (443).
// The app's screen can read like "api.sms-gate.app:433" — a mistyped 443 that
// points at a dead port and only ever times out — so for that known host we
// drop any port, force https, and ensure the /3rdparty/v1 path. Other hosts
// (self-hosted / private servers) are left as the user entered them.
const CLOUD_DEFAULT = 'https://api.sms-gate.app/3rdparty/v1';
function normalizeCloudUrl(raw) {
  const s = String(raw || '').trim();
  if (!s) return CLOUD_DEFAULT;
  let u;
  try { u = new URL(/^https?:\/\//i.test(s) ? s : 'https://' + s); }
  catch { return CLOUD_DEFAULT; }
  if (u.hostname === 'api.sms-gate.app') return CLOUD_DEFAULT;
  return s.replace(/\/+$/, '');
}

function execFileAsync(cmd, args) {
  return new Promise((resolve) => {
    execFile(cmd, args, { windowsHide: true, timeout: 8000 }, (err, stdout) => {
      resolve(err ? '' : String(stdout));
    });
  });
}

// ---------------------------------------------------------------- IPC: network

ipcMain.handle('get-network-info', async () => {
  // PC LAN IPv4 (first non-internal private address)
  let pcIp = '';
  for (const addrs of Object.values(os.networkInterfaces())) {
    for (const a of addrs || []) {
      if (a.family === 'IPv4' && !a.internal && a.address.startsWith('192.168.')) {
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

function healthFields(h) {
  const checks = (h && h.checks) || {};
  const val = (k) => (checks[k] ? checks[k].observedValue : undefined);
  return {
    status: h && h.status,
    battery: val('battery:level'),
    charging: val('battery:charging') === 1,
    connection: val('connection:status') === 1,
    version: h && h.version,
  };
}

ipcMain.handle('test-connection', async (_e, { mode, host, port, user, password, cloudUrl }) => {
  try {
    if ((mode || 'local') === 'cloud') {
      const base = normalizeCloudUrl(cloudUrl);
      // /health is PUBLIC on the cloud (answers 200 even with no/wrong auth),
      // so it cannot validate the login. Hit an AUTHENTICATED endpoint instead:
      // /device requires valid Basic auth, so a 401 here is a real wrong-login.
      const { status } = await httpsGet(base, '/device', user, password, 10000);
      if (status === 401) {
        return { ok: false, error: 'Wrong cloud username/password (401) — re-copy them from the app’s Cloud Server screen' };
      }
      if (status >= 500) return { ok: false, error: `Cloud error (HTTP ${status})` };
      // 2xx (or a 404 shape difference) means we reached it AND the login was accepted.
      // Pull version from the public health doc for display only.
      let version;
      try { const h = await httpsGet(base, '/health', user, password, 8000); version = (h.json || {}).version; } catch {}
      return { ok: true, cloud: true, status: 'pass', version };
    }
    const h = await httpGetJson(host, port, '/health', user, password, 8000);
    return { ok: true, ...healthFields(h) };
  } catch (e) {
    return { ok: false, error: e.message };
  }
});

// Fetch the gateway's received-SMS inbox for display in the dashboard. Works
// in both modes: cloud over HTTPS, local over HTTP. Read-only; it never marks
// anything as processed, so it does not interfere with the backend poller.
ipcMain.handle('inbox-fetch', async (_e, { limit } = {}) => {
  try {
    const cfg = readConfig();
    const g = cfg.gateway || {};
    const mode = String(g.mode || 'local').toLowerCase();
    const user = g.username, password = g.password;
    const n = Math.min(Math.max(parseInt(limit, 10) || 100, 1), 500);
    const qpath = `/inbox?type=SMS&limit=${n}&offset=0`;
    // The gateway's /inbox endpoints only ever return data in Local Server
    // mode; in cloud mode received SMS are PUSHED to a webhook instead. So in
    // cloud mode we serve the messages our own webhook receiver has collected
    // (see the cloud-inbox module below), along with the receiver's status.
    if (mode === 'cloud') {
      const rows = [...cloud.messages]
        .sort((a, b) => String(b.at).localeCompare(String(a.at)))
        .slice(0, n);
      return { ok: true, cloud: true, messages: rows, receiver: cloudStatus() };
    }
    const raw = await httpGetJson(g.host, g.port, qpath, user, password, 10000);
    const rows = (Array.isArray(raw) ? raw : []).map((m) => ({
      id: m.id || '',
      from: m.sender || m.phoneNumber || '',
      text: m.contentPreview || m.message || '',
      at: m.createdAt || m.receivedAt || '',
    }));
    // Newest first.
    rows.sort((a, b) => String(b.at).localeCompare(String(a.at)));
    return { ok: true, messages: rows };
  } catch (e) {
    return { ok: false, error: e.message };
  }
});

// ---------------------------------------------------------------- IPC: config

ipcMain.handle('load-config', async () => {
  const cfg = readConfig();
  return {
    mode: cfg.gateway.mode || 'local',
    host: cfg.gateway.host,
    port: cfg.gateway.port,
    username: cfg.gateway.username,
    password: cfg.gateway.password,
    cloudUrl: cfg.gateway.cloud_url || 'https://api.sms-gate.app/3rdparty/v1',
  };
});

// Persist the connection fields the UI owns onto config.json, leaving every
// other key untouched (so the Python backend reads the same settings).
function applyGatewayConfig(cfg, { mode, host, username, password, cloudUrl }) {
  if (mode !== undefined) cfg.gateway.mode = mode;
  if (host !== undefined) cfg.gateway.host = host;
  if (username !== undefined && username !== '') cfg.gateway.username = username;
  if (password !== undefined) cfg.gateway.password = password;
  if (cloudUrl !== undefined && cloudUrl !== '') cfg.gateway.cloud_url = normalizeCloudUrl(cloudUrl);
}

ipcMain.handle('save-config', async (_e, args) => {
  const cfg = readConfig();
  applyGatewayConfig(cfg, args || {});
  fs.writeFileSync(CONFIG_PATH, JSON.stringify(cfg, null, 2) + '\n', 'utf8');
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
  const p = dataPath(cfg);
  if (!fs.existsSync(p)) return [];
  return parseCsv(fs.readFileSync(p, 'utf8'));
}

function writeCsvRows(cfg, rows) {
  const p = dataPath(cfg);
  const body = Papa.unparse(
    { fields: CSV_HEADERS, data: rows.map((r) => CSV_HEADERS.map((h) => r[h] || '')) },
    { newline: '\r\n' }
  );
  const tmp = p + '.tmp';
  fs.writeFileSync(tmp, '﻿' + body, 'utf8'); // BOM so Excel opens it cleanly
  fs.renameSync(tmp, p);
}

ipcMain.handle('load-csv', async () => readCsvRows(readConfig()));

// Clear the result columns of the given row indices so the backend re-sends
// them (mobile + operator are kept; the user may have just corrected operator).
ipcMain.handle('reset-rows', async (_e, indices) => {
  const cfg = readConfig();
  const disk = readCsvRows(cfg);
  const set = new Set(indices || []);
  const wipe = ['target_num', 'message', 'status', 'sent_at',
    'reply', 'reply_at', 'lat', 'long', 'maps_link'];
  disk.forEach((r, i) => { if (set.has(i)) wipe.forEach((k) => (r[k] = '')); });
  writeCsvRows(cfg, disk);
  return { ok: true, count: set.size };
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

ipcMain.handle('start-backend', async (_e, args) => {
  if (backend) return { ok: false, error: 'Already running' };

  // Persist the latest connection settings before the Python tool reads them.
  const cfg = readConfig();
  applyGatewayConfig(cfg, args || {});
  fs.writeFileSync(CONFIG_PATH, JSON.stringify(cfg, null, 2) + '\n', 'utf8');

  // Replies are captured by polling the gateway inbox (no cert needed). Only
  // warn about missing TLS files if the optional webhook is explicitly enabled.
  if (cfg.use_webhook) {
    const certOk = fs.existsSync(path.join(PROJECT_DIR, cfg.webhook.certfile || 'server.crt'))
      && fs.existsSync(path.join(PROJECT_DIR, cfg.webhook.keyfile || 'server.key'));
    if (!certOk) send('backend-log', { label: 'ui', line: 'Note: webhook is on but server.crt/server.key are missing — run setup_webhook.py. Replies still arrive via inbox polling.' });
  }

  try {
    backend = spawn('python', ['sms_tool.py'], { cwd: PROJECT_DIR, windowsHide: true });
  } catch (e) {
    backend = null;
    return { ok: false, error: e.message };
  }

  pipeLines(backend.stdout, 'out');
  pipeLines(backend.stderr, 'err');
  backend.on('error', (e) => {
    send('backend-log', { label: 'err', line: `Failed to start python: ${e.message}` });
    backend = null;
    send('backend-state', { running: false });
  });
  backend.on('exit', (code) => {
    send('backend-log', { label: 'ui', line: `Backend stopped (exit ${code}).` });
    backend = null;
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

// ---------------------------------------------------------------- IPC: WhatsApp intake
//
// Optional. People can send a mobile number to a linked WhatsApp; it is
// validated and its carrier looked up, then it lands in a REVIEW list
// (whatsapp_pending.csv). An operator must approve a number here before it is
// added to messages.csv — nothing is located automatically from an incoming
// WhatsApp message, and no result is auto-forwarded to anyone.

// ================================================================ CLOUD INBOX
// In cloud mode the hosted gateway cannot be polled for received SMS; it pushes
// each one to a webhook. This module runs a tiny local HTTP receiver, opens a
// public HTTPS tunnel to it with cloudflared (a free quick tunnel, no account),
// registers that public URL with the gateway for the `sms:received` event, and
// stores every pushed message so the dashboard inbox (Section 5) can show it.

const RECEIVED_PATH = path.join(PROJECT_DIR, 'received_sms.csv');
const RECEIVED_FIELDS = ['from', 'text', 'at', 'id'];
const WEBHOOK_LOCAL_PORT = 8090;
const CLOUDFLARED = path.join(
  __dirname, 'bin', process.platform === 'win32' ? 'cloudflared.exe' : 'cloudflared'
);

function readReceived() {
  if (!fs.existsSync(RECEIVED_PATH)) return [];
  try {
    const out = Papa.parse(fs.readFileSync(RECEIVED_PATH, 'utf8').replace(/^﻿/, ''), { skipEmptyLines: true });
    const data = out.data;
    if (!data.length) return [];
    const header = data[0].map((h) => String(h).trim().toLowerCase());
    return data.slice(1).map((raw) => {
      const row = {};
      RECEIVED_FIELDS.forEach((h) => { const i = header.indexOf(h); row[h] = i >= 0 && raw[i] != null ? String(raw[i]) : ''; });
      return row;
    });
  } catch { return []; }
}

function writeReceived(rows) {
  const body = Papa.unparse(
    { fields: RECEIVED_FIELDS, data: rows.map((r) => RECEIVED_FIELDS.map((h) => r[h] || '')) },
    { newline: '\r\n' }
  );
  try { fs.writeFileSync(RECEIVED_PATH, body + '\r\n', 'utf8'); } catch (e) { console.error('writeReceived', e); }
}

const cloud = {
  server: null,
  tunnel: null,
  publicUrl: null,
  status: 'idle', // idle | tunneling | registering | listening | error
  error: null,
  messages: readReceived(),
};

function cloudStatus() {
  return { status: cloud.status, error: cloud.error, publicUrl: cloud.publicUrl, count: cloud.messages.length };
}

function addReceived(row) {
  if (!row.from && !row.text) return;
  if (row.id && cloud.messages.some((m) => m.id === row.id)) return; // dedupe
  cloud.messages.unshift(row);
  if (cloud.messages.length > 1000) cloud.messages.length = 1000;
  writeReceived(cloud.messages);
  send('inbox-changed');
}

// Local receiver: accept the gateway's webhook POSTs on 127.0.0.1.
function startWebhookServer() {
  if (cloud.server) return;
  cloud.server = http.createServer((req, res) => {
    if (req.method === 'POST' && req.url.startsWith('/webhook')) {
      let body = '';
      req.on('data', (c) => (body += c));
      req.on('end', () => {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end('{"ok":true}');
        try {
          const data = JSON.parse(body);
          if (data.event === 'sms:received') {
            const p = data.payload || {};
            addReceived({
              id: String(data.id || p.messageId || p.id || ''),
              from: String(p.phoneNumber || p.sender || p.from || ''),
              text: String(p.message || p.text || ''),
              at: String(p.receivedAt || p.createdAt || new Date().toISOString()),
            });
          }
        } catch { /* ignore non-JSON / unrelated posts */ }
      });
    } else {
      res.writeHead(200); res.end('ok');
    }
  });
  cloud.server.on('error', (e) => { cloud.status = 'error'; cloud.error = `Local receiver: ${e.message}`; send('inbox-changed'); });
  cloud.server.listen(WEBHOOK_LOCAL_PORT, '127.0.0.1');
}

// Launch a cloudflared quick tunnel and resolve with the public https URL it
// prints (on stdout or stderr). Rejects if the binary is missing, it exits, or
// no URL appears within the timeout.
function startTunnel() {
  return new Promise((resolve, reject) => {
    if (!fs.existsSync(CLOUDFLARED)) return reject(new Error('cloudflared is missing from electron/bin'));
    const proc = spawn(CLOUDFLARED, ['tunnel', '--no-autoupdate', '--url', `http://localhost:${WEBHOOK_LOCAL_PORT}`], { windowsHide: true });
    cloud.tunnel = proc;
    let done = false;
    const onData = (buf) => {
      // cloudflared also logs its control host api.trycloudflare.com before the
      // real tunnel URL; match every trycloudflare host and skip that one.
      const all = buf.toString().match(/https:\/\/[a-z0-9-]+\.trycloudflare\.com/ig) || [];
      for (const url of all) {
        if (/^https:\/\/api\.trycloudflare\.com/i.test(url)) continue;
        if (!done) { done = true; cloud.publicUrl = url; resolve(url); }
        return;
      }
    };
    proc.stdout.on('data', onData);
    proc.stderr.on('data', onData);
    proc.on('exit', (code) => { cloud.tunnel = null; if (!done) { done = true; reject(new Error(`cloudflared exited (code ${code})`)); } });
    proc.on('error', (e) => { if (!done) { done = true; reject(e); } });
    setTimeout(() => { if (!done) { done = true; reject(new Error('Tunnel URL not seen within 40s')); } }, 40000);
  });
}

// Point the cloud gateway's sms:received webhook at our public URL, clearing any
// stale ones first (old ephemeral trycloudflare URLs, or a previous registration).
async function registerReceivedWebhook(publicUrl) {
  const g = (readConfig().gateway) || {};
  const base = normalizeCloudUrl(g.cloud_url);
  const u = g.username, p = g.password;
  const hookUrl = publicUrl.replace(/\/$/, '') + '/webhook';
  try {
    const list = await httpsJson('GET', base, '/webhooks', u, p, null, 15000);
    if (Array.isArray(list.json)) {
      for (const w of list.json) {
        if (!w.id) continue;
        const stale = /trycloudflare\.com/i.test(w.url || '') || w.event === 'sms:received';
        if (stale) { try { await httpsJson('DELETE', base, `/webhooks/${encodeURIComponent(w.id)}`, u, p, null, 15000); } catch {} }
      }
    }
  } catch { /* listing is best-effort */ }
  const r = await httpsJson('POST', base, '/webhooks', u, p, { url: hookUrl, event: 'sms:received' }, 15000);
  if (r.status === 401) throw new Error('Wrong cloud login (401) — check username/password in Section 2');
  if (r.status >= 400) throw new Error(`Webhook registration failed (HTTP ${r.status}) ${String(r.text || '').slice(0, 120)}`);
  return r.json;
}

async function startCloudInbox() {
  if (cloud.status === 'listening' || cloud.status === 'tunneling' || cloud.status === 'registering') return cloudStatus();
  cloud.status = 'tunneling'; cloud.error = null; send('inbox-changed');
  try {
    startWebhookServer();
    const url = await startTunnel();
    cloud.status = 'registering'; send('inbox-changed');
    await registerReceivedWebhook(url);
    cloud.status = 'listening'; send('inbox-changed');
    // Ask the device to replay recent received SMS through the new webhook, so
    // messages that arrived before we connected also show up.
    try {
      const g = readConfig().gateway;
      const base = normalizeCloudUrl(g.cloud_url);
      const since = new Date(Date.now() - 7 * 864e5).toISOString();
      const until = new Date(Date.now() + 864e5).toISOString();
      await httpsJson('POST', base, '/inbox/refresh', g.username, g.password, { since, until, webhookDelivery: 'Individual' }, 15000);
    } catch { /* replay is best-effort; live messages still arrive */ }
    return cloudStatus();
  } catch (e) {
    cloud.status = 'error'; cloud.error = e.message; send('inbox-changed');
    return cloudStatus();
  }
}

function stopCloudInbox() {
  try { if (cloud.tunnel) cloud.tunnel.kill(); } catch {}
  try { if (cloud.server) cloud.server.close(); } catch {}
  cloud.tunnel = null; cloud.server = null;
  if (cloud.status !== 'error') cloud.status = 'idle';
}

ipcMain.handle('cloud-inbox-start', async () => startCloudInbox());
ipcMain.handle('cloud-inbox-status', async () => cloudStatus());
app.on('will-quit', stopCloudInbox);

const PENDING_PATH = path.join(PROJECT_DIR, 'whatsapp_pending.csv');
const PENDING_FIELDS = ['mobile', 'operator', 'from_wa', 'received_at'];

const wa = { client: null, status: 'idle', qr: null, connected: false, error: null };

function waModuleAvailable() {
  try { require.resolve('whatsapp-web.js'); return true; } catch { return false; }
}

// Find a Chrome that Puppeteer can drive: the one it downloaded into its cache,
// else a system Chrome. Returns '' to let Puppeteer resolve it itself.
function findChromeExe() {
  const candidates = [];
  const cacheRoot = path.join(os.homedir(), '.cache', 'puppeteer', 'chrome');
  try {
    for (const d of fs.readdirSync(cacheRoot)) {
      candidates.push(path.join(cacheRoot, d, 'chrome-win64', 'chrome.exe'));
    }
  } catch {}
  candidates.push(
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe'
  );
  for (const c of candidates) { try { if (fs.existsSync(c)) return c; } catch {} }
  return '';
}

function readPending() {
  if (!fs.existsSync(PENDING_PATH)) return [];
  const out = Papa.parse(fs.readFileSync(PENDING_PATH, 'utf8').replace(/^﻿/, ''), { skipEmptyLines: true });
  const data = out.data;
  if (!data.length) return [];
  const header = data[0].map((h) => String(h).trim().toLowerCase());
  return data.slice(1).map((raw) => {
    const row = {};
    PENDING_FIELDS.forEach((h) => {
      const idx = header.indexOf(h);
      row[h] = idx >= 0 && raw[idx] != null ? String(raw[idx]) : '';
    });
    return row;
  }).filter((r) => last10(r.mobile));
}

function writePending(rows) {
  const body = Papa.unparse(
    { fields: PENDING_FIELDS, data: rows.map((r) => PENDING_FIELDS.map((h) => r[h] || '')) },
    { newline: '\r\n' }
  );
  const tmp = PENDING_PATH + '.tmp';
  fs.writeFileSync(tmp, body + '\r\n', 'utf8');
  fs.renameSync(tmp, PENDING_PATH);
}

// Pull a 10-digit Indian mobile out of a free-text WhatsApp message, if present.
function extractIndianMobile(text) {
  let d = String(text || '').replace(/\D/g, '');
  if (d.length === 12 && d.startsWith('91')) d = d.slice(2);
  if (d.length === 11 && d.startsWith('0')) d = d.slice(1);
  return (d.length === 10 && '6789'.includes(d[0])) ? d : null;
}

async function handleWaMessage(from, textBody) {
  const reply = async (t) => { try { if (wa.client) await wa.client.sendMessage(from, t); } catch {} };
  const mobile = extractIndianMobile(textBody);
  if (!mobile) {
    await reply('That is not a valid 10-digit Indian mobile number. Please send just the number, e.g. 9876543210.');
    return;
  }
  const pending = readPending();
  const known = new Set([
    ...pending.map((r) => last10(r.mobile)),
    ...readCsvRows(readConfig()).map((r) => last10(r.mobile)),
  ]);
  let operator = '';
  if (known.has(mobile)) {
    const hit = pending.find((r) => last10(r.mobile) === mobile);
    operator = hit ? hit.operator : '';
    await reply(`Number ${mobile} is already on the list (carrier: ${operator || 'unknown'}). An operator will review it.`);
    return;
  }
  try { operator = (await lookupOperator(mobile)).operator || ''; } catch { operator = ''; }
  pending.push({ mobile, operator, from_wa: String(from || ''), received_at: new Date().toISOString() });
  writePending(pending);
  send('wa-pending-changed');
  await reply(`Received ${mobile}. Carrier: ${operator || 'unknown'}. It is queued for review — an operator must approve it before any location request is sent.`);
}

async function startWhatsApp() {
  if (wa.client) return { ok: true, already: true };
  let waweb;
  try { waweb = require('whatsapp-web.js'); }
  catch (e) { wa.error = 'whatsapp-web.js is not installed (run npm install in electron/).'; wa.status = 'error'; return { ok: false, error: wa.error }; }
  const QRCode = require('qrcode');
  wa.status = 'starting'; wa.error = null; wa.qr = null; wa.connected = false;
  send('wa-status-changed');
  const chrome = findChromeExe();
  try {
    wa.client = new waweb.Client({
      authStrategy: new waweb.LocalAuth({ dataPath: path.join(PROJECT_DIR, '.wwebjs_auth') }),
      puppeteer: {
        ...(chrome ? { executablePath: chrome } : {}),
        args: ['--no-sandbox', '--disable-setuid-sandbox'],
      },
    });
    wa.client.on('qr', async (qr) => {
      wa.connected = false;
      try { wa.qr = await QRCode.toDataURL(qr); } catch { wa.qr = null; }
      wa.status = 'qr'; send('wa-status-changed');
    });
    wa.client.on('authenticated', () => { wa.qr = null; });
    wa.client.on('ready', () => { wa.connected = true; wa.qr = null; wa.status = 'connected'; send('wa-status-changed'); });
    wa.client.on('auth_failure', (m) => { wa.error = 'WhatsApp auth failed: ' + m; wa.status = 'error'; send('wa-status-changed'); });
    wa.client.on('disconnected', () => { wa.connected = false; wa.status = 'disconnected'; send('wa-status-changed'); });
    wa.client.on('message', (m) => { if (m && !String(m.from).endsWith('@g.us')) handleWaMessage(m.from, m.body); });
    wa.client.initialize().catch((e) => { wa.error = e.message; wa.status = 'error'; send('wa-status-changed'); });
  } catch (e) {
    wa.error = e.message; wa.status = 'error'; wa.client = null;
    send('wa-status-changed');
    return { ok: false, error: e.message };
  }
  return { ok: true };
}

ipcMain.handle('wa-start', async () => startWhatsApp());
ipcMain.handle('wa-status', async () => ({
  available: waModuleAvailable(),
  status: wa.status, connected: wa.connected, qr: wa.qr, error: wa.error,
}));
ipcMain.handle('wa-pending', async () => readPending());

ipcMain.handle('wa-approve', async (_e, mobiles) => {
  const want = new Set((mobiles || []).map(last10).filter(Boolean));
  if (!want.size) return { ok: true, count: 0 };
  const pending = readPending();
  const cfg = readConfig();
  const rows = readCsvRows(cfg);
  const already = new Set(rows.map((r) => last10(r.mobile)));
  let added = 0;
  for (const p of pending) {
    const m = last10(p.mobile);
    if (!want.has(m) || already.has(m)) continue;
    const row = {};
    CSV_HEADERS.forEach((h) => (row[h] = ''));
    row.mobile = p.mobile;
    row.operator = p.operator || '';
    rows.push(row);
    already.add(m);
    added++;
  }
  writeCsvRows(cfg, rows);
  writePending(pending.filter((p) => !want.has(last10(p.mobile))));
  send('wa-pending-changed');
  return { ok: true, count: added };
});

ipcMain.handle('wa-reject', async (_e, mobiles) => {
  const drop = new Set((mobiles || []).map(last10).filter(Boolean));
  writePending(readPending().filter((p) => !drop.has(last10(p.mobile))));
  send('wa-pending-changed');
  return { ok: true };
});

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
