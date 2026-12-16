# Deploying Location Automate on a VPS

This runs the whole stack with Docker Compose: the **FastAPI backend + web
dashboard**, the **WhatsApp sidecar**, and **Caddy** (automatic HTTPS). A VPS has
a public IP, so the SMS gateway's `sms:received` webhook reaches the backend
directly — **no tunnel needed**.

```
Browser ──HTTPS──► Caddy ──► backend (dashboard + API + /webhook)
                               ├── WhatsApp sidecar (headless Chromium)
                               └── Supabase (hosted DB)
SMS gateway (cloud) ──webhook──► https://DOMAIN/webhook
```

## Prerequisites

- A VPS (Ubuntu/Debian) with Docker + Docker Compose installed.
- A **domain** (or subdomain) with an `A` record pointing at the VPS IP. The
  gateway webhook requires valid HTTPS, which Caddy gets from Let's Encrypt.
- A **Supabase** project.
- Your **SMS Gateway** account in **Cloud** mode (username + password).

## Quick start (scripted)

On the VPS, after cloning the repo and installing Docker:

```bash
bash deploy/bootstrap.sh
```

It prompts for every secret interactively (Supabase service_role key, gateway
password, etc.) — nothing is passed on the command line — writes `.env` and
`config.json` with `chmod 600`, then runs `docker compose up -d --build`.
Re-running it reuses your previous answers. You still need to run
[`supabase_schema.sql`](supabase_schema.sql) in Supabase once (step 2 below).

## Steps (manual)

1. **Clone & enter the repo** on the VPS.

2. **Database.** In the Supabase SQL editor, run [`supabase_schema.sql`](supabase_schema.sql).
   Then fill in your real operator service numbers (Operators card in the
   dashboard, or the Supabase table editor).

3. **Gateway credentials.** Create `config.json` from the example and set cloud
   mode:
   ```bash
   cp config.example.json config.json
   ```
   Edit the `gateway` block:
   ```json
   "gateway": {
     "mode": "cloud",
     "cloud_url": "https://api.sms-gate.app/3rdparty/v1",
     "username": "YOUR_CLOUD_USERNAME",
     "password": "YOUR_CLOUD_PASSWORD"
   }
   ```
   `config.json` is gitignored — it stays on the server only.

4. **Environment.** Copy and fill `.env`:
   ```bash
   cp .env.example .env
   # set DOMAIN, PUBLIC_BASE_URL (https://DOMAIN), SUPABASE_URL,
   # SUPABASE_SERVICE_KEY, and a random SIDECAR_TOKEN (openssl rand -hex 24)
   ```

5. **Launch.**
   ```bash
   docker compose up -d --build
   ```
   On startup the backend auto-registers the gateway's `sms:received` webhook at
   `https://DOMAIN/webhook`.

6. **Open** `https://DOMAIN`:
   - **WhatsApp intake** → *Connect / refresh QR* → scan with WhatsApp →
     Settings → Linked devices. Status flips to `connected`.
   - **Operators** → set each network's format + service number.
   - **Locate requests** → add a number (pending) → **Send** when you choose.
   - **Received SMS** fills in as the gateway pushes replies; a matched reply
     also populates the request's reply/location.

## How each piece works

- **SMS send** — backend → gateway `POST /message` (cloud).
- **SMS receive** — gateway → `https://DOMAIN/webhook` → stored in
  `received_sms` and matched to a sent request.
- **WhatsApp** — the sidecar links a device and forwards submitted numbers to
  the backend **review queue**. Approving a number creates a *pending* locate
  request; sending is always a separate, explicit action. Nothing is located or
  forwarded automatically.

## Operations

```bash
docker compose logs -f backend        # API / webhook logs
docker compose logs -f whatsapp       # WhatsApp sidecar logs
docker compose restart backend        # after editing config.json
docker compose down                   # stop (volumes persist the WA session)
```

The WhatsApp session and Caddy certs live in named volumes, so restarts don't
require re-scanning the QR or re-issuing certificates.

## Security notes

- `config.json`, `.env`, and the Supabase **service_role** key are server-side
  only — never commit them or expose them to the browser (the dashboard only
  ever calls the backend, which holds the keys).
- The backend ↔ sidecar calls are gated by `SIDECAR_TOKEN` on the internal
  Docker network.
