'use strict';

// WhatsApp sidecar for Location Automate.
//
// Links one WhatsApp number (QR shown in the dashboard). When someone sends a
// 10-digit Indian mobile to it, the number is forwarded to the backend's REVIEW
// queue (POST /whatsapp/intake) — it is NOT located automatically. The sender
// gets an acknowledgement only.
//
// Endpoints (called by the backend over the internal network):
//   GET  /status   -> { status, connected }
//   GET  /qr.png   -> PNG of the current linking QR, or 204 if none
//   POST /start    -> (re)initialise the client
//   POST /send     -> { to, text } send a WhatsApp message

const express = require('express');
const qrcode = require('qrcode');
const { Client, LocalAuth } = require('whatsapp-web.js');

const PORT = parseInt(process.env.PORT || '3000', 10);
const BACKEND_URL = (process.env.BACKEND_URL || 'http://backend:8000').replace(/\/$/, '');
const TOKEN = process.env.SIDECAR_TOKEN || '';
const DATA_DIR = process.env.WA_DATA_DIR || '/data/wwebjs_auth';
const CHROME = process.env.CHROME_PATH || '/usr/bin/chromium';

const state = { status: 'idle', connected: false, qrPng: null, error: null };
let client = null;

function log(...a) { console.log('[wa]', ...a); }

// Pull a 10-digit Indian mobile (6-9 lead) out of free text.
function extractMobile(text) {
  const digits = String(text || '').replace(/\D/g, '');
  let n = digits;
  if (n.length === 12 && n.startsWith('91')) n = n.slice(2);
  else if (n.length === 11 && n.startsWith('0')) n = n.slice(1);
  else if (n.length > 10) n = n.slice(-10);
  return /^[6-9]\d{9}$/.test(n) ? n : null;
}

async function postIntake(mobile, fromWa) {
  const headers = { 'Content-Type': 'application/json' };
  if (TOKEN) headers['x-sidecar-token'] = TOKEN;
  const res = await fetch(`${BACKEND_URL}/whatsapp/intake`, {
    method: 'POST', headers,
    body: JSON.stringify({ mobile, from_wa: fromWa }),
  });
  if (!res.ok) throw new Error(`backend ${res.status}`);
  return res.json();
}

function startClient() {
  if (client) return;
  state.status = 'starting'; state.error = null; state.qrPng = null;
  client = new Client({
    authStrategy: new LocalAuth({ dataPath: DATA_DIR }),
    puppeteer: {
      headless: true,
      executablePath: CHROME,
      args: ['--no-sandbox', '--disable-setuid-sandbox', '--disable-dev-shm-usage',
             '--disable-gpu', '--no-first-run'],
    },
  });

  client.on('qr', async (qr) => {
    try { state.qrPng = await qrcode.toBuffer(qr, { width: 320, margin: 1 }); }
    catch { state.qrPng = null; }
    state.status = 'qr'; state.connected = false;
    log('QR ready — scan it in the dashboard.');
  });
  client.on('authenticated', () => { state.qrPng = null; });
  client.on('ready', () => {
    state.connected = true; state.qrPng = null; state.status = 'connected';
    log('WhatsApp connected.');
  });
  client.on('disconnected', (r) => {
    state.connected = false; state.status = 'disconnected'; state.error = String(r);
    log('WhatsApp disconnected:', r);
    try { client.destroy(); } catch {}
    client = null;
  });

  client.on('message', async (msg) => {
    if (msg.from && msg.from.endsWith('@g.us')) return; // ignore groups
    const mobile = extractMobile(msg.body);
    if (!mobile) {
      try { await msg.reply('Please send a single 10-digit mobile number.'); } catch {}
      return;
    }
    try {
      await postIntake(mobile, msg.from);
      await msg.reply(`Received ${mobile}. It has been queued for review. Nothing is located automatically.`);
      log('queued for review:', mobile, 'from', msg.from);
    } catch (e) {
      log('intake failed:', e.message);
      try { await msg.reply('Could not record that number right now. Please try again later.'); } catch {}
    }
  });

  client.initialize().catch((e) => {
    state.status = 'error'; state.error = e.message; client = null;
    log('initialize failed:', e.message);
  });
}

// ----------------------------------------------------------------- HTTP API

const app = express();
app.use(express.json());

// Simple shared-secret gate for internal calls.
app.use((req, res, next) => {
  if (!TOKEN) return next();
  if (req.get('x-sidecar-token') === TOKEN) return next();
  res.status(401).json({ error: 'unauthorized' });
});

app.get('/status', (_req, res) => {
  res.json({ status: state.status, connected: state.connected, error: state.error });
});

app.get('/qr.png', (_req, res) => {
  if (!state.qrPng) return res.status(204).end();
  res.set('Content-Type', 'image/png').send(state.qrPng);
});

app.post('/start', (_req, res) => {
  startClient();
  res.json({ status: state.status });
});

app.post('/send', async (req, res) => {
  const { to, text } = req.body || {};
  if (!client || !state.connected) return res.status(409).json({ error: 'not connected' });
  if (!to || !text) return res.status(400).json({ error: 'to and text required' });
  try {
    const digits = String(to).replace(/\D/g, '');
    const chatId = digits.endsWith('@c.us') ? to : `${digits}@c.us`;
    await client.sendMessage(chatId, String(text));
    res.json({ ok: true });
  } catch (e) {
    res.status(502).json({ error: e.message });
  }
});

app.listen(PORT, () => {
  log(`sidecar listening on :${PORT}, backend ${BACKEND_URL}`);
  startClient(); // auto-start so the QR is ready on first dashboard load
});
