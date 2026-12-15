"""Thin SMS Gateway client (works in local and cloud mode).

Uses the same config.json the desktop tool reads. HTTP Basic auth. Only the
operations the backend needs: health, send, and (local mode only) inbox read.
"""

import requests

from .config import gateway_settings


def _settings():
    return gateway_settings()


def health():
    """Reach the gateway. Returns (ok, detail). /health is public on the cloud,
    so cloud mode additionally confirms the login against an authenticated route."""
    g = _settings()
    auth = (g["username"], g["password"])
    try:
        h = requests.get(f"{g['base_url']}/health", auth=auth, timeout=10)
    except requests.RequestException as e:
        return False, {"error": str(e)}
    if g["mode"] == "cloud":
        try:
            d = requests.get(f"{g['base_url']}/device", auth=auth, timeout=10)
        except requests.RequestException as e:
            return False, {"error": str(e)}
        if d.status_code == 401:
            return False, {"error": "Wrong cloud username/password (401)"}
        if d.status_code >= 500:
            return False, {"error": f"Cloud error (HTTP {d.status_code})"}
        return True, {"mode": "cloud", "version": (h.json() or {}).get("version")}
    if h.status_code == 401:
        return False, {"error": "Wrong password (401)"}
    h.raise_for_status()
    return True, {"mode": "local", **(h.json() or {})}


def send_sms(numbers, text):
    """Send `text` to one or more phone numbers. Raises on HTTP error."""
    g = _settings()
    resp = requests.post(
        f"{g['base_url']}/message",
        auth=(g["username"], g["password"]),
        json={"textMessage": {"text": text}, "phoneNumbers": list(numbers)},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json() if resp.content else {}


def register_received_webhook(public_webhook_url):
    """Point the gateway's sms:received webhook at our public URL, clearing any
    previous sms:received registrations first. Returns the created record."""
    g = _settings()
    auth = (g["username"], g["password"])
    base = g["base_url"]
    try:
        existing = requests.get(f"{base}/webhooks", auth=auth, timeout=15)
        if existing.ok:
            for w in (existing.json() or []):
                if w.get("event") == "sms:received" and w.get("id"):
                    try:
                        requests.delete(f"{base}/webhooks/{w['id']}", auth=auth, timeout=15)
                    except requests.RequestException:
                        pass
    except requests.RequestException:
        pass
    resp = requests.post(
        f"{base}/webhooks", auth=auth,
        json={"url": public_webhook_url, "event": "sms:received"}, timeout=15,
    )
    resp.raise_for_status()
    return resp.json() if resp.content else {}


def fetch_inbox(limit=100):
    """Received SMS (LOCAL mode only — the cloud has no inbox pull; it pushes to
    the /webhook route instead). Returns a list of {id, from, text, at}."""
    g = _settings()
    if g["mode"] == "cloud":
        raise RuntimeError("Inbox pull is unavailable in cloud mode; use the webhook.")
    resp = requests.get(
        f"{g['base_url']}/inbox",
        auth=(g["username"], g["password"]),
        params={"type": "SMS", "limit": limit, "offset": 0},
        timeout=30,
    )
    resp.raise_for_status()
    out = []
    for m in (resp.json() or []):
        out.append({
            "id": m.get("id") or "",
            "from": m.get("sender") or m.get("phoneNumber") or "",
            "text": m.get("contentPreview") or m.get("message") or "",
            "at": m.get("createdAt") or "",
        })
    return out
