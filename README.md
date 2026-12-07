# Location Automate

Send operator location-request SMS messages for a list of mobile numbers from your PC, through an Android phone. Each operator's reply comes back to the PC, and the latitude, longitude and Google Maps link are written into a spreadsheet.

You type the mobile numbers. The original spreadsheet workflow remains available. The application also includes an incoming-SMS intake and operator console for allowlisted requesters; that flow requires operator review and explicit target consent before it queues an operator SMS.

The original spreadsheet tool does the following:

1. **Finds the operator** of each number (Jio / Airtel / Vi / BSNL). It uses an MNP-aware lookup, so ported numbers are handled correctly.
2. **Builds the request** in that operator's format, for example `CEL 919876543210`.
3. **Sends it** as an SMS from your Android phone to that operator's service number.
4. **Catches the reply**, matches it to the right row, and extracts the **lat / long / Maps link**.

> ⚠️ **Use responsibly.** Operator location services are only for authorised users, such as registered organisations or law-enforcement nodal accounts. Use this tool only with numbers you are legally allowed to locate, and only through services your SIM is registered for.

---

## How it works

```
┌──────────────────┐   HTTP (Wi-Fi)    ┌────────────────────────┐    SMS     ┌──────────────────────┐
│  PC              │ ────────────────▶ │  Android phone         │ ─────────▶ │  Operator service    │
│  sms_tool.py     │  "CEL 9198…"      │  "SMS Gateway for      │            │  number (per         │
│  + Desktop UI    │                   │   Android" app         │ ◀───────── │  operators.csv)      │
│                  │ ◀──────────────── │  (Local Server mode)   │   reply    │                      │
└──────────────────┘   inbox poll /    └────────────────────────┘ MOB 91… +  └──────────────────────┘
        │              HTTPS webhook                              lat/long
        ▼
  messages.csv  ← status, reply, lat, long, maps_link filled in automatically
```

- The **PC** runs `sms_tool.py`. It reads `messages.csv`, sends requests and records replies.
- The **phone** runs [SMS Gateway for Android](https://sms-gate.app) in **Local Server** mode. The PC and phone communicate over Wi-Fi using the documented local HTTP API.
- **Inbox polling is the default reply path.** The PC reads the phone's local `/inbox` endpoint every `inbox_poll_seconds`; this does not require an inbound firewall rule or TLS certificate on the PC. Optional HTTPS webhooks can also be enabled, but polling remains active as a fallback.
- **Replies are matched by content.** The tool looks for the queried number in the reply text (`MOB 91…` / `MSISDN 91…`) and matches it to the most recently sent row for that number that is still awaiting its first reply.

### Incoming request workflow (Phase 2)

```text
Allowlisted requester --SMS: LOC <target>--> Android SIM / inbox
          -> SQLite request + acknowledgement outbox
          -> authenticated local operator dashboard
          -> operator selects network + X/Y assignment + records authorisation reference
          -> target receives consent SMS and replies YES <32-character request ID> or NO <ID>
          -> only matching target YES queues the existing operator-SMS engine
          -> parsed result is sent to the original requester
```

The dashboard runs on `http://127.0.0.1:8787/` by default and is deliberately loopback-only. Create named users with `workflow_admin.py`; there is no default login. Admins manage the allowlist, while operators can review/reject requests and handle outbox failures. The target's SMS reply is a number-based consent signal, not cryptographic identity proof; the operator-entered case/authorisation reference is recorded but not independently verified.

#### Workflow settings (`config.json` → `workflow`)

| Key | Default | Meaning |
|---|---|---|
| `consent_ttl_hours` | `24` | A request still waiting for the target's YES/NO after this long becomes `expired`; a late YES is refused. `0` = never. |
| `result_ttl_hours` | `24` | A consented request with no location result after this long becomes `expired`, freeing the target number. `0` = never. |
| `strict_reply_sender` | `true` | Location replies for workflow requests are accepted only from an operator service number in `operators.csv` (or a sender header listed below). Set `false` only temporarily, to diagnose an operator that replies from another number. |
| `trusted_reply_senders` | `[]` | Extra phone numbers or alphanumeric sender headers (e.g. `"OPSVC"`, matches `AD-OPSVC`) accepted as operator replies. |

Dashboard hardening: the console only accepts requests addressed to `127.0.0.1`/`localhost`/`[::1]` on its port, refuses cross-origin or header-less POSTs (anti-CSRF / DNS-rebinding), throttles repeated failed sign-ins (5 per 5 minutes) and sends a restrictive Content-Security-Policy.

> The original spreadsheet workflow (typing numbers into `messages.csv`) has **no consent step**. It is unchanged. Only requests that arrive by SMS go through allowlist, operator review and target consent.

### Status of a row

```
(empty) ──send──▶ sent ──reply with location──▶ replied
                    └──▶ error: … / no route …
```

A row stays **`sent`** until a reply that **contains a complete, valid latitude/longitude pair** arrives. Here, `sent` means the Android gateway accepted the submission; it is not proof that the carrier delivered the SMS. Use `python diag_send.py <controlled-number>` to inspect the gateway's actual send/delivery state for a one-off test. Acknowledgement messages such as "Request received" do not change the status.

---

## Project structure

| File | What it is |
|---|---|
| `sms_tool.py` | Main gateway engine. Sends operator requests, polls the inbox / webhook, routes incoming user requests, parses replies and writes the CSV/XLSX. |
| `workflow_store.py` | SQLite allowlist, request queue, consent records, audit trail and outbound SMS queue. |
| `workflow_api.py` | Authenticated local operator dashboard API. |
| `workflow_admin.py` | CLI to create dashboard accounts and manage allowed requester numbers. |
| `dashboard/index.html` | Local operator dashboard UI. |
| `operator_lookup.py` | MNP-aware operator lookup. Can also be run alone: `python operator_lookup.py 9876543210` |
| `setup_webhook.py` | Issues the HTTPS certificate for this PC's IP and registers the webhook with the phone. |
| `diag_send.py` | Diagnostic: sends one test SMS and shows its real delivery state. |
| `create_sample.py` | Creates an empty `messages.csv` (or `.xlsx`) with the right columns. |
| `electron/` | Desktop UI (Electron). Point-and-click front end for the same backend. |
| `config.example.json` | Template for `config.json` (gateway IP and password, limits). |
| `operators.example.csv` | Template for `operators.csv` (operator → request format + service number). |
| `Start SMS Tool.bat` | Double-click launcher for the desktop UI. |
| `Fix Replies (run once per PC).bat` | Optional: runs `setup_webhook.py` for HTTPS webhook mode. Not required for default inbox polling. |
| `tests/` | Offline automated tests for gateway requests, inbox processing, workflow, consent and persistence. |
| `build_installer.ps1` | Packages everything into a zip for another Windows PC. |

---

## Setup

### Requirements

- Windows 10/11 PC with **Python 3.10+** (tick *"Add python.exe to PATH"* when installing)
- **Node.js 18+** (only needed for the desktop UI)
- An **Android phone** with a SIM that is authorised for the operator location services
- PC and phone on the **same Wi-Fi network**

### 1. Clone and install

```bash
git clone https://github.com/vipin2510/location-automate.git
cd location-automate
pip install -r requirements.txt

# desktop UI (optional but recommended)
cd electron
npm ci
cd ..
```

### 2. Create your local config files

These files hold private data, so they are **not in the repo**. Create them from the templates:

```bash
copy config.example.json config.json
copy operators.example.csv operators.csv
python create_sample.py            # creates an empty messages.csv
```

Then edit **`operators.csv`** and put in the correct authorised service number and message format for each operator:

| operator | format | target_num |
|---|---|---|
| Jio | `{num}` | Jio service number |
| Airtel | `{num}` | Airtel service number |
| idea | `CEL {num}` | Vi service number |
| Bsnl | `Getloc {num}` | BSNL service number |

`{num}` is replaced with `91` + the 10-digit number. To add an operator, add a row. Vodafone / Vi / Idea are all mapped to the `idea` row.

### 3. Set up the phone

1. Install **SMS Gateway for Android** from <https://sms-gate.app> (or F-Droid) and grant it the SMS permissions.
2. Turn on **Local Server** and tap the button so the status shows **Online**.
3. The app shows a **local IP**, a **username** and a **password**. Enter these in the desktop UI (or in `config.json` → `gateway`).
4. Set **Battery → Unrestricted** for the app, and allow **Auto-start**. Otherwise Android stops the app and replies are missed.
5. In Google Messages, turn **off RCS / Chat features**. RCS can take incoming SMS before the gateway app sees them.

> Tip: give the phone and the PC fixed IPs (a DHCP reservation in the router). The app also creates a **new password** each time its server restarts.

### 4. Reply capture (default: inbox polling)

No additional setup is required for the default configuration (`use_webhook: false`). The PC polls the Android phone's authenticated `/inbox` endpoint over the same Wi-Fi connection used for sending SMS. This continues to work after temporary outages and does not need an inbound firewall port or PC-side TLS certificate.

Optional: to enable real-time HTTPS webhook notifications in addition to polling:

1. Set `use_webhook` to `true` in `config.json`.
2. Run **`Fix Replies (run once per PC).bat`** as administrator to request a certificate for this PC's LAN IP and open the configured webhook port.
3. Configure a strong shared webhook signing key in `config.json` and the Android app's Webhooks settings. Webhook mode refuses to start without this key and rejects unsigned or invalidly signed requests. Use a long random secret and keep it private.

If webhook setup, signature verification or registration fails, inbox polling remains active as the fallback. Re-run certificate setup if this PC's LAN IP changes.

---

## Incoming SMS request workflow (new)

The project now supports a consent-gated intake and operator-review workflow around the existing Android SMS gateway.

### One-time account and allowlist setup

Run these commands from the project root:

```powershell
# Create the first dashboard administrator (the password is entered interactively).
python workflow_admin.py create-account admin --role admin

# Optional: create operator logins. Operators can review requests but cannot edit the allowlist.
python workflow_admin.py create-account operator01 --role operator

# Add the main user's number to the allowlist (India mobile numbers only).
python workflow_admin.py allowlist-add +919876543210 --label "Control room"
```

Do not use a shared default password. Use a unique password of at least 12 characters. The first admin can also add or disable allowed requester numbers from the dashboard.

### Start and open the operator dashboard

1. Start the Electron app and connect it to the Android Local Server as described above.
2. Click **Start sending & listening**. The backend starts the local operator dashboard on `http://127.0.0.1:8787/` by default.
3. Click **Open operator dashboard** in the desktop app. A browser asks for the dashboard username and password.
4. Operators sign in with accounts created by `workflow_admin.py`.

The dashboard binds to loopback only. It is not exposed to the office LAN or the public internet. Do not change it to `0.0.0.0`; remote access needs a separately configured TLS reverse proxy and access controls.

### Requester SMS format

A whitelisted requester sends:

```text
LOC 9876543210
```

The target is the number after `LOC`. Only enabled allowlisted senders can create requests. Unknown senders are ignored. Malformed messages from allowed senders receive the correct format.

### Operator review and target consent

1. The request appears in **Incoming requests** with a request ID.
2. An operator selects the target's network, enters the assignment code (for example X/Y), and records the applicable case / authorisation reference.
3. The system sends a consent SMS to the target.
4. The target must reply from the same mobile number with exactly `YES REQUEST_ID` to consent, or `NO REQUEST_ID` to decline.
5. Only a valid `YES` from the target number moves the request into the existing operator-SMS workflow. A `NO`, an unapproved request or a non-allowlisted requester does not trigger a location query.
6. When a valid operator response is received and parsed, the result is queued to the original requester. The dashboard shows whether the gateway accepted the outgoing response.

The target's SMS reply provides a number-based consent confirmation, not cryptographic identity proof. It does not replace legal authority, organisational approval or the operator service's own access requirements. Operators must only act on requests with a valid, documented basis. The authorisation reference is audited but is not independently verified by the software.

### Workflow data and safety

- `workflow.db` contains requester/target numbers, consent records, account hashes, request status and audit history. Keep it private and back it up securely; it is excluded from Git and installers.
- The dashboard uses HTTP Basic authentication on loopback. Create named accounts instead of sharing a login.
- `YES`/`NO` replies must come from the target number stored on that request. Replies from other numbers are ignored.
- Outbound acknowledgements, consent requests and final replies share the configured daily SMS cap and inter-message delay with the legacy sender.
- If the gateway outcome is ambiguous, the outbox marks it `unknown` and does not automatically resend. Check the Android gateway's outgoing history before any manual retry.
- Operator routes must be configured with real, authorised values in `operators.csv`; example placeholders are deliberately not selectable in the dashboard.
- The legacy spreadsheet workflow remains available. Rows created by the new SMS request workflow are tagged with `request_id` and are managed from the operator dashboard, not manually deleted or resent in the spreadsheet grid.

---

## Daily use

### Option A: Desktop UI (recommended)

Double-click **`Start SMS Tool.bat`**.

1. **Operator routing**: check the format and service number for each operator.
2. **Connection**: click **Auto-detect phone**, type the gateway password, then click **Test connection**.
3. **Numbers to locate**: type the numbers, or use **Bulk add** to paste many at once, then click **Save numbers**.
   - **Fetch operators**: fills in the operator for every row (optional, because the backend does this too).
   - **Copy CSV / Download CSV**: export the results.
4. **Run**: click **Start**. Locations fill in live as replies arrive. Keep the app running while you wait.

### Option B: Command line

```bash
python sms_tool.py
```

Put numbers in the `mobile` column of `messages.csv`, then save and **close the file in Excel**. The tool can't write while Excel has the file open. It checks the file every 30 s, sends to new rows 15 s apart, and fills in replies as they arrive. Press **Ctrl+C** to stop.

### `messages.csv` columns

| column | filled by | meaning |
|---|---|---|
| `mobile` | **you** | number to locate, e.g. `9876543210` or `+919876543210` |
| `operator` | tool / you | current operator |
| `target_num` | tool | service number the request was sent to |
| `message` | tool | request text actually sent |
| `status` | tool | empty → `sent` → `replied` (or `error: …`) |
| `sent_at` / `reply_at` | tool | timestamps |
| `reply` | tool | full reply text |
| `lat` / `long` / `maps_link` | tool | parsed location |

Only `mobile` is required. Missing columns are added automatically. The Python command-line backend supports CSV and XLSX. The Electron desktop grid currently edits CSV only; set `"file_path": "messages.csv"` when using the desktop grid. An XLSX file is not converted or overwritten by the Electron UI.

---

## Configuration (`config.json`)

| key | default | meaning |
|---|---|---|
| `gateway.host` / `port` | — / `8080` | Phone's IP and port, as shown in the app |
| `gateway.username` / `password` | `sms` / — | Credentials shown in the app |
| `webhook.port` | `8090` | Port the HTTPS reply listener uses on the PC |
| `use_webhook` | `false` | Enables optional HTTPS webhook notifications. Inbox polling remains active either way. |
| `webhook_signing_key` | empty | Required to start optional webhook mode. Set the same strong secret in the Android app; unsigned requests are rejected. |
| `inbox_poll_seconds` | `15` | How often the inbox is polled |
| `send_delay_seconds` | `15` | Gap between sends, so the carrier doesn't see a burst |
| `daily_send_limit` | `90` | Stops sending before the SIM's daily SMS cap |
| `file_path` | `messages.csv` | Data file (`.csv` or `.xlsx`) |
| `workflow.enabled` | `true` | Starts the local operator dashboard and SMS request workflow |
| `workflow.host` | `127.0.0.1` | Loopback-only bind address; remote binding is intentionally rejected |
| `workflow.port` | `8787` | Local dashboard port |
| `workflow.request_keyword` | `LOC` | Prefix for incoming request SMS, e.g. `LOC 9876543210` |
| `workflow.response_template` | see example | Final SMS template; supports `{request_id}`, `{assignment_code}`, `{maps_link}`, `{lat}`, `{long}` and request fields |

---

## Troubleshooting

| Problem | Fix |
|---|---|
| **Test connection fails / 401** | The phone's IP or password changed. Auto-detect again and copy the new password from the app. |
| **Rows stuck on `sent`, but the reply is in the phone's Messages app** | The gateway app didn't capture it. Set battery to Unrestricted, turn on auto-start, turn off RCS, keep the server **Online** and the phone on charge. See <https://dontkillmyapp.com> for your phone brand. |
| **"Pending" in the app's Outgoing tab** | The carrier didn't return a delivery report. The SMS was still sent. |
| **Reply arrived but no row was updated** | Check `unmatched_replies.log` for the timestamp and masked sender. Message bodies are intentionally omitted from routine logs. |
| **Can't save `messages.csv`** | Close it in Excel. |
| **Webhook not receiving** | Check the TLS certificate, configured signing key and Windows firewall. Inbox polling remains the fallback; set `use_webhook: false` to disable webhook mode. |
| **Check one send end-to-end** | `python diag_send.py 9876543210 "test"` |

### Sending limits and recovery

- `daily_send_limit` is a local safety cap. Its counter is persisted across application restarts and resets at local midnight. Follow the carrier and service provider's actual terms; the configured number is not a statement of the carrier's allowed volume.
- Keep the tool running for live updates. Inbox polling reads the gateway's stored inbox on startup and after temporary network outages, subject to the messages still being available in the Android app's inbox.
- A row with an `unknown:` submission status means the connection failed after the request may have reached the phone. Check the gateway's outgoing-message history before using Resend; automatic retry is intentionally avoided to prevent duplicate SMS.
- A workflow SMS in `unknown` outbox status has the same rule: verify the gateway history before considering another send.

---

## Building a Windows installer

```powershell
cd electron
npm run dist          # → electron/dist/LocationAutomate-Setup-<version>.exe
```

or, for a portable zip that includes the Electron runtime:

```powershell
powershell -ExecutionPolicy Bypass -File build_installer.ps1
```

The Windows installer uses the example configuration and operator template. It does not include real gateway credentials, live message files, TLS certificates or private keys. Configure the phone connection and operator routes on the destination PC. Webhook certificates are machine/IP-specific and should be generated on that PC only if optional webhook mode is enabled.

---

## SMS log privacy

Routine console and webhook logs mask mobile numbers and omit incoming SMS bodies. Location coordinates are stored in the protected project data file/database as needed by the workflow, but are not printed in routine logs. The unmatched-reply log stores only the timestamp, masked sender and a placeholder, not raw SMS text.

## License

MIT
