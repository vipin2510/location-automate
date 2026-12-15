"""Operator-routed location-request automation over SMS Gateway for Android.

Workflow (one row = one mobile number to locate):
  1. Read each row's `mobile` from a CSV/XLSX file (picked by the extension of
     `file_path` in config.json).
  2. Find that number's CURRENT operator (column `operator`, or an MNP-aware
     HLR lookup if blank).
  3. Look the operator up in operators.csv to get its message `format` and the
     `target_num` (the gateway/service number the request is sent TO).
  4. Build the request message by substituting the 91-prefixed mobile into the
     format (e.g. "CEL 919876543210") and send it to target_num.
  5. Listen on a local HTTPS webhook for the operator's reply. The reply comes
     FROM the service number and CONTAINS the queried mobile (e.g. "MOB 91..."
     / "MSISDN 91..."), so each reply is matched back to its row by that number
     and the location (lat/long + maps link) is parsed out of it.

Run:  python sms_tool.py
Stop: Ctrl+C  (replies are only captured while this is running)
"""

import csv
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

from operator_lookup import lookup as lookup_operator

BASE_DIR = Path(__file__).resolve().parent
CONFIG = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))

GATEWAY = CONFIG["gateway"]
# Connection mode: "local" talks to the phone's own Local Server over Wi-Fi
# (http://<phone-ip>:<port>); "cloud" talks to the hosted SMS-Gate API using the
# cloud account credentials. Both expose the same 3rdparty endpoints we use.
GATEWAY_MODE = str(GATEWAY.get("mode", "local")).strip().lower()


def _normalize_cloud_url(raw):
    """Correct the cloud base URL. The hosted SMS-Gate cloud always lives at
    https://api.sms-gate.app/3rdparty/v1 on the default TLS port (443); the
    app's screen can read like 'api.sms-gate.app:433', a mistyped 443 that
    points at a dead port and only times out. For that known host we ignore
    any port/path and use the canonical base. Other hosts pass through."""
    from urllib.parse import urlparse
    default = "https://api.sms-gate.app/3rdparty/v1"
    s = str(raw or "").strip()
    if not s:
        return default
    u = urlparse(s if "://" in s else "https://" + s)
    if u.hostname == "api.sms-gate.app":
        return default
    return s.rstrip("/")


if GATEWAY_MODE == "cloud":
    GATEWAY_URL = _normalize_cloud_url(GATEWAY.get("cloud_url"))
else:
    GATEWAY_URL = f"http://{GATEWAY['host']}:{GATEWAY['port']}"
AUTH = (GATEWAY["username"], GATEWAY["password"])
WEBHOOK_PORT = CONFIG["webhook"]["port"]
DATA_PATH = (BASE_DIR / (CONFIG.get("file_path") or CONFIG["xlsx_path"])).resolve()
IS_CSV = DATA_PATH.suffix.lower() == ".csv"
OPERATORS_PATH = (BASE_DIR / CONFIG.get("operators_path", "operators.csv")).resolve()
SEND_DELAY = CONFIG.get("send_delay_seconds", 15)
DAILY_LIMIT = CONFIG.get("daily_send_limit", 90)
POLL_SECONDS = CONFIG.get("rescan_seconds", 30)
COUNTRY_CODE = str(CONFIG.get("country_code", "91"))

# How replies are captured:
#  - Inbox polling (default): we GET the gateway's /inbox over the SAME outbound,
#    authenticated connection that sending uses. No inbound cert or firewall is
#    needed, and after any downtime it catches up on every message the phone
#    received while we were offline. This is the reliable path.
#  - Webhook (opt-in): the phone PUSHES each SMS to us over HTTPS. Faster, but
#    fragile - it needs a TLS cert valid for THIS PC's IP and an open port - so
#    it is off unless "use_webhook": true is set in config.json.
INBOX_POLL_SECONDS = CONFIG.get("inbox_poll_seconds", 15)
USE_WEBHOOK = bool(CONFIG.get("use_webhook", False))
SEEN_INBOX_PATH = BASE_DIR / "seen_inbox.json"

# The gateway only accepts https:// webhook URLs, so the listener serves TLS
# with a certificate issued by the SMS Gate CA for this PC's LAN IP.
CERT_FILE = BASE_DIR / CONFIG["webhook"].get("certfile", "server.crt")
KEY_FILE = BASE_DIR / CONFIG["webhook"].get("keyfile", "server.key")

# Row 1 must contain these (case-insensitive, any order). Only `mobile` is
# user-supplied; the rest are filled in by this tool.
REQUIRED_HEADERS = ["mobile"]
HEADERS = [
    "mobile", "operator", "target_num", "message", "status", "sent_at",
    "reply", "reply_at", "lat", "long", "maps_link",
]

# HLR lookups return brand names; map each to the key used in operators.csv.
OPERATOR_ALIASES = {
    "jio": "jio", "reliance jio": "jio",
    "airtel": "airtel", "bharti airtel": "airtel",
    "vi": "idea", "vodafone": "idea", "idea": "idea",
    "vodafone idea": "idea", "vodafone-idea": "idea",
    "bsnl": "bsnl",
}

table_lock = threading.Lock()
rows = []        # list of dicts keyed by HEADERS; rows[0] is file row 2
dirty = False    # in-memory changes that could not be saved to disk yet
sent_count = 0
operators = {}   # operator key -> {"format": str, "target_num": str}
_wb = None       # xlsx only: keep the workbook so formatting survives saves
_col = {}        # xlsx only: header -> column index
seen_inbox_ids = set()    # gateway inbox message ids already processed
seen_file_existed = False  # was seen_inbox.json present at startup?
inbox_online = True        # last known gateway reachability (for clean logs)


# Windows consoles/pipes default to cp1252, which can't encode characters that
# operator replies (or our own status lines) may contain. Force UTF-8 so a stray
# character can never crash the backend mid-run.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def log(msg):
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        enc = (sys.stdout.encoding or "ascii")
        print(line.encode(enc, "replace").decode(enc), flush=True)


def normalize(number):
    """Compare/identify phone numbers by their last 10 digits."""
    digits = re.sub(r"\D", "", str(number or ""))
    return digits[-10:]


def load_operators():
    """Load the operator routing table (operator -> format + target number)."""
    global operators
    if not OPERATORS_PATH.exists():
        sys.exit(f"ERROR: {OPERATORS_PATH.name} not found. It must list "
                 f"operator,format,target_num for each network.")
    table = {}
    with open(OPERATORS_PATH, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            key = (r.get("operator") or "").strip().lower()
            if not key:
                continue
            table[key] = {
                "format": (r.get("format") or "{num}").strip() or "{num}",
                "target_num": re.sub(r"\D", "", r.get("target_num") or ""),
            }
    if not table:
        sys.exit(f"ERROR: {OPERATORS_PATH.name} has no operator rows.")
    operators = table
    log(f"Loaded {len(operators)} operator route(s): {', '.join(sorted(operators))}")


def route_for(operator_name):
    """Resolve an operator brand name to its routing entry (or None)."""
    key = (operator_name or "").strip().lower()
    key = OPERATOR_ALIASES.get(key, key)
    return operators.get(key)


def check_headers(names):
    missing = [h for h in REQUIRED_HEADERS if h not in names]
    if missing:
        sys.exit(f"ERROR: {DATA_PATH.name} is missing header columns: {missing}. "
                 f"Row 1 must contain at least: {REQUIRED_HEADERS}")


def load_table():
    """(Re)load all rows from disk. Caller must hold table_lock."""
    global rows, _wb, _col
    if IS_CSV:
        with open(DATA_PATH, newline="", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            try:
                names = [h.strip().lower() for h in next(reader)]
            except StopIteration:
                sys.exit(f"ERROR: {DATA_PATH.name} is empty - row 1 must contain {HEADERS}")
            check_headers(names)
            rows = []
            for raw in reader:
                raw += [""] * (len(names) - len(raw))
                row = {h: "" for h in HEADERS}
                for i, n in enumerate(names):
                    if n in HEADERS:
                        row[n] = raw[i].strip()
                if any(row.values()):
                    rows.append(row)
    else:
        from openpyxl import load_workbook
        _wb = load_workbook(DATA_PATH)
        ws = _wb.active
        _col = {str(c.value).strip().lower(): i
                for i, c in enumerate(ws[1], start=1) if c.value}
        check_headers(_col)
        rows = [{h: (ws.cell(row=r, column=_col[h]).value or "" if h in _col else "")
                 for h in HEADERS}
                for r in range(2, ws.max_row + 1)]


def save_table():
    """Write all rows back to disk, retrying if the file is open in Excel."""
    global dirty
    for attempt in range(30):
        try:
            if IS_CSV:
                tmp = DATA_PATH.with_name(DATA_PATH.name + ".tmp")
                with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
                    writer = csv.writer(f)
                    writer.writerow(HEADERS)
                    for row in rows:
                        writer.writerow([row.get(h, "") for h in HEADERS])
                os.replace(tmp, DATA_PATH)
            else:
                ws = _wb.active
                for i, row in enumerate(rows, start=2):
                    for h in HEADERS:
                        if h in _col:
                            ws.cell(row=i, column=_col[h]).value = row.get(h) or None
                _wb.save(DATA_PATH)
            dirty = False
            return
        except PermissionError:
            if attempt == 0:
                log(f"WARNING: cannot save {DATA_PATH.name} - close it in Excel! Retrying...")
            time.sleep(2)
    dirty = True
    log("ERROR: gave up saving after 60s. Data is held in memory "
        "until the next successful save.")


def send_sms(numbers, text):
    resp = requests.post(
        f"{GATEWAY_URL}/message",
        auth=AUTH,
        json={"textMessage": {"text": text}, "phoneNumbers": numbers},
        timeout=30,
    )
    resp.raise_for_status()


def resolve_operator(mobile, row):
    """Return the operator name for `mobile`, looking it up if the row is blank."""
    op = (row.get("operator") or "").strip()
    if op:
        log(f"    operator: {op} (from file)")
        return op
    log(f"    operator: blank - looking up current network (MNP-aware HLR)...")
    try:
        op = (lookup_operator(mobile) or {}).get("operator") or ""
    except Exception as e:
        log(f"    operator lookup FAILED for {mobile}: {e}")
        op = ""
    if op:
        log(f"    operator: {op} (looked up)")
    else:
        log(f"    operator: could not be determined")
    row["operator"] = op
    return op


def build_message(fmt, mobile):
    """Substitute the country-coded mobile into the operator's format string."""
    num = COUNTRY_CODE + normalize(mobile)
    if "{num}" in fmt:
        return fmt.replace("{num}", num)
    return f"{fmt} {num}".strip()


def sender_pass():
    """Reload the file (to pick up new rows) and send any pending requests."""
    global sent_count
    with table_lock:
        if not dirty:  # never reload over unsaved replies
            load_table()
        pending = [i for i, row in enumerate(rows)
                   if row.get("mobile") and not row.get("status")]

    if not pending:
        return
    log(f"{len(pending)} pending number(s) to locate: rows {[i + 2 for i in pending]}.")

    for i in pending:
        if sent_count >= DAILY_LIMIT:
            log(f"Daily send limit ({DAILY_LIMIT}) reached - remaining rows stay pending.")
            return
        with table_lock:
            row = rows[i]
            mobile = str(row.get("mobile") or "").strip()
            log(f"Row {i + 2}: processing {mobile} ...")
            operator = resolve_operator(mobile, row)
            route = route_for(operator)
            if not route:
                row["status"] = (f"no route for operator '{operator}'"
                                 if operator else "operator unknown")
                save_table()
                log(f"Row {i + 2}: SKIPPED - {row['status']} ({mobile}). "
                    f"Set the operator in operators.csv, then use Resend.")
                continue
            target = COUNTRY_CODE + normalize(route["target_num"])
            text = build_message(route["format"], mobile)
            row["target_num"] = route["target_num"]
            row["message"] = text
            log(f"    request : '{text}'")
            log(f"    send to : +{target} ({operator} service number)")

        try:
            log(f"Row {i + 2}: sending SMS via gateway ...")
            send_sms(["+" + target], text)
            sent_count += 1
            with table_lock:
                row["status"] = "sent"
                row["sent_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                save_table()
            log(f"Row {i + 2}: SENT OK - status=sent. Now waiting for the operator's "
                f"reply on this number ({sent_count}/{DAILY_LIMIT} sent today).")
        except requests.RequestException as e:
            with table_lock:
                row["status"] = f"error: {e}"
                save_table()
            log(f"Row {i + 2}: SEND FAILED - {e}")
        time.sleep(SEND_DELAY)


def parse_location(text):
    """Pull (lat, long, maps_link) out of an operator's reply, if present."""
    m = re.search(r"https?://maps\.google\.com/maps\?q=(-?\d+\.\d+),(-?\d+\.\d+)", text)
    if m:
        return m.group(1), m.group(2), m.group(0)
    lat = re.search(r"Lat[.\s:]*(-?\d+\.\d+)", text, re.I)
    lng = re.search(r"Long[.\s:]*(-?\d+\.\d+)", text, re.I)
    return (lat.group(1) if lat else "",
            lng.group(1) if lng else "",
            "")


def queried_numbers(text):
    """Candidate queried mobiles in a reply, best guess first.

    Operators echo the located number after MOB/MSISDN; fall back to scanning
    every 10-13 digit run so an odd format still matches a pending row.
    """
    cands = []
    m = re.search(r"(?:MOB|MSISDN)\s*[:\-]?\s*(\d{10,13})", text, re.I)
    if m:
        cands.append(m.group(1)[-10:])
    flat = re.sub(r"[\s\-]", "", text)
    cands += [n[-10:] for n in re.findall(r"\d{10,13}", flat)]
    seen, ordered = set(), []
    for c in cands:
        if c not in seen:
            seen.add(c)
            ordered.append(c)
    return ordered


def record_reply(sender, text, received_at, quiet=False):
    """Match a reply to its row by the queried number echoed inside the text.

    Operators often answer a single request with MORE THAN ONE SMS - an
    acknowledgement ("Received Request for ..."), a network-info SMS
    ("MSISDN ... IMSI ...") and the actual location ("... Lat .. Long ..").
    So a row may receive several replies: each is appended, and the row is only
    marked 'replied' once a LOCATION has actually been captured - until then it
    honestly stays 'sent' (waiting), even if an ack/network SMS already arrived.

    quiet=True suppresses the per-message and unmatched logging (used when
    scanning the existing inbox backlog on first run, to avoid log spam).
    """
    lat, lng, link = parse_location(text)
    cands = queried_numbers(text)
    if not quiet:
        has_loc = "yes" if lat else "no location in this SMS"
        log(f"Reply from {sender}: numbers seen={cands or '[]'}, location={has_loc}.")

    with table_lock:
        for cand in cands:
            # Pick the row this reply belongs to. The same number may have been
            # queried more than once, so among the rows already sent/replied for
            # it we prefer ones still awaiting their first reply, and within that
            # pick the MOST RECENTLY sent (latest sent_at) - that's the request
            # this reply is answering. A follow-up SMS then lands on that row too.
            matches = [i for i, row in enumerate(rows)
                       if str(row.get("status") or "").lower().startswith(("sent", "replied"))
                       and normalize(row.get("mobile")) == cand]
            if not matches:
                continue
            awaiting = [i for i in matches if not rows[i].get("reply")]
            pool = awaiting or matches
            target_idx = max(pool, key=lambda i: str(rows[i].get("sent_at") or ""))

            row = rows[target_idx]
            first = not row.get("reply")
            changed = False
            if first:
                row["reply"] = text
                changed = True
            elif text.strip() not in row["reply"]:
                row["reply"] = row["reply"].rstrip() + "\n--- next SMS ---\n" + text
                changed = True
            filled_loc = False
            if lat and not row.get("lat"):
                row["lat"], row["long"], row["maps_link"] = lat, lng, link
                filled_loc = True
                changed = True
            if not changed:
                # Same reply already recorded (e.g. seen via both inbox poll and
                # webhook) - nothing to do, don't re-save or re-log.
                return True
            row["reply_at"] = received_at
            # Only call it 'replied' once we actually have a LOCATION. A bare
            # acknowledgement or network-info SMS keeps the row 'sent' so the UI
            # honestly shows it is still waiting for the location to come back.
            has_loc = bool(row.get("lat"))
            if has_loc:
                row["status"] = "replied"
            save_table()

            kind = "reply" if first else "follow-up SMS"
            if has_loc:
                detail = (f"location {row['lat']},{row['long']} "
                          + ("(just decoded)" if filled_loc else "(already had it)")
                          + " -> status=replied")
            else:
                detail = ("no location in it yet -> status stays 'sent' "
                          "(still waiting for the location SMS)")
            log(f"Row {target_idx + 2}: {kind} for {cand}: {detail}")
            return True

    if not quiet:
        log(f"UNMATCHED reply from {sender}: none of the numbers {cands or '[]'} match "
            f"a row that was sent. Saved to unmatched_replies.log. Text: {text[:120]!r}")
        with open(BASE_DIR / "unmatched_replies.log", "a", encoding="utf-8") as f:
            f.write(f"{received_at}\t{sender}\t{text}\n")
    return False


def load_seen_inbox():
    """Remember which inbox messages were already processed (across restarts)."""
    global seen_inbox_ids, seen_file_existed
    if SEEN_INBOX_PATH.exists():
        seen_file_existed = True
        try:
            seen_inbox_ids = set(json.loads(SEEN_INBOX_PATH.read_text(encoding="utf-8")))
        except Exception:
            seen_inbox_ids = set()


def save_seen_inbox():
    try:
        # Bound the file - the most recent ids are all we need for dedup.
        ids = sorted(seen_inbox_ids)[-3000:]
        SEEN_INBOX_PATH.write_text(json.dumps(ids), encoding="utf-8")
    except Exception as e:
        log(f"Could not save the seen-inbox cache: {e}")


def fetch_inbox(limit=500):
    """Received SMS from the gateway, newest first (full text in 'contentPreview').

    limit is the gateway maximum (500) so a burst of replies between polls is
    never missed.
    """
    resp = requests.get(
        f"{GATEWAY_URL}/inbox",
        auth=AUTH,
        params={"type": "SMS", "limit": limit, "offset": 0},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json() or []


def poll_inbox():
    """Pull received SMS and process any not handled before.

    This is the dependable reply path: purely OUTBOUND (the same connection
    sending uses), so it needs no inbound webhook cert/firewall, and after the
    PC or phone has been offline it automatically catches up on everything that
    arrived meanwhile - the phone keeps its inbox.
    """
    global inbox_online, seen_file_existed
    try:
        messages = fetch_inbox()
    except requests.RequestException as e:
        if inbox_online:
            log(f"Inbox unreachable - will retry and sync when back online ({e}).")
            inbox_online = False
        return
    if not inbox_online:
        log("Inbox reachable again - syncing messages that arrived while offline.")
        inbox_online = True

    new = [m for m in messages if m.get("id") and m["id"] not in seen_inbox_ids]
    if not new:
        return
    # Oldest first so multi-part replies are recorded in arrival order.
    new.sort(key=lambda m: str(m.get("createdAt") or ""))

    # First ever run: scan the existing inbox QUIETLY so any reply that arrived
    # before the tool started still fills its pending row (this is what fixes
    # rows stuck on 'sent'), without dumping every old message to the log.
    initial = not seen_file_existed
    if initial:
        seen_file_existed = True
        log(f"First run: scanning {len(new)} existing inbox message(s) to fill any "
            f"replies that arrived earlier...")
    else:
        log(f"Inbox: {len(new)} new message(s) received.")

    for m in new:
        sender = m.get("sender") or m.get("phoneNumber") or ""
        text = m.get("contentPreview") or m.get("message") or ""
        at = m.get("createdAt") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not initial:
            log(f"  <- SMS from {sender} @ {at}: {text[:160]!r}")
        try:
            record_reply(sender, text, at, quiet=initial)
        except Exception as e:
            log(f"  error processing inbox message {m.get('id')}: {e}")
        seen_inbox_ids.add(m["id"])
    save_seen_inbox()
    if initial:
        log("First-run inbox scan complete.")


def inbox_loop():
    """Background poller: capture replies via the gateway inbox forever."""
    while True:
        poll_inbox()
        time.sleep(INBOX_POLL_SECONDS)


class WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        # Acknowledge immediately so the gateway never retries
        self.send_response(200)
        self.end_headers()
        try:
            data = json.loads(body)
            if data.get("event") != "sms:received":
                return
            p = data.get("payload", {})
            sender = p.get("sender") or p.get("phoneNumber") or ""
            text = p.get("message") or ""
            received_at = p.get("receivedAt") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            log(f"Incoming SMS from {sender}: {text[:160]!r}")
            record_reply(sender, text, received_at)
        except Exception as e:
            log(f"Webhook parse error: {e} body={body[:300]!r}")

    def log_message(self, *args):
        pass  # silence default request logging


def my_lan_ip():
    """Pick the local IP the phone can reach us on."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((GATEWAY["host"], GATEWAY["port"]))
        return s.getsockname()[0]
    finally:
        s.close()


def register_webhook():
    url = f"https://{my_lan_ip()}:{WEBHOOK_PORT}/webhook"
    resp = requests.post(
        f"{GATEWAY_URL}/webhooks",
        auth=AUTH,
        json={"id": "location-sms-tool", "url": url, "event": "sms:received"},
        timeout=30,
    )
    if resp.status_code >= 400:
        sys.exit(f"ERROR: webhook registration failed ({resp.status_code}): {resp.text}\n"
                 f"Check gateway credentials in config.json and that the phone is Online.")
    log(f"Webhook registered: incoming SMS will be pushed to {url}")


def start_webhook():
    """Optionally also run the inbound HTTPS webhook (instant delivery).

    Non-fatal: if the TLS cert/port aren't usable we just log it and rely on
    inbox polling, which captures the same replies.
    """
    if GATEWAY_MODE == "cloud":
        log("Webhook enabled but mode is 'cloud' - the LAN webhook listener isn't "
            "reachable from the hosted gateway. Using inbox polling instead.")
        return
    if not (CERT_FILE.exists() and KEY_FILE.exists()):
        log(f"Webhook enabled in config but {CERT_FILE.name}/{KEY_FILE.name} are "
            f"missing - run setup_webhook.py to issue them. Using inbox polling.")
        return
    try:
        register_webhook()
        server = ThreadingHTTPServer(("0.0.0.0", WEBHOOK_PORT), WebhookHandler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=CERT_FILE, keyfile=KEY_FILE)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log(f"Webhook listener running with TLS on port {WEBHOOK_PORT}.")
    except Exception as e:
        log(f"Webhook could not start ({e}). Replies still arrive via inbox polling.")


def main():
    if not DATA_PATH.exists():
        sys.exit(f"ERROR: {DATA_PATH} not found. Run create_sample.py first.")
    load_operators()
    with table_lock:
        load_table()
    load_seen_inbox()

    # Verify the phone gateway is reachable before doing anything
    try:
        requests.get(f"{GATEWAY_URL}/health", auth=AUTH, timeout=10)
    except requests.RequestException as e:
        sys.exit(f"ERROR: cannot reach the phone gateway at {GATEWAY_URL} - {e}\n"
                 f"Is the app's Local Server 'Online' and the phone on the same Wi-Fi?")
    log(f"Gateway reachable at {GATEWAY_URL}")

    # Replies are captured by polling the gateway inbox (reliable, outbound-only).
    # The webhook is an optional faster path, off unless use_webhook is set.
    if USE_WEBHOOK:
        start_webhook()
    threading.Thread(target=inbox_loop, daemon=True).start()
    log(f"Reply capture: polling the gateway inbox every {INBOX_POLL_SECONDS}s "
        f"(outbound-only - no cert/firewall - and auto-syncs after any downtime).")

    log(f"Watching {DATA_PATH.name} - new numbers are sent within {POLL_SECONDS}s. Ctrl+C to stop.")
    try:
        while True:
            sender_pass()
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        log("Stopping. File is saved.")


if __name__ == "__main__":
    main()
