"""One-off diagnostic: send a test SMS and poll the gateway for its REAL state.

The main tool marks a row "sent" as soon as the gateway ACCEPTS the POST - that
is not the same as the SMS actually leaving the phone. This script sends one
message and then asks the gateway, every few seconds, what state it is really in
(Pending / Processed / Sent / Delivered / Failed) including any failure reason
and which SIM was used.

Usage:
    python diag_send.py <destination_number> [message text]

Example:
    python diag_send.py 9876543210
    python diag_send.py +919876543210 "test from gateway"
"""

import json
import re
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
CONFIG = None
CONFIG_ERROR = None
GATEWAY_URL = None
AUTH = None

try:
    CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if not isinstance(CONFIG, dict) or not isinstance(CONFIG.get("gateway"), dict):
        raise ValueError("config.json must contain a gateway object")
    G = CONFIG["gateway"]
    host = str(G.get("host") or "").strip()
    username = str(G.get("username") or "").strip()
    password = str(G.get("password") or "")
    port = int(G.get("port", 8080))
    if not host or host in {"127.0.0.1", "localhost"}:
        raise ValueError("gateway.host must be the Android phone's Local Server IP")
    if not 1 <= port <= 65535:
        raise ValueError("gateway.port must be between 1 and 65535")
    if not username or not password:
        raise ValueError("gateway.username and gateway.password must be configured")
    GATEWAY_URL = f"http://{host}:{port}"
    AUTH = (username, password)
except FileNotFoundError:
    CONFIG_ERROR = "config.json is missing. Copy config.example.json to config.json and configure the Android gateway."
except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
    CONFIG_ERROR = f"could not load gateway configuration: {exc}"


def e164(raw):
    value = str(raw or "").strip()
    d = re.sub(r"\D", "", value)
    if value.startswith("+") and 10 <= len(d) <= 15:
        return "+" + d
    if len(d) == 10:
        return "+91" + d
    if d.startswith("91") and len(d) == 12:
        return "+" + d
    raise ValueError("Enter a 10-digit Indian number, +91 number, or international number with +country code.")


def main():
    if len(sys.argv) < 2:
        sys.exit("Usage: python diag_send.py <destination_number> [message text]")
    if CONFIG_ERROR:
        sys.exit(f"Configuration error: {CONFIG_ERROR}")
    try:
        dest = e164(sys.argv[1])
    except ValueError as exc:
        sys.exit(f"Invalid destination: {exc}")
    text = " ".join(sys.argv[2:]) or "Gateway delivery test - please ignore."

    print(f"Gateway : {GATEWAY_URL}")
    print(f"To      : {dest}")
    print(f"Text    : {text!r}")

    # Confirm the phone is reachable + show SIM / connection info from /health.
    try:
        health_response = requests.get(f"{GATEWAY_URL}/health", auth=AUTH, timeout=(5, 10))
        if health_response.status_code == 401:
            sys.exit("Gateway authentication failed (HTTP 401). Check the Local Server username/password.")
        health_response.raise_for_status()
        h = health_response.json()
        if not isinstance(h, dict):
            sys.exit("Gateway /health returned an unexpected response.")
        if str(h.get("status", "")).lower() == "fail":
            sys.exit("Gateway reports an unhealthy status=fail.")
        checks = h.get("checks", {}) if isinstance(h.get("checks"), dict) else {}
        print(f"Health  : status={h.get('status')} version={h.get('version')}")
        for k, v in checks.items():
            print(f"          {k} = {v.get('observedValue')}")
    except Exception as e:
        sys.exit(f"Cannot reach gateway /health: {e}")

    # Send it.
    try:
        resp = requests.post(
            f"{GATEWAY_URL}/message",
            auth=AUTH,
            json={"textMessage": {"text": text}, "phoneNumbers": [dest]},
            timeout=(5, 30),
        )
        print(f"\nPOST /message -> HTTP {resp.status_code}")
        print(f"Response: {resp.text}")
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            sys.exit("Gateway returned an unexpected message response; cannot track delivery state.")
    except Exception as e:
        sys.exit(f"Send failed: {e}")

    msg_id = data.get("id") or data.get("messageId")
    if not msg_id:
        sys.exit("No message id returned - cannot poll status.")

    # Poll the real state for ~45s.
    print(f"\nPolling state of message {msg_id} (Ctrl+C to stop)...")
    last = None
    for _ in range(15):
        time.sleep(3)
        try:
            r = requests.get(f"{GATEWAY_URL}/message/{msg_id}", auth=AUTH, timeout=(5, 15))
            if r.status_code >= 400:
                print(f"  GET /message/{msg_id} -> HTTP {r.status_code}: {r.text}")
                continue
            m = r.json()
            if not isinstance(m, dict):
                print("  status response was not a JSON object")
                continue
        except Exception as e:
            print(f"  poll error: {e}")
            continue
        state = m.get("state")
        recips = m.get("recipients") or []
        detail = "; ".join(
            f"{x.get('phoneNumber')}={x.get('state')}"
            + (f" ({x.get('error')})" if x.get("error") else "")
            for x in recips
        )
        line = f"  state={state}  {detail}"
        if line != last:
            print(line)
            last = line
        if state in ("Delivered", "Failed") or any(
            x.get("state") in ("Delivered", "Failed") for x in recips
        ):
            break

    print("\nWhat the states mean:")
    print("  Pending/Processed = queued on the phone but NOT sent yet (app/permission/SIM issue)")
    print("  Sent              = handed to the carrier (should arrive shortly)")
    print("  Delivered         = carrier confirmed delivery")
    print("  Failed            = the phone tried and the carrier/SIM rejected it (see error)")


if __name__ == "__main__":
    main()
