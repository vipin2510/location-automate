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
CONFIG = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
G = CONFIG["gateway"]
GATEWAY_URL = f"http://{G['host']}:{G['port']}"
AUTH = (G["username"], G["password"])


def e164(raw):
    d = re.sub(r"\D", "", str(raw))
    if str(raw).strip().startswith("+"):
        return "+" + d
    if len(d) == 10:
        return "+91" + d
    if d.startswith("91") and len(d) == 12:
        return "+" + d
    return "+" + d


def main():
    if len(sys.argv) < 2:
        sys.exit("Usage: python diag_send.py <destination_number> [message text]")
    dest = e164(sys.argv[1])
    text = " ".join(sys.argv[2:]) or "Gateway delivery test - please ignore."

    print(f"Gateway : {GATEWAY_URL}")
    print(f"To      : {dest}")
    print(f"Text    : {text!r}")

    # Confirm the phone is reachable + show SIM / connection info from /health.
    try:
        h = requests.get(f"{GATEWAY_URL}/health", auth=AUTH, timeout=10).json()
        checks = h.get("checks", {})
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
            timeout=30,
        )
        print(f"\nPOST /message -> HTTP {resp.status_code}")
        print(f"Response: {resp.text}")
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        sys.exit(f"Send failed: {e}")

    msg_id = data.get("id")
    if not msg_id:
        sys.exit("No message id returned - cannot poll status.")

    # Poll the real state for ~45s.
    print(f"\nPolling state of message {msg_id} (Ctrl+C to stop)...")
    last = None
    for _ in range(15):
        time.sleep(3)
        try:
            r = requests.get(f"{GATEWAY_URL}/message/{msg_id}", auth=AUTH, timeout=15)
            if r.status_code >= 400:
                print(f"  GET /message/{msg_id} -> HTTP {r.status_code}: {r.text}")
                continue
            m = r.json()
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
