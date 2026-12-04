# Location Automate

Send operator location-request SMS messages for a list of mobile numbers from your PC, through an Android phone. Each operator's reply comes back to the PC, and the latitude, longitude and Google Maps link are written into a spreadsheet.

You type the mobile numbers. The tool does everything else:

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
- The **phone** runs the free, open-source app [SMS Gateway for Android](https://sms-gate.app). The app turns the phone into a small local SMS server that the PC can use over Wi-Fi.
- **Replies are matched by content.** The reply comes from the operator's service number, not from the number being located. The tool finds the queried number in the reply text (`MOB 91…` / `MSISDN 91…`) and matches it to the oldest waiting row with the same last 10 digits.

### Status of a row

```
(empty) ──send──▶ sent ──reply with location──▶ replied
                    └──▶ error: … / no route …
```

A row stays **`sent`** until a reply that **contains a location** arrives. Acknowledgement messages such as "Request received" do not change the status.

---

## Project structure

| File | What it is |
|---|---|
| `sms_tool.py` | Main backend. Sends requests, polls the inbox or listens on the webhook, parses replies and writes to the CSV/XLSX. |
| `operator_lookup.py` | MNP-aware operator lookup. Can also be run alone: `python operator_lookup.py 9876543210` |
| `setup_webhook.py` | Issues the HTTPS certificate for this PC's IP and registers the webhook with the phone. |
| `diag_send.py` | Diagnostic: sends one test SMS and shows its real delivery state. |
| `create_sample.py` | Creates an empty `messages.csv` (or `.xlsx`) with the right columns. |
| `electron/` | Desktop UI (Electron). Point-and-click front end for the same backend. |
| `config.example.json` | Template for `config.json` (gateway IP and password, limits). |
| `operators.example.csv` | Template for `operators.csv` (operator → request format + service number). |
| `Start SMS Tool.bat` | Double-click launcher for the desktop UI. |
| `Fix Replies (run once per PC).bat` | Runs `setup_webhook.py`. Needed once per PC, or again when the PC's IP changes. |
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
npm install
cd ..
```

### 2. Create your local config files

These files hold private data, so they are **not in the repo**. Create them from the templates:

```bash
copy config.example.json config.json
copy operators.example.csv operators.csv
python create_sample.py            # creates an empty messages.csv
```

Then edit **`operators.csv`** and put in the real service number for each operator:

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

### 4. Enable replies on this PC (one time per PC)

Right-click **`Fix Replies (run once per PC).bat`** → **Run as administrator**.
It does two things:
- Opens firewall port **8090**.
- Issues an HTTPS certificate for this PC's IP. The gateway only sends webhooks over HTTPS.

Run it again if the PC's IP changes.

(If `use_webhook` is `false` in `config.json`, the default, the tool polls the phone's inbox instead. In that case this step is optional.)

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

Only `mobile` is required. Missing columns are added automatically. To use Excel instead of CSV, set `"file_path": "messages.xlsx"` in `config.json`.

---

## Configuration (`config.json`)

| key | default | meaning |
|---|---|---|
| `gateway.host` / `port` | — / `8080` | Phone's IP and port, as shown in the app |
| `gateway.username` / `password` | `sms` / — | Credentials shown in the app |
| `webhook.port` | `8090` | Port the HTTPS reply listener uses on the PC |
| `use_webhook` | `false` | `true` = phone pushes replies; `false` = PC polls the inbox |
| `inbox_poll_seconds` | `15` | How often the inbox is polled |
| `send_delay_seconds` | `15` | Gap between sends, so the carrier doesn't see a burst |
| `daily_send_limit` | `90` | Stops sending before the SIM's daily SMS cap |
| `file_path` | `messages.csv` | Data file (`.csv` or `.xlsx`) |

---

## Troubleshooting

| Problem | Fix |
|---|---|
| **Test connection fails / 401** | The phone's IP or password changed. Auto-detect again and copy the new password from the app. |
| **Rows stuck on `sent`, but the reply is in the phone's Messages app** | The gateway app didn't capture it. Set battery to Unrestricted, turn on auto-start, turn off RCS, keep the server **Online** and the phone on charge. See <https://dontkillmyapp.com> for your phone brand. |
| **"Pending" in the app's Outgoing tab** | The carrier didn't return a delivery report. The SMS was still sent. |
| **Reply arrived but no row was updated** | Check `unmatched_replies.log`. The reply didn't contain a number that matches a waiting row. |
| **Can't save `messages.csv`** | Close it in Excel. |
| **Webhook not receiving** | Run `Fix Replies (run once per PC).bat` as admin, or set `use_webhook: false` to use polling. |
| **Check one send end-to-end** | `python diag_send.py 9876543210 "test"` |

### Limits (India)

- Many prepaid plans allow about **100 SMS per day per SIM**. Going over can get the SIM flagged. `daily_send_limit` (default 90) protects against this. For more volume, use 2+ SIMs or phones.
- Replies are only captured **while the tool is running**. In webhook mode, the gateway retries for about 2 days, so late replies are still recorded the next time you start the tool.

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

The build includes `operators.csv`, `server.crt` and `server.key`, so create them (steps 2 and 4) before you build.

---

## License

MIT
