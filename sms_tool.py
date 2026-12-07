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
  5. Capture incoming replies through the Android gateway inbox (default),
     with optional HTTPS webhook notifications. Replies are matched back to
     their row by the queried mobile (e.g. "MOB 91..." / "MSISDN 91...").

Run:  python sms_tool.py
Stop: Ctrl+C  (replies are only captured while this is running)
"""

import csv
import hashlib
import hmac
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Formatter

import requests

from operator_lookup import lookup as lookup_operator
import workflow_store

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_CONFIG = {
    "gateway": {"host": "127.0.0.1", "port": 8080, "username": "sms", "password": ""},
    "webhook": {"port": 8090, "certfile": "server.crt", "keyfile": "server.key"},
    "file_path": "messages.csv",
    "operators_path": "operators.csv",
    "send_delay_seconds": 15,
    "daily_send_limit": 90,
    "rescan_seconds": 30,
    "inbox_poll_seconds": 15,
    "use_webhook": False,
    "country_code": "91",
    "workflow": {"enabled": True, "host": "127.0.0.1", "port": 8787, "request_keyword": "LOC"},
}


def _load_config_for_import():
    """Load config without making the module impossible to import in tests."""
    try:
        if not CONFIG_PATH.exists():
            return dict(DEFAULT_CONFIG), "config.json is missing"
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("top-level JSON value must be an object")
        merged = dict(DEFAULT_CONFIG)
        for key, value in raw.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
        return merged, None
    except Exception as exc:
        return dict(DEFAULT_CONFIG), f"could not read config.json: {exc}"


CONFIG, CONFIG_ERROR = _load_config_for_import()
GATEWAY = CONFIG.get("gateway") if isinstance(CONFIG.get("gateway"), dict) else DEFAULT_CONFIG["gateway"]
WEBHOOK_CONFIG = CONFIG.get("webhook") if isinstance(CONFIG.get("webhook"), dict) else DEFAULT_CONFIG["webhook"]

def _safe_number(value, default, cast):
    try:
        return cast(value)
    except (TypeError, ValueError, OverflowError):
        return cast(default)


GATEWAY_HOST = str(GATEWAY.get("host") or "").strip()
GATEWAY_PORT = _safe_number(GATEWAY.get("port", 8080), 8080, int)
GATEWAY_URL = f"http://{GATEWAY_HOST or '127.0.0.1'}:{GATEWAY_PORT}"
AUTH = (str(GATEWAY.get("username", "")), str(GATEWAY.get("password", "")))
WEBHOOK_PORT = _safe_number(WEBHOOK_CONFIG.get("port", 8090), 8090, int)
DATA_PATH = (BASE_DIR / str(CONFIG.get("file_path") or CONFIG.get("xlsx_path") or "messages.csv")).resolve()
IS_CSV = DATA_PATH.suffix.lower() == ".csv"
OPERATORS_PATH = (BASE_DIR / str(CONFIG.get("operators_path", "operators.csv"))).resolve()
SEND_DELAY = max(0.0, _safe_number(CONFIG.get("send_delay_seconds", 15), 15, float))
DAILY_LIMIT = max(1, _safe_number(CONFIG.get("daily_send_limit", 90), 90, int))
POLL_SECONDS = max(1.0, _safe_number(CONFIG.get("rescan_seconds", 30), 30, float))
COUNTRY_CODE = re.sub(r"\D", "", str(CONFIG.get("country_code", "91"))) or "91"

# How replies are captured:
#  - Inbox polling (default): we GET the gateway's /inbox over the SAME outbound,
#    authenticated connection that sending uses. No inbound cert or firewall is
#    needed, and after any downtime it catches up on every message the phone
#    received while we were offline. This is the reliable path.
#  - Webhook (opt-in): the phone PUSHES each SMS to us over HTTPS. Faster, but
#    fragile - it needs a TLS cert valid for THIS PC's IP and an open port - so
#    it is off unless "use_webhook": true is set in config.json.
INBOX_POLL_SECONDS = max(2.0, _safe_number(CONFIG.get("inbox_poll_seconds", 15), 15, float))
USE_WEBHOOK = CONFIG.get("use_webhook", False) is True
SEEN_INBOX_PATH = BASE_DIR / "seen_inbox.json"
SEND_STATE_PATH = BASE_DIR / "send_state.json"
MAX_SEEN_MESSAGES = 10000

# The gateway only accepts https:// webhook URLs, so the listener serves TLS
# with a certificate issued by the SMS Gate CA for this PC's LAN IP.
CERT_FILE = BASE_DIR / str(WEBHOOK_CONFIG.get("certfile", "server.crt"))
KEY_FILE = BASE_DIR / str(WEBHOOK_CONFIG.get("keyfile", "server.key"))
WEBHOOK_SIGNING_KEY = str(CONFIG.get("webhook_signing_key", "") or "")

# Row 1 must contain these (case-insensitive, any order). Only `mobile` is
# user-supplied; the rest are filled in by this tool.
REQUIRED_HEADERS = ["mobile"]
HEADERS = [
    "mobile", "operator", "target_num", "message", "status", "sent_at",
    "reply", "reply_at", "lat", "long", "maps_link",
    "request_id", "requester_mobile", "assignment_code",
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
send_quota_lock = threading.Lock()
gateway_send_lock = threading.Lock()
last_gateway_send_at = 0.0
rows = []        # list of dicts keyed by HEADERS; rows[0] is file row 2
dirty = False    # in-memory changes that could not be saved to disk yet
sent_count = 0
operators = {}   # operator key -> {"format": str, "target_num": str}
_operators_mtime_ns = None
_wb = None       # xlsx only: keep the workbook so formatting survives saves
_col = {}        # xlsx only: header -> column index
seen_inbox_ids = set()    # stable fingerprints of messages already processed
seen_inbox_order = deque()  # insertion order for bounded persistent deduplication
legacy_seen_ids = set()     # IDs from the pre-fingerprint cache format
seen_file_existed = False  # was seen_inbox.json present at startup?
inbox_failures = {}        # fingerprint -> consecutive processing failures
MAX_INBOX_FAILURES = 5
last_inbox_created_at = ""  # inclusive timestamp cursor for incremental inbox sync
sent_count_date = datetime.now().date().isoformat()
inbox_online = True        # last known gateway reachability (for clean logs)


# Windows consoles/pipes default to cp1252, which can't encode characters that
# operator replies (or our own status lines) may contain. Force UTF-8 so a stray
# character can never crash the backend mid-run.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def mask_phone_for_log(value):
    """Mask mobile numbers in routine logs; retain only the last four digits."""
    digits = re.sub(r"\D", "", str(value or ""))
    if not digits:
        return "[unknown]"
    return "***" + digits[-4:] if len(digits) >= 4 else "***"


def log(msg):
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        enc = (sys.stdout.encoding or "ascii")
        print(line.encode(enc, "replace").decode(enc), flush=True)


@contextmanager
def shared_file_lock(target_path, timeout=20):
    """Coordinate CSV writes with the Electron process through an exclusive lock file."""
    target = Path(target_path)
    lock_path = target.with_name(target.name + ".lock")
    token = f"{os.getpid()}:{uuid.uuid4().hex}"
    deadline = time.monotonic() + timeout
    acquired = False

    while not acquired:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as lock_file:
                lock_file.write(json.dumps({"pid": os.getpid(), "token": token, "created": time.time()}))
                lock_file.flush()
                os.fsync(lock_file.fileno())
            acquired = True
        except FileExistsError:
            # Recover a lock left behind by a crashed process. Never remove a
            # lock while its owner PID is still alive.
            try:
                state = json.loads(lock_path.read_text(encoding="utf-8"))
                pid = int(state.get("pid", 0))
                try:
                    os.kill(pid, 0)
                    owner_alive = True
                except ProcessLookupError:
                    owner_alive = False
                except PermissionError:
                    owner_alive = True
                if pid <= 0:
                    owner_alive = False
                if not owner_alive:
                    lock_path.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                try:
                    if time.time() - lock_path.stat().st_mtime > 300:
                        lock_path.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for {target.name} to finish saving in the other application")
            time.sleep(0.05)

    try:
        yield
    finally:
        try:
            state = json.loads(lock_path.read_text(encoding="utf-8"))
            if state.get("token") == token:
                lock_path.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError):
            pass


def validate_configuration():
    """Fail early with actionable messages instead of silently accepting bad config."""
    if CONFIG_ERROR:
        raise ValueError(CONFIG_ERROR)
    if "gateway" in CONFIG and not isinstance(CONFIG.get("gateway"), dict):
        raise ValueError("gateway must be a JSON object.")
    if "webhook" in CONFIG and not isinstance(CONFIG.get("webhook"), dict):
        raise ValueError("webhook must be a JSON object.")
    gateway = CONFIG.get("gateway") if isinstance(CONFIG.get("gateway"), dict) else {}
    webhook = CONFIG.get("webhook") if isinstance(CONFIG.get("webhook"), dict) else {}

    host = str(gateway.get("host") or "").strip()
    if not host or host in {"127.0.0.1", "localhost"}:
        raise ValueError("Set gateway.host in config.json to the Android phone's Local Server IP.")
    try:
        port = int(gateway.get("port", 8080))
    except (TypeError, ValueError):
        raise ValueError("gateway.port must be an integer between 1 and 65535.")
    if not 1 <= port <= 65535:
        raise ValueError("gateway.port must be an integer between 1 and 65535.")
    if not str(gateway.get("username", "")).strip():
        raise ValueError("gateway.username is missing from config.json.")
    if not str(gateway.get("password", "")):
        raise ValueError("gateway.password is empty. Copy the Local Server password from the Android app.")

    try:
        webhook_port = int(webhook.get("port", 8090))
    except (TypeError, ValueError):
        raise ValueError("webhook.port must be an integer between 1 and 65535.")
    if not 1 <= webhook_port <= 65535:
        raise ValueError("webhook.port must be an integer between 1 and 65535.")

    for key, default, minimum, cast in (
        ("send_delay_seconds", 15, 0, float),
        ("daily_send_limit", 90, 1, int),
        ("rescan_seconds", 30, 1, float),
        ("inbox_poll_seconds", 15, 2, float),
    ):
        try:
            value = cast(CONFIG.get(key, default))
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{key} must be a number greater than or equal to {minimum}.")
        if not (value >= minimum and value < float("inf")):
            raise ValueError(f"{key} must be a number greater than or equal to {minimum}.")

    if "use_webhook" in CONFIG and not isinstance(CONFIG["use_webhook"], bool):
        raise ValueError("use_webhook must be true or false (a JSON boolean).")
    if "webhook_signing_key" in CONFIG and not isinstance(CONFIG["webhook_signing_key"], str):
        raise ValueError("webhook_signing_key must be a string.")
    workflow_cfg = CONFIG.get("workflow", {})
    if not isinstance(workflow_cfg, dict):
        raise ValueError("workflow must be a JSON object.")
    if "enabled" in workflow_cfg and not isinstance(workflow_cfg["enabled"], bool):
        raise ValueError("workflow.enabled must be true or false.")
    if "request_keyword" in workflow_cfg and not re.fullmatch(r"[A-Za-z]{2,12}", str(workflow_cfg["request_keyword"])):
        raise ValueError("workflow.request_keyword must contain 2-12 letters.")
    try:
        workflow_port = int(workflow_cfg.get("port", 8787))
    except (TypeError, ValueError):
        raise ValueError("workflow.port must be an integer.")
    if not 1024 <= workflow_port <= 65535:
        raise ValueError("workflow.port must be between 1024 and 65535.")
    if workflow_cfg.get("host", "127.0.0.1") not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("workflow.host must be loopback; use a TLS reverse proxy for remote access.")
    response_template = workflow_cfg.get(
        "response_template",
        "Your request {request_id} is complete. Assignment: {assignment_code}. Map: {maps_link}",
    )
    if not isinstance(response_template, str) or not response_template.strip():
        raise ValueError("workflow.response_template must be a non-empty string.")
    allowed_template_fields = {
        "request_id", "requester_mobile", "target_mobile", "operator", "assignment_code",
        "authorization_ref", "lat", "long", "maps_link", "result_lat", "result_long",
    }
    try:
        template_fields = {name for _, name, _, _ in Formatter().parse(response_template) if name}
    except ValueError as exc:
        raise ValueError(f"workflow.response_template has invalid format syntax: {exc}") from exc
    unknown_fields = template_fields - allowed_template_fields
    if unknown_fields:
        raise ValueError("workflow.response_template contains unsupported field(s): " + ", ".join(sorted(unknown_fields)))
    for ttl_key in ("consent_ttl_hours", "result_ttl_hours"):
        if ttl_key in workflow_cfg:
            ttl = workflow_cfg[ttl_key]
            if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not 0 <= ttl <= 24 * 30:
                raise ValueError(f"workflow.{ttl_key} must be a number of hours between 0 (never expire) and 720.")
    if "strict_reply_sender" in workflow_cfg and not isinstance(workflow_cfg["strict_reply_sender"], bool):
        raise ValueError("workflow.strict_reply_sender must be true or false.")
    if "trusted_reply_senders" in workflow_cfg:
        trusted = workflow_cfg["trusted_reply_senders"]
        if not isinstance(trusted, list) or not all(isinstance(x, str) and x.strip() for x in trusted):
            raise ValueError("workflow.trusted_reply_senders must be a list of phone numbers or sender headers.")
    if DATA_PATH.suffix.lower() not in {".csv", ".xlsx"}:
        raise ValueError("file_path must point to a .csv or .xlsx file.")


def normalize(number):
    """Compare/identify phone numbers by their last 10 digits."""
    digits = re.sub(r"\D", "", str(number or ""))
    return digits[-10:]


def load_operators():
    """Load the operator routing table (operator -> format + target number)."""
    global operators, _operators_mtime_ns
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
    try:
        _operators_mtime_ns = OPERATORS_PATH.stat().st_mtime_ns
    except OSError:
        _operators_mtime_ns = None
    log(f"Loaded {len(operators)} operator route(s): {', '.join(sorted(operators))}")


def refresh_operators_if_changed():
    """Pick up operator-route edits made in Electron while the worker is running."""
    try:
        current_mtime = OPERATORS_PATH.stat().st_mtime_ns
    except OSError:
        return
    if current_mtime != _operators_mtime_ns:
        try:
            load_operators()
        except SystemExit as exc:
            log(f"WARNING: operator routing file could not be reloaded; keeping the previous routes. {exc}")


def route_for(operator_name):
    """Resolve an operator brand name to its routing entry (or None)."""
    key = (operator_name or "").strip().lower()
    key = OPERATOR_ALIASES.get(key, key)
    return operators.get(key)


def _workflow_cfg():
    cfg = CONFIG.get("workflow", {})
    return cfg if isinstance(cfg, dict) else {}


DEFAULT_RESPONSE_TEMPLATE = "Your request {request_id} is complete. Assignment: {assignment_code}. Map: {maps_link}"


def is_trusted_reply_sender(sender):
    """Is `sender` an operator service we are configured to accept results from?

    Location results for consented workflow requests are forwarded to a third
    party, so the SMS must come from a configured operator service number (or an
    alphanumeric sender header listed in workflow.trusted_reply_senders). Without
    this, anyone who can text the SIM a line like "MOB 91xxxxxxxxxx Lat 1 Long 2"
    could inject a fake location. Set workflow.strict_reply_sender=false only to
    diagnose an operator that replies from an unexpected number.
    """
    cfg = _workflow_cfg()
    if cfg.get("strict_reply_sender", True) is not True:
        return True
    extra = cfg.get("trusted_reply_senders") or []
    if not isinstance(extra, list):
        extra = []
    text = str(sender or "").strip()
    if re.search(r"[A-Za-z]", text):  # alphanumeric header, e.g. "AD-OPSVC"
        up = text.upper()
        core = up.split("-", 1)[1] if re.match(r"^[A-Z]{2}-", up) else up
        headers = {str(x).strip().upper() for x in extra if re.search(r"[A-Za-z]", str(x))}
        return up in headers or core in headers
    digits = normalize(text)
    if not digits:
        return False
    trusted = {normalize(r.get("target_num")) for r in operators.values() if r.get("target_num")}
    trusted |= {normalize(x) for x in extra if not re.search(r"[A-Za-z]", str(x)) and re.sub(r"\D", "", str(x))}
    return digits in trusted


def workflow_row_cleared(row):
    """Defence in depth: a workflow row may only be sent while the DB shows valid consent."""
    req = workflow_store.get_request(str(row.get("request_id") or ""))
    return bool(
        req and req["status"] in {"consent_confirmed", "queued"}
        and req.get("consent_reply") == "YES" and req.get("consent_confirmed_at")
        and normalize(req["target_mobile"]) == normalize(row.get("mobile"))
    )


def fail_workflow_row(row, reason):
    """A definite (never-sent) failure must release the request and tell the requester."""
    rid = str(row.get("request_id") or "")
    if rid:
        try:
            workflow_store.mark_request_failed(rid, reason)
        except Exception as exc:
            log(f"Workflow request {rid}: could not record failure ({exc}).")


def complete_workflow_row(row, lat, lng, link):
    """Record a location result; a state conflict must never wedge the inbox."""
    template = str(_workflow_cfg().get("response_template", DEFAULT_RESPONSE_TEMPLATE))
    try:
        workflow_store.mark_request_completed(
            row["request_id"], row.get("lat") or lat, row.get("long") or lng,
            row.get("maps_link") or link, template)
    except ValueError as exc:
        log(f"Workflow request {row['request_id']}: location stored in the result file but not forwarded ({exc}).")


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
                raw = list(raw) + [""] * max(0, len(names) - len(raw))
                row = {h: "" for h in HEADERS}
                for i, n in enumerate(names[:len(raw)]):
                    if n in HEADERS:
                        row[n] = str(raw[i]).strip()
                if any(str(value).strip() for value in row.values()):
                    rows.append(row)
    else:
        from openpyxl import load_workbook
        _wb = load_workbook(DATA_PATH)
        ws = _wb.active
        _col = {str(c.value).strip().lower(): i
                for i, c in enumerate(ws[1], start=1) if c.value}
        check_headers(_col)
        # The documented contract is that only `mobile` is required. Add any
        # missing result columns so status/replies are actually persisted.
        next_col = ws.max_column + 1
        for header in HEADERS:
            if header not in _col:
                ws.cell(row=1, column=next_col).value = header
                _col[header] = next_col
                next_col += 1
        rows = []
        for r in range(2, ws.max_row + 1):
            row = {h: (ws.cell(row=r, column=_col[h]).value or "") for h in HEADERS}
            if any(str(value).strip() for value in row.values()):
                rows.append(row)


def save_table():
    """Persist the current table atomically while coordinating with Electron."""
    global dirty
    tmp = DATA_PATH.with_name(f"{DATA_PATH.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    for attempt in range(30):
        try:
            DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
            with shared_file_lock(DATA_PATH):
                if IS_CSV:
                    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
                        writer = csv.writer(f)
                        writer.writerow(HEADERS)
                        for row in rows:
                            writer.writerow([row.get(h, "") for h in HEADERS])
                        f.flush()
                        os.fsync(f.fileno())
                else:
                    _wb.save(tmp)
                os.replace(tmp, DATA_PATH)
            dirty = False
            return True
        except PermissionError:
            if attempt == 0:
                log(f"WARNING: cannot save {DATA_PATH.name} - close it in Excel! Retrying...")
            if attempt < 29:
                time.sleep(2)
        except Exception as exc:
            dirty = True
            log(f"ERROR: could not save {DATA_PATH.name}: {exc}")
            break
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    dirty = True
    log("ERROR: could not save the data file. Changes remain in memory until the next successful save.")
    return False


def send_sms(numbers, text):
    """Submit an SMS through the Android Local Server API.

    A successful HTTP response means accepted by the gateway, not confirmed
    delivery to the handset. Return the gateway body for diagnostics.
    """
    resp = requests.post(
        f"{GATEWAY_URL}/message",
        auth=AUTH,
        json={"textMessage": {"text": text}, "phoneNumbers": numbers},
        timeout=(5, 30),
    )
    resp.raise_for_status()
    if not resp.content:
        return {}
    try:
        payload = resp.json()
        return payload if isinstance(payload, dict) else {"response": payload}
    except ValueError:
        return {"response_text": resp.text[:500]}


def send_sms_rate_limited(numbers, text):
    """Serialize all SIM sends and apply the configured inter-message delay."""
    global last_gateway_send_at
    with gateway_send_lock:
        remaining = SEND_DELAY - (time.monotonic() - last_gateway_send_at)
        if last_gateway_send_at and remaining > 0:
            time.sleep(remaining)
        result = send_sms(numbers, text)
        last_gateway_send_at = time.monotonic()
        return result


def resolve_operator(mobile, row):
    """Return the operator name for `mobile`, looking it up if the row is blank."""
    op = (row.get("operator") or "").strip()
    if op:
        log(f"    operator: {op} (from file)")
        return op
    log("    operator: blank - looking up current network (MNP-aware HLR)...")
    try:
        op = (lookup_operator(mobile) or {}).get("operator") or ""
    except Exception as e:
        log(f"    operator lookup FAILED for {mask_phone_for_log(mobile)}: {e}")
        op = ""
    if op:
        log(f"    operator: {op} (looked up)")
    else:
        log("    operator: could not be determined")
    row["operator"] = op
    return op


def build_message(fmt, mobile):
    """Substitute the country-coded mobile into the operator's format string."""
    num = COUNTRY_CODE + normalize(mobile)
    if "{num}" in fmt:
        return fmt.replace("{num}", num)
    return f"{fmt} {num}".strip()


def load_daily_send_count():
    """Restore today's reserved-send count so restarts do not reset the limit."""
    global sent_count, sent_count_date
    today = datetime.now().date().isoformat()
    sent_count_date = today
    try:
        state = json.loads(SEND_STATE_PATH.read_text(encoding="utf-8"))
        if state.get("date") == today:
            sent_count = max(0, int(state.get("accepted_count", 0)))
        else:
            sent_count = 0
    except FileNotFoundError:
        sent_count = 0
    except Exception as exc:
        # A corrupted counter must not silently disable the configured daily cap.
        sent_count = DAILY_LIMIT
        log(f"ERROR: daily send counter is unreadable ({exc}); sending is paused for today. "
            "Inspect send_state.json before resetting it.")


def ensure_daily_send_date():
    """Reset the counter at local midnight, even when the app stays running."""
    global sent_count, sent_count_date
    today = datetime.now().date().isoformat()
    if sent_count_date != today:
        sent_count = 0
        sent_count_date = today
        save_daily_send_count()
        log("Daily SMS counter reset for the new local calendar day.")


def save_daily_send_count():
    payload = {
        "date": sent_count_date,
        "accepted_count": int(sent_count),
    }
    tmp = SEND_STATE_PATH.with_name(f"{SEND_STATE_PATH.name}.tmp.{os.getpid()}")
    try:
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, SEND_STATE_PATH)
        return True
    except OSError as exc:
        log(f"ERROR: could not persist daily SMS counter: {exc}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def reserve_daily_send_slot():
    """Durably reserve one shared SIM quota slot for any outbound SMS."""
    global sent_count
    with send_quota_lock:
        ensure_daily_send_date()
        if sent_count >= DAILY_LIMIT:
            return False
        sent_count += 1
        if not save_daily_send_count():
            sent_count -= 1
            return False
        return True


def release_daily_send_slot():
    """Release a reserved slot only when the gateway explicitly rejected it."""
    global sent_count
    with send_quota_lock:
        sent_count = max(0, sent_count - 1)
        save_daily_send_count()


def validated_mobile(raw):
    """Return the last ten digits for a valid Indian mobile number, else ''."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) == 10:
        return digits
    if digits.startswith(COUNTRY_CODE) and len(digits) == len(COUNTRY_CODE) + 10:
        return digits[-10:]
    return ""


def destination_e164(raw):
    """Normalize configured Indian SMS destinations without mangling E.164."""
    value = str(raw or "").strip()
    digits = re.sub(r"\D", "", value)
    if value.startswith("+") and 10 <= len(digits) <= 15:
        return "+" + digits
    if len(digits) == 10:
        return "+" + COUNTRY_CODE + digits
    if digits.startswith(COUNTRY_CODE) and len(digits) == len(COUNTRY_CODE) + 10:
        return "+" + digits
    if 11 <= len(digits) <= 15:
        return "+" + digits
    raise ValueError(f"service destination {value!r} is not a valid E.164 phone number")


def sender_pass():
    """Reload the file and send pending rows without automatic crash re-sends."""
    refresh_operators_if_changed()
    with table_lock:
        if not dirty:
            load_table()
        pending = [i for i, row in enumerate(rows)
                   if row.get("mobile") and not row.get("status")]

    if not pending:
        return
    log(f"{len(pending)} pending number(s) to process: rows {[i + 2 for i in pending]}.")

    for i in pending:
        ensure_daily_send_date()
        if sent_count >= DAILY_LIMIT:
            log(f"Daily send limit ({DAILY_LIMIT}) reached - remaining rows stay pending.")
            return

        with table_lock:
            if i >= len(rows):
                continue
            row = rows[i]
            if row.get("status"):
                continue
            if row.get("request_id") and not workflow_row_cleared(row):
                row["status"] = "blocked: workflow request has no valid target consent"
                save_table()
                log(f"Row {i + 2}: BLOCKED - workflow request is not in a consented state; nothing was sent.")
                continue
            mobile = str(row.get("mobile") or "").strip()
            normalized_mobile = validated_mobile(mobile)
            if not normalized_mobile:
                row["status"] = "error: invalid mobile number (expected 10 digits or country code + 10 digits)"
                save_table()
                fail_workflow_row(row, "invalid number")
                log(f"Row {i + 2}: SKIPPED - invalid mobile number {mask_phone_for_log(mobile)}.")
                continue
            row["mobile"] = mobile

        operator = resolve_operator(mobile, row)
        route = route_for(operator)
        if not route:
            with table_lock:
                row["status"] = (f"no route for operator '{operator}'" if operator else "operator unknown")
                save_table()
            fail_workflow_row(row, "no operator route")
            log(f"Row {i + 2}: SKIPPED - {row['status']} ({mask_phone_for_log(mobile)}). Set the operator in operators.csv, then use Resend.")
            continue

        try:
            target = destination_e164(route.get("target_num", ""))
        except ValueError as exc:
            with table_lock:
                row["status"] = f"error: {exc}"
                save_table()
            fail_workflow_row(row, "invalid operator service number")
            log(f"Row {i + 2}: SKIPPED - {exc}")
            continue

        text = build_message(route["format"], mobile)
        with table_lock:
            # Persist an in-flight marker BEFORE sending. If the process crashes
            # after gateway acceptance, it will not blindly submit the same SMS
            # again on restart. Ambiguous rows require manual gateway inspection.
            row["target_num"] = route["target_num"]
            row["message"] = text
            row["status"] = "sending (verify gateway before retry if interrupted)"
            if not save_table():
                log(f"Row {i + 2}: not sent because the workbook could not be saved.")
                continue

        # Reserve the quota slot durably before making the network request. If
        # the app crashes after the gateway accepted the SMS, the daily cap will
        # still count that attempt after restart.
        if not reserve_daily_send_slot():
            with table_lock:
                row["status"] = ""
                save_table()
            log(f"Row {i + 2}: not sent because the daily quota is exhausted or could not be persisted.")
            continue

        log(f"Row {i + 2}: sending SMS to service route {mask_phone_for_log(target)} ({operator}) ...")
        try:
            gateway_result = send_sms_rate_limited([target], text)
            with table_lock:
                row["status"] = "sent"
                row["sent_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                saved = save_table()
            log(f"Row {i + 2}: gateway accepted SMS ({sent_count}/{DAILY_LIMIT} reserved today). "
                f"Delivery is not confirmed by HTTP acceptance."
                + (" Row data saved." if saved else " WARNING: row status could not be saved."))
            if gateway_result:
                gateway_id = gateway_result.get("id") or gateway_result.get("messageId")
                if gateway_id:
                    log(f"    gateway message id: {gateway_id}")
        except requests.HTTPError as exc:
            # HTTP 4xx is an explicit gateway rejection; release the reserved slot.
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code and 400 <= status_code < 500:
                release_daily_send_slot()
                final_status = f"error: gateway rejected request ({status_code})"
            else:
                final_status = f"unknown: gateway response was not a successful acceptance ({exc}); verify before retry"
            with table_lock:
                row["status"] = final_status
                save_table()
            if final_status.startswith("error:"):
                fail_workflow_row(row, "gateway rejected the request")
            log(f"Row {i + 2}: {final_status}")
        except requests.RequestException as exc:
            # A timeout/connection loss can happen after the device accepted it.
            # Keep the quota reservation and require a human check before retry.
            with table_lock:
                row["status"] = f"unknown: submission outcome unclear ({exc}); verify gateway before retry"
                save_table()
            log(f"Row {i + 2}: submission outcome unclear; quota slot retained. {exc}")
        except Exception as exc:
            with table_lock:
                row["status"] = f"unknown: unexpected submission outcome ({exc}); verify gateway before retry"
                save_table()
            log(f"Row {i + 2}: unexpected submission outcome; quota slot retained. {exc}")


def parse_location(text):
    """Return only complete, geographically valid latitude/longitude pairs."""
    text = str(text or "")
    match = re.search(
        r"https?://maps\.google\.com/maps\?q=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)",
        text,
        re.I,
    )
    if match:
        lat, lng, link = match.group(1), match.group(2), match.group(0)
    else:
        lat_match = re.search(r"Lat[.\s:]*(-?\d+(?:\.\d+)?)", text, re.I)
        lng_match = re.search(r"Long[.\s:]*(-?\d+(?:\.\d+)?)", text, re.I)
        if not lat_match or not lng_match:
            return "", "", ""
        lat, lng, link = lat_match.group(1), lng_match.group(1), ""

    try:
        lat_value, lng_value = float(lat), float(lng)
    except (TypeError, ValueError):
        return "", "", ""
    if not (-90 <= lat_value <= 90 and -180 <= lng_value <= 180):
        return "", "", ""
    if not link:
        link = f"https://maps.google.com/?q={lat},{lng}"
    return lat, lng, link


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
        log(f"Reply from {mask_phone_for_log(sender)}: matched number candidates={len(cands)}, location_present={has_loc}.")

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
            if matches and not is_trusted_reply_sender(sender):
                untrusted = [i for i in matches if rows[i].get("request_id")]
                if untrusted:
                    log(f"Ignored location-style SMS from untrusted sender {mask_phone_for_log(sender)} "
                        "for a consented workflow request (not a configured operator service).")
                matches = [i for i in matches if not rows[i].get("request_id")]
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
            has_loc = bool(row.get("lat") and row.get("long"))
            if not changed:
                # If the workbook save succeeded but the workflow DB update failed
                # on a previous attempt, retry the idempotent completion here.
                if has_loc and row.get("request_id"):
                    complete_workflow_row(row, lat, lng, link)
                return True
            row["reply_at"] = received_at
            # Only call it 'replied' once we actually have a LOCATION. A bare
            # acknowledgement or network-info SMS keeps the row 'sent' so the UI
            # honestly shows it is still waiting for the location to come back.
            has_loc = bool(row.get("lat") and row.get("long"))
            if has_loc:
                row["status"] = "replied"
            if not save_table():
                raise RuntimeError(f"could not persist reply to {DATA_PATH.name}; inbox message will be retried")
            if has_loc and row.get("request_id"):
                complete_workflow_row(row, lat, lng, link)

            kind = "reply" if first else "follow-up SMS"
            if has_loc:
                detail = ("valid location received "
                          + ("(just decoded)" if filled_loc else "(already had it)")
                          + " -> status=replied; coordinates omitted from log")
            else:
                detail = ("no location in it yet -> status stays 'sent' "
                          "(still waiting for the location SMS)")
            log(f"Row {target_idx + 2}: {kind} matched to mobile {mask_phone_for_log(cand)}: {detail}")
            return True

    if not quiet:
        masked_sender = mask_phone_for_log(sender)
        log(f"UNMATCHED reply from {masked_sender}: no active sent row matched. "
            "Metadata saved to unmatched_replies.log; message body omitted for privacy.")
        with open(BASE_DIR / "unmatched_replies.log", "a", encoding="utf-8") as f:
            f.write(f"{received_at}\t{masked_sender}\t[message body omitted]\n")
    return False


def inbox_fingerprint(message):
    """Build a stable per-message key; gateway IDs alone are not globally unique."""
    fields = [
        str(message.get("messageId") or message.get("id") or ""),
        str(message.get("sender") or message.get("phoneNumber") or ""),
        str(message.get("recipient") or ""),
        str(message.get("simNumber") or ""),
        str(message.get("createdAt") or message.get("receivedAt") or ""),
        str(message.get("contentPreview") or message.get("message") or ""),
    ]
    raw = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
    return "v2:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_seen_inbox():
    """Load processed-message fingerprints, migrating the old ID-only cache."""
    global seen_inbox_ids, seen_inbox_order, seen_file_existed, legacy_seen_ids, last_inbox_created_at
    if not SEEN_INBOX_PATH.exists():
        seen_file_existed = False
        return
    seen_file_existed = True
    try:
        data = json.loads(SEEN_INBOX_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            items = data.get("fingerprints", [])
            seen_inbox_order = deque(str(item) for item in items if str(item).startswith("v2:"))
            seen_inbox_ids = set(seen_inbox_order)
            last_inbox_created_at = str(data.get("last_created_at") or "")
        elif isinstance(data, list):
            # Previous releases stored bare gateway IDs. Keep them for a one-time
            # migration while fingerprints are generated from the current inbox.
            legacy_seen_ids = set(str(item) for item in data if item)
            seen_inbox_ids = set()
            seen_inbox_order = deque()
            last_inbox_created_at = ""
        else:
            raise ValueError("unexpected cache format")
    except Exception as exc:
        log(f"WARNING: inbox deduplication cache is unreadable ({exc}); rebuilding it from the gateway inbox.")
        seen_inbox_ids = set()
        seen_inbox_order = deque()
        legacy_seen_ids = set()
        last_inbox_created_at = ""


def save_seen_inbox():
    """Atomically persist a bounded cache after each successfully handled SMS."""
    tmp = SEEN_INBOX_PATH.with_name(f"{SEEN_INBOX_PATH.name}.tmp.{os.getpid()}")
    try:
        items = list(seen_inbox_order)[-MAX_SEEN_MESSAGES:]
        state = {"version": 2, "fingerprints": items, "last_created_at": last_inbox_created_at}
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, SEEN_INBOX_PATH)
    except Exception as exc:
        log(f"Could not save the seen-inbox cache: {exc}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _timestamp_sort_key(value):
    raw = str(value or "")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0.0


def remember_inbox_message(message):
    global last_inbox_created_at
    key = inbox_fingerprint(message)
    if key not in seen_inbox_ids:
        seen_inbox_ids.add(key)
        seen_inbox_order.append(key)
    message_id = str(message.get("id") or "")
    if message_id:
        legacy_seen_ids.discard(message_id)
    created_at = str(message.get("createdAt") or "")
    if created_at and (not last_inbox_created_at
                       or _timestamp_sort_key(created_at) > _timestamp_sort_key(last_inbox_created_at)):
        last_inbox_created_at = created_at
    while len(seen_inbox_order) > MAX_SEEN_MESSAGES:
        old = seen_inbox_order.popleft()
        seen_inbox_ids.discard(old)
    save_seen_inbox()


def fetch_inbox(limit=500, from_date=None):
    """Fetch SMS inbox pages; optional `from` keeps subsequent polls incremental."""
    if not 1 <= int(limit) <= 500:
        raise ValueError("inbox page size must be between 1 and 500")
    all_messages = []
    offset = 0
    total_count = None
    max_pages = 1000

    for _page in range(max_pages):
        params = {"type": "SMS", "limit": int(limit), "offset": offset}
        if from_date:
            params["from"] = from_date
        resp = requests.get(
            f"{GATEWAY_URL}/inbox",
            auth=AUTH,
            params=params,
            timeout=(5, 30),
        )
        resp.raise_for_status()
        page = resp.json()
        if not isinstance(page, list):
            raise ValueError("Gateway /inbox returned an unexpected response; expected a JSON array")
        if not page:
            break
        all_messages.extend(item for item in page if isinstance(item, dict))
        raw_total = resp.headers.get("X-Total-Count")
        if raw_total is not None:
            try:
                total_count = int(raw_total)
            except (TypeError, ValueError):
                total_count = None
        offset += len(page)
        if len(page) < limit or (total_count is not None and offset >= total_count):
            break
    else:
        raise RuntimeError("Inbox pagination exceeded 1000 pages; refusing to silently truncate the backlog")

    return all_messages


def poll_inbox():
    """Poll and process all unseen SMS; failed processing remains eligible for retry."""
    global inbox_online, seen_file_existed
    try:
        # First run imports the existing backlog; later runs query from the last
        # successfully processed timestamp (inclusive), avoiding a full-history
        # scan on every poll. Fingerprints remove overlap at the cursor boundary.
        messages = fetch_inbox(from_date=last_inbox_created_at or None)
    except Exception as exc:
        if inbox_online:
            log(f"Inbox unavailable - will retry without advancing message state ({exc}).")
            inbox_online = False
        return
    if not inbox_online:
        log("Inbox reachable again - syncing messages that arrived while offline.")
        inbox_online = True

    new = []
    for message in messages:
        message_id = str(message.get("id") or "")
        fingerprint = inbox_fingerprint(message)
        if fingerprint in seen_inbox_ids:
            continue
        # One-time compatibility with the previous cache format. The old cache
        # was ID-only; immediately replace the entry with the stronger fingerprint.
        if message_id and message_id in legacy_seen_ids:
            remember_inbox_message(message)
            continue
        new.append(message)

    initial = not seen_file_existed
    if initial:
        seen_file_existed = True
        log(f"First inbox scan: checking {len(new)} existing SMS message(s) for pending replies...")
    elif new:
        log(f"Inbox: {len(new)} new message(s) received.")

    # Oldest first so acknowledgement/location follow-ups remain in arrival order.
    new.sort(key=lambda m: _timestamp_sort_key(m.get("createdAt")))
    for message in new:
        sender = message.get("sender") or message.get("phoneNumber") or ""
        text = message.get("contentPreview") or message.get("message") or ""
        received_at = message.get("createdAt") or datetime.now().isoformat(timespec="seconds")
        if not initial:
            log(f"  <- SMS from {mask_phone_for_log(sender)} @ {received_at} (message body omitted)")
        try:
            # Incoming user requests and target-consent replies are routed to the
            # workflow first. Existing operator replies keep their legacy matcher.
            process_incoming_sms(sender, str(text), message, str(received_at), quiet=initial)
        except Exception as exc:
            fp = inbox_fingerprint(message)
            inbox_failures[fp] = inbox_failures.get(fp, 0) + 1
            if inbox_failures[fp] >= MAX_INBOX_FAILURES:
                log(f"  ERROR processing inbox message {message.get('id') or '(no id)'} {MAX_INBOX_FAILURES} times ({exc}). "
                    "Quarantining it (marked seen, not processed) so it cannot block later messages.")
                inbox_failures.pop(fp, None)
                remember_inbox_message(message)
                continue
            log(f"  ERROR processing inbox message {message.get('id') or '(no id)'}: {exc}. "
                f"Will retry (attempt {inbox_failures[fp]}/{MAX_INBOX_FAILURES}); later messages wait so ordering is kept.")
            break
        inbox_failures.pop(inbox_fingerprint(message), None)
        remember_inbox_message(message)

    if initial:
        # Create a cache even if the inbox was empty, so later SMS are not
        # repeatedly treated as the first-run backlog.
        seen_file_existed = True
        save_seen_inbox()
        log("First inbox scan complete.")


def has_pending_operator_reply(text):
    """Return True only when an echoed number matches an active legacy request."""
    candidates = queried_numbers(str(text or ""))
    if not candidates:
        return False
    with table_lock:
        return any(
            str(row.get("status") or "").lower().startswith(("sent", "replied"))
            and normalize(row.get("mobile")) in candidates
            for row in rows
        )


def enqueue_authorized_workflow_request(request):
    """Append a target to the existing SMS engine only after target YES consent."""
    request_id = str(request.get("request_id") or "").upper()
    target = str(request.get("target_mobile") or "")
    operator = str(request.get("operator") or "")
    if not request_id or not validated_mobile(target):
        raise ValueError("Workflow request is missing a valid request ID or target number")
    if not route_for(operator):
        raise ValueError(f"No configured operator route for {operator!r}")

    with table_lock:
        if not dirty:
            load_table()
        existing = next((r for r in rows if str(r.get("request_id") or "").upper() == request_id), None)
        if existing:
            return True
        row = {h: "" for h in HEADERS}
        row.update({
            "mobile": target,
            "operator": operator,
            "request_id": request_id,
            "requester_mobile": request.get("requester_mobile", ""),
            "assignment_code": request.get("assignment_code", ""),
            "status": "",
        })
        rows.append(row)
        if not save_table():
            rows.pop()
            raise RuntimeError(f"Could not queue consented request in {DATA_PATH.name}")
    log(f"Workflow request {request_id}: target consent confirmed; queued for {operator} processing.")
    return True


def process_incoming_sms(sender, text, message, received_at, quiet=False):
    """Route gateway SMS to operator replies, target consent or requester intake."""
    text = str(text or "").strip()
    sender_normalized = workflow_store.normalize_phone(sender)
    message_key = inbox_fingerprint(message if isinstance(message, dict) else {
        "sender": sender, "createdAt": received_at, "message": text,
    })

    consent_match = re.fullmatch(r"\s*(YES|NO)\s+([A-Fa-f0-9]{32})\s*", text, re.I)
    if consent_match:
        decision, request_id = consent_match.group(1).upper(), consent_match.group(2).upper()
        try:
            request = workflow_store.record_target_consent(
                request_id, sender, decision, text, message_key
            )
        except PermissionError:
            log(f"Rejected consent reply for {request_id}: sender {mask_phone_for_log(sender)} did not match the target mobile.")
            return True
        except LookupError:
            # Not a known consent response; do not treat the target's text as a new request.
            return True
        except ValueError as exc:
            log(f"Ignored consent reply for {request_id}: {exc}")
            return True

        if decision == "YES":
            enqueue_authorized_workflow_request(request)
            workflow_store.mark_queued(request_id)
            workflow_store.queue_outbox(
                f"consent-confirmed:{request_id}", request["requester_mobile"],
                f"Target consent confirmed for request {request_id}. Processing has started.",
                "consent_confirmed_notice", request_id,
            )
        else:
            workflow_store.queue_outbox(
                f"consent-declined:{request_id}", request["requester_mobile"],
                f"The target declined request {request_id}. No location request was submitted.",
                "consent_declined_notice", request_id,
            )
        if not quiet:
            log(f"Target consent response {decision} recorded for request {request_id}.")
        return True

    # Keep operator replies in the established reply parser; only route messages
    # that match a currently sent row to that path.
    if has_pending_operator_reply(text):
        return record_reply(sender, text, received_at, quiet=quiet)

    if quiet:
        # The first run scans the existing inbox only to reconcile known operator
        # replies and outstanding consent confirmations. Never turn historical LOC
        # messages into new requests during bootstrap.
        return True

    if not sender_normalized or not workflow_store.is_allowed_sender(sender):
        if not quiet:
            log(f"Ignored incoming SMS from non-allowlisted sender {mask_phone_for_log(sender)}.")
        return True

    prefix = str(CONFIG.get("workflow", {}).get("request_keyword", "LOC") or "LOC").strip().upper()
    match = re.fullmatch(rf"\s*{re.escape(prefix)}\s+(.+?)\s*", text, re.I)
    if not match:
        workflow_store.queue_outbox(
            f"help:{message_key}", sender_normalized,
            f"Request format: {prefix} <target mobile number>. Example: {prefix} 9876543210",
            "request_help",
        )
        if not quiet:
            log(f"Sent request-format instructions to allowlisted sender {mask_phone_for_log(sender_normalized)}.")
        return True

    target = workflow_store.normalize_phone(match.group(1))
    if not target or target == sender_normalized:
        workflow_store.queue_outbox(
            f"invalid:{message_key}", sender_normalized,
            f"Invalid target number. Send {prefix} followed by a valid mobile number different from your own.",
            "invalid_request",
        )
        return True

    try:
        request, created = workflow_store.create_request(
            message_key, sender_normalized, target, text, received_at,
            ack_template=(
                "Request {request_id} received and queued for operator review. "
                "No location request will be sent until the target confirms consent."
            ),
        )
    except PermissionError:
        # The allowlist can be disabled between the initial check and the
        # transactional request insert. Fail closed and do not create the request.
        log(f"Ignored request because sender {mask_phone_for_log(sender_normalized)} was removed from the allowlist during processing.")
        return True
    except ValueError as exc:
        workflow_store.queue_outbox(
            f"active-target:{message_key}", sender_normalized,
            "This target already has an active request. No additional location request was submitted.",
            "duplicate_active_request",
        )
        if not quiet:
            log(f"Rejected duplicate active target request from {mask_phone_for_log(sender_normalized)}: {exc}")
        return True
    if created and not quiet:
        log(f"Created request {request['request_id']} from allowlisted sender {mask_phone_for_log(sender_normalized)} "
            f"for target {mask_phone_for_log(target)}.")
    return True


def dispatch_one_outbox_message():
    """Send one queued workflow SMS with shared daily quota and no unsafe retry."""
    if not reserve_daily_send_slot():
        return False
    try:
        item = workflow_store.claim_next_outbox()
    except Exception:
        release_daily_send_slot()
        raise
    if not item:
        release_daily_send_slot()
        return False
    try:
        result = send_sms_rate_limited([item["destination"]], item["body"])
        gateway_id = result.get("id") or result.get("messageId") or ""
        workflow_store.finish_outbox(item["id"], "sent", gateway_message_id=gateway_id)
        log(f"Workflow SMS {item['id']} accepted by gateway for {mask_phone_for_log(item['destination'])} ({item['purpose']}).")
    except requests.HTTPError as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        if status_code and 400 <= status_code < 500:
            release_daily_send_slot()
            workflow_store.finish_outbox(item["id"], "failed", error=str(exc))
        else:
            workflow_store.finish_outbox(item["id"], "unknown", error=str(exc))
        log(f"Workflow SMS {item['id']} submission status: {status_code or 'unknown'} ({exc}).")
    except requests.RequestException as exc:
        workflow_store.finish_outbox(item["id"], "unknown", error=str(exc))
        log(f"Workflow SMS {item['id']} outcome unknown; verify gateway history before retry: {exc}")
    except Exception as exc:
        workflow_store.finish_outbox(item["id"], "unknown", error=str(exc))
        log(f"Workflow SMS {item['id']} outcome unknown: {exc}")
    return True


def outbox_loop():
    while True:
        try:
            processed = dispatch_one_outbox_message()
            if not processed:
                time.sleep(2)
        except Exception as exc:
            log(f"Workflow outbox worker error; it will retry safely: {exc}")
            time.sleep(5)


def maintenance_loop():
    """Expire consent/result waits so a silent target cannot block a number forever."""
    cfg = _workflow_cfg()
    consent_h = _safe_number(cfg.get("consent_ttl_hours", 24), 24, float)
    result_h = _safe_number(cfg.get("result_ttl_hours", 24), 24, float)
    while True:
        try:
            n = workflow_store.expire_stale_requests(consent_h, result_h)
            if n:
                log(f"Expired {n} stale workflow request(s).")
        except Exception as exc:
            log(f"Workflow maintenance error: {exc}")
        time.sleep(60)


def start_workflow_dashboard():
    workflow_cfg = CONFIG.get("workflow", {}) if isinstance(CONFIG.get("workflow", {}), dict) else {}
    if workflow_cfg.get("enabled", True) is not True:
        return None
    try:
        from workflow_api import create_server
        host = str(workflow_cfg.get("host", "127.0.0.1"))
        port = _safe_number(workflow_cfg.get("port", 8787), 8787, int)
        if not 1024 <= port <= 65535:
            raise ValueError("workflow.port must be between 1024 and 65535")
        server = create_server(host, port)
        thread = threading.Thread(target=server.run, daemon=True, name="operator-dashboard")
        thread.start()
        log(f"Operator dashboard starting at http://{host}:{port}/ (loopback only).")
        return server
    except Exception as exc:
        log(f"Operator dashboard could not start: {exc}")
        return None


def inbox_loop():
    """Background poller: capture replies via the gateway inbox forever."""
    while True:
        poll_inbox()
        time.sleep(INBOX_POLL_SECONDS)


def verify_webhook_signature(body, timestamp, signature):
    """Verify SMS Gateway's documented HMAC-SHA256 signature (fail closed)."""
    if not WEBHOOK_SIGNING_KEY:
        return False
    if not timestamp or not signature:
        return False
    try:
        stamp = int(timestamp)
    except (TypeError, ValueError):
        return False
    # Gateway webhook retries can continue for roughly two days; allow that
    # window so a legitimate retry is not rejected as stale.
    if abs(time.time() - stamp) > 48 * 60 * 60:
        return False
    digest = hmac.new(WEBHOOK_SIGNING_KEY.encode("utf-8"),
                      body + str(timestamp).encode("ascii"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, str(signature).strip().lower())


class WebhookHandler(BaseHTTPRequestHandler):
    MAX_BODY_BYTES = 64 * 1024

    def _reply(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._reply(400)
            return
        if length <= 0 or length > self.MAX_BODY_BYTES:
            self._reply(413 if length > self.MAX_BODY_BYTES else 400)
            return
        body = self.rfile.read(length)
        timestamp = self.headers.get("X-Timestamp", "")
        signature = self.headers.get("X-Signature", "")
        if not verify_webhook_signature(body, timestamp, signature):
            log("Rejected webhook with missing/invalid signature, missing key or stale timestamp.")
            self._reply(401)
            return

        try:
            data = json.loads(body.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("webhook body must be a JSON object")
            event = data.get("event")
            if event == "sms:received":
                payloads = [data.get("payload") or {}]
            elif event == "sms:batch:received":
                payload = data.get("payload") or {}
                payloads = payload.get("messages") or []
                if not isinstance(payloads, list):
                    raise ValueError("batch webhook payload.messages must be an array")
            else:
                self._reply(200)  # Unknown event: no retry required.
                return

            for payload in payloads:
                if not isinstance(payload, dict):
                    raise ValueError("SMS webhook item must be an object")
                sender = payload.get("sender") or payload.get("phoneNumber") or ""
                message_text = payload.get("message") or payload.get("contentPreview") or ""
                received_at = payload.get("receivedAt") or payload.get("createdAt") or datetime.now().isoformat(timespec="seconds")
                if not sender or not isinstance(message_text, str):
                    raise ValueError("SMS webhook is missing sender or message text")
                log(f"Incoming SMS webhook from {mask_phone_for_log(sender)} (message body omitted).")
                process_incoming_sms(sender, message_text, payload, str(received_at))
            # Acknowledge only after successful parsing and persistence. Exceptions
            # return 500 so the gateway's retry policy can deliver the event again.
            self._reply(200)
        except Exception as exc:
            log(f"Webhook processing failed; asking gateway to retry: {exc}")
            self._reply(500)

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
        timeout=(5, 30),
    )
    resp.raise_for_status()
    log(f"Webhook registered: incoming SMS will be pushed to {url}")
    return url


def start_webhook():
    """Start a signed HTTPS listener before registration; polling remains fallback."""
    if not WEBHOOK_SIGNING_KEY:
        log("Webhook disabled: configure a shared webhook_signing_key in config.json and the Android gateway. Inbox polling remains active.")
        return None
    if not (CERT_FILE.exists() and KEY_FILE.exists()):
        log(f"Webhook enabled but {CERT_FILE.name}/{KEY_FILE.name} are missing - "
            "run setup_webhook.py. Inbox polling will continue.")
        return None

    server = None
    try:
        server = ThreadingHTTPServer(("0.0.0.0", WEBHOOK_PORT), WebhookHandler)
        server.daemon_threads = True
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=CERT_FILE, keyfile=KEY_FILE)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True,
                                  name="sms-webhook-listener")
        thread.start()
        # Register only after the listener is ready to accept the first delivery.
        register_webhook()
        log(f"Webhook listener running with TLS on port {WEBHOOK_PORT}.")
        return server
    except Exception as exc:
        if server:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        log(f"Webhook could not start ({exc}). Inbox polling remains active as fallback.")
        return None


def check_gateway_health():
    """Check HTTP status, authentication and the gateway's reported health."""
    response = requests.get(f"{GATEWAY_URL}/health", auth=AUTH, timeout=(5, 10))
    if response.status_code == 401:
        raise RuntimeError("gateway authentication failed (HTTP 401); recheck username/password")
    response.raise_for_status()
    try:
        health = response.json()
    except ValueError as exc:
        raise RuntimeError("gateway /health returned invalid JSON") from exc
    if not isinstance(health, dict):
        raise RuntimeError("gateway /health returned an unexpected response")
    status = str(health.get("status") or "unknown").lower()
    if status == "fail":
        raise RuntimeError("gateway reports unhealthy status=fail")
    if status == "warn":
        log("WARNING: gateway is reachable but reports health status=warn.")
    elif status == "pass":
        log("Gateway health: pass.")
    else:
        log(f"Gateway HTTP check succeeded (reported health status: {status}).")
    return health


def main():
    try:
        validate_configuration()
    except Exception as exc:
        sys.exit(f"ERROR: configuration is invalid: {exc}")
    if not DATA_PATH.exists():
        sys.exit(f"ERROR: {DATA_PATH} not found. Run create_sample.py first.")
    load_operators()
    with table_lock:
        load_table()
    load_seen_inbox()
    load_daily_send_count()
    workflow_store.init_db()
    interrupted = workflow_store.mark_interrupted_outbox_unknown()
    if interrupted:
        log(f"Marked {interrupted} interrupted outbound workflow SMS as unknown; verify gateway history before retry.")

    try:
        health = check_gateway_health()
    except requests.RequestException as exc:
        sys.exit(f"ERROR: cannot reach the phone gateway at {GATEWAY_URL}: {exc}\n"
                 "Check that Local Server is Online and the PC/phone share the same network.")
    except RuntimeError as exc:
        sys.exit(f"ERROR: gateway check failed: {exc}\n"
                 "Check that Local Server is Online and the configured credentials are correct.")
    log(f"Gateway authenticated at {GATEWAY_URL} (version {health.get('version', 'unknown')}).")
    log(f"Daily SMS limit: {sent_count}/{DAILY_LIMIT} accepted messages today.")

    webhook_server = start_webhook() if USE_WEBHOOK else None
    workflow_server = start_workflow_dashboard()
    threading.Thread(target=inbox_loop, daemon=True, name="sms-inbox-poller").start()
    threading.Thread(target=outbox_loop, daemon=True, name="sms-outbox-worker").start()
    threading.Thread(target=maintenance_loop, daemon=True, name="workflow-maintenance").start()
    log(f"Reply capture: inbox polling every {INBOX_POLL_SECONDS:g}s; "
        + ("webhook is also enabled." if webhook_server else "webhook is not active."))
    log(f"Watching {DATA_PATH.name} - new numbers are checked every {POLL_SECONDS:g}s. Ctrl+C to stop.")
    try:
        while True:
            sender_pass()
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        log("Stopping. Saving any pending data...")
        with table_lock:
            if dirty:
                save_table()
        if webhook_server:
            webhook_server.shutdown()
            webhook_server.server_close()
        if workflow_server:
            workflow_server.should_exit = True
        log("Stopped.")


if __name__ == "__main__":
    main()
