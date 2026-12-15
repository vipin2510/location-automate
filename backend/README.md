# Location Automate — backend API (optional)

A small [FastAPI](https://fastapi.tiangolo.com/) service that exposes the same
gateway + operator-lookup logic the desktop app uses, backed by **Supabase**
(PostgreSQL via PostgREST). The desktop app works fine without this; the backend
is for when you want a shared database and an HTTP API (e.g. a WhatsApp relay or
a second UI) instead of per-PC CSV files.

## Setup

1. **Create the database.** In the Supabase SQL editor, run
   [`../supabase_schema.sql`](../supabase_schema.sql). It creates the tables and
   locks them down with RLS (only the server-side service_role key can touch
   them).

2. **Configure secrets.** Copy `.env.example` to `backend/.env` and fill in:
   ```
   SUPABASE_URL=https://<project>.supabase.co
   SUPABASE_SERVICE_KEY=<service_role key>
   ```
   The gateway credentials come from the existing `config.json` (gitignored),
   the same file the desktop app uses. `.env` is gitignored — never commit it,
   and never send the service_role key to a browser.

3. **Install + run.**
   ```bash
   pip install -r requirements.txt
   uvicorn backend.main:app --host 127.0.0.1 --port 8000
   ```
   Open http://127.0.0.1:8000/docs for the interactive API.

## Routes

| Method | Path | Purpose |
|---|---|---|
| GET  | `/health` | Gateway reachability (validates the cloud login) + whether Supabase is configured |
| POST | `/lookup` | MNP-aware carrier lookup for a mobile `{ "mobile": "9876543210" }` |
| GET/POST/DELETE | `/operators` | Operator routing table (format + service number) |
| GET  | `/requests` | List locate requests |
| POST | `/requests` | Create a **pending** locate request (looks up carrier if omitted) |
| POST | `/requests/{id}/send` | **Explicitly** dispatch the SMS to the operator's number |
| DELETE | `/requests/{id}` | Remove a request |
| GET  | `/inbox` | Received SMS — gateway `/inbox` (local) or the `received_sms` table (cloud) |
| POST | `/webhook` | Gateway `sms:received` push target (cloud mode): stores + matches replies |
| GET  | `/whatsapp/intake` | Numbers submitted over WhatsApp, awaiting review |
| POST | `/whatsapp/intake` | Queue a submitted number (validated + carrier looked up) |
| POST | `/whatsapp/intake/{id}/approve` | Approve → create a **pending** locate request |
| POST | `/whatsapp/intake/{id}/reject` | Reject a submitted number |
| GET/PUT | `/settings` | Key/value app settings |

## Privacy / consent

This mirrors the desktop app's boundary and does **not** auto-locate or
auto-forward:

- A number submitted over WhatsApp is stored as `pending` in `whatsapp_intake`.
- A human must `approve` it, which only creates a **pending** locate request.
- Sending is always a separate, explicit `POST /requests/{id}/send`.
- Nothing is located automatically on receipt, and no result is forwarded to any
  fixed recipient.
