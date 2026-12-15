'use strict';
// Dashboard logic: everything goes through the backend REST API on the same origin.

const $ = (id) => document.getElementById(id);
const api = (path, opts) => fetch(path, opts).then(async (r) => {
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.detail || `HTTP ${r.status}`);
  return body;
});
const esc = (s) => String(s == null ? '' : s);
const fmtTime = (s) => s ? esc(s).replace('T', ' ').replace(/\.\d+.*$/, '').replace(/[+Z].*$/, '') : '';

function setPill(el, label, cls) { el.textContent = label; el.className = `pill ${cls || ''}`; }

// ----------------------------------------------------------------- status

async function refreshStatus() {
  try {
    const h = await api('/health');
    const g = h.gateway || {};
    setPill($('stGateway'), `gateway: ${g.mode}${g.reachable ? ' ✓' : ' ✗'}`, g.reachable ? 'ok' : 'bad');
    setPill($('stSupabase'), `supabase: ${h.supabase ? 'on' : 'off'}`, h.supabase ? 'ok' : 'warn');
  } catch (e) {
    setPill($('stGateway'), 'gateway: ?', 'bad');
  }
  try {
    const w = await api('/whatsapp/status');
    const cls = w.connected ? 'ok' : (w.status === 'qr' ? 'warn' : '');
    setPill($('stWa'), `whatsapp: ${w.status}`, cls);
  } catch { setPill($('stWa'), 'whatsapp: off', ''); }
}

// ----------------------------------------------------------------- operators

async function loadOperators() {
  const tb = $('opTable').querySelector('tbody'); tb.innerHTML = '';
  let rows = [];
  try { rows = await api('/operators'); } catch (e) { $('opMsg').textContent = e.message; $('opMsg').className = 'small err'; return; }
  for (const o of rows) {
    const tr = document.createElement('tr');
    tr.innerHTML = `<td>${esc(o.name)}</td><td>${esc(o.format)}</td><td>${esc(o.target_num) || '<span class="muted">(not set)</span>'}</td>`;
    const td = document.createElement('td');
    const del = document.createElement('button'); del.textContent = '✕';
    del.onclick = async () => { await api(`/operators/${encodeURIComponent(o.name)}`, { method: 'DELETE' }); loadOperators(); };
    td.appendChild(del); tr.appendChild(td); tb.appendChild(tr);
  }
}
$('opAdd').onclick = async () => {
  const body = { name: $('opName').value.trim(), format: $('opFormat').value.trim() || '{num}', target_num: $('opTarget').value.trim() };
  if (!body.name) return;
  try {
    await api('/operators', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    $('opName').value = ''; $('opTarget').value = '';
    $('opMsg').textContent = 'saved'; $('opMsg').className = 'small okmsg'; loadOperators();
  } catch (e) { $('opMsg').textContent = e.message; $('opMsg').className = 'small err'; }
};

// ----------------------------------------------------------------- requests

async function loadRequests() {
  const tb = $('reqTable').querySelector('tbody'); tb.innerHTML = '';
  let rows = [];
  try { rows = await api('/requests'); } catch (e) { $('reqMsg').textContent = e.message; $('reqMsg').className = 'small err'; return; }
  for (const r of rows) {
    const tr = document.createElement('tr');
    const loc = r.maps_link ? `<a href="${esc(r.maps_link)}" target="_blank">map</a>`
      : (r.lat ? `${esc(r.lat)}, ${esc(r.long)}` : '');
    tr.innerHTML = `
      <td>${esc(r.mobile)}</td>
      <td>${esc(r.operator)}</td>
      <td><span class="badge ${esc(r.status)}">${esc(r.status)}</span></td>
      <td class="small">${esc(r.reply)}</td>
      <td class="small">${loc}</td>
      <td class="small">${fmtTime(r.sent_at)}</td>`;
    const td = document.createElement('td');
    if (r.status === 'pending') {
      const send = document.createElement('button'); send.className = 'primary'; send.textContent = 'Send';
      send.onclick = async () => {
        send.disabled = true;
        try { await api(`/requests/${r.id}/send`, { method: 'POST' }); loadRequests(); }
        catch (e) { $('reqMsg').textContent = e.message; $('reqMsg').className = 'small err'; send.disabled = false; }
      };
      td.appendChild(send);
    }
    const del = document.createElement('button'); del.textContent = '✕';
    del.onclick = async () => { await api(`/requests/${r.id}`, { method: 'DELETE' }); loadRequests(); };
    td.appendChild(del); tr.appendChild(td); tb.appendChild(tr);
  }
}
$('reqAdd').onclick = async () => {
  const body = { mobile: $('reqMobile').value.trim(), operator: $('reqOperator').value.trim() || null };
  try {
    await api('/requests', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    $('reqMobile').value = ''; $('reqOperator').value = '';
    $('reqMsg').textContent = 'added (pending)'; $('reqMsg').className = 'small okmsg'; loadRequests();
  } catch (e) { $('reqMsg').textContent = e.message; $('reqMsg').className = 'small err'; }
};
$('reqRefresh').onclick = loadRequests;

// ----------------------------------------------------------------- whatsapp

async function loadQr() {
  const r = await fetch('/whatsapp/qr');
  if (r.status === 204) { $('waQr').style.display = 'none'; return false; }
  const blob = await r.blob();
  $('waQr').src = URL.createObjectURL(blob); $('waQr').style.display = 'block';
  return true;
}
$('waConnect').onclick = async () => {
  $('waStatusMsg').textContent = 'starting…';
  try { await api('/whatsapp/start', { method: 'POST' }); } catch (e) { $('waStatusMsg').textContent = e.message; return; }
  setTimeout(async () => { await loadQr(); $('waStatusMsg').textContent = 'scan the QR (WhatsApp → Linked devices)'; }, 1500);
};

async function loadIntake() {
  const tb = $('intakeTable').querySelector('tbody'); tb.innerHTML = '';
  let rows = [];
  try { rows = await api('/whatsapp/intake?status=pending'); } catch { return; }
  for (const it of rows) {
    const tr = document.createElement('tr');
    tr.innerHTML = `<td>${esc(it.mobile)}</td><td>${esc(it.operator)}</td><td class="small">${esc(it.from_wa)}</td><td class="small">${fmtTime(it.received_at)}</td>`;
    const td = document.createElement('td');
    const ok = document.createElement('button'); ok.className = 'primary'; ok.textContent = 'Approve';
    ok.onclick = async () => { await api(`/whatsapp/intake/${it.id}/approve`, { method: 'POST' }); loadIntake(); loadRequests(); };
    const no = document.createElement('button'); no.textContent = 'Reject';
    no.onclick = async () => { await api(`/whatsapp/intake/${it.id}/reject`, { method: 'POST' }); loadIntake(); };
    td.appendChild(ok); td.appendChild(no); tr.appendChild(td); tb.appendChild(tr);
  }
}

// ----------------------------------------------------------------- received sms

async function loadInbox() {
  const tb = $('inboxTable').querySelector('tbody'); tb.innerHTML = '';
  try {
    const res = await api('/inbox?limit=100');
    $('inboxMsg').textContent = `${(res.messages || []).length} message(s) · ${res.mode}/${res.source}`;
    for (const m of (res.messages || [])) {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>${esc(m.from || m.from_number)}</td><td>${esc(m.text)}</td><td class="small">${fmtTime(m.at || m.received_at)}</td>`;
      tb.appendChild(tr);
    }
  } catch (e) { $('inboxMsg').textContent = e.message; }
}
$('inboxRefresh').onclick = loadInbox;

// ----------------------------------------------------------------- init

(function init() {
  refreshStatus(); loadOperators(); loadRequests(); loadIntake(); loadInbox(); loadQr();
  setInterval(refreshStatus, 5000);
  setInterval(loadRequests, 15000);
  setInterval(loadIntake, 15000);
  setInterval(loadInbox, 15000);
  setInterval(async () => { const w = await api('/whatsapp/status').catch(() => ({})); if (w.status === 'qr') loadQr(); }, 6000);
})();
