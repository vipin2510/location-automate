"""FastAPI backend for Location Automate.

A thin HTTP + Supabase layer over the same gateway and operator-lookup logic the
desktop app uses. Optional: the desktop app works without it. Run with:

    uvicorn backend.main:app --host 127.0.0.1 --port 8000

Privacy stance (same as the desktop app): a number submitted over WhatsApp lands
in a REVIEW queue; an operator must approve it before a locate request is created,
and sending is always an explicit, separate action. Nothing is located or
forwarded automatically.
"""

import sys
from datetime import datetime, timezone
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import gateway
from . import supabasedb as db
from .config import gateway_settings, server_settings, supabase_configured
from .parsing import (build_message, is_valid_mobile, normalize, operator_key,
                      parse_location, queried_numbers)

# operator_lookup.py lives at the repo root; import it without side effects.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import operator_lookup  # noqa: E402

app = FastAPI(title="Location Automate API", version="1.0.0")

# The dashboard/renderer may call this from a file:// or localhost origin.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _require_db():
    if not supabase_configured():
        raise HTTPException(status_code=503, detail=(
            "Supabase is not configured. Set SUPABASE_URL and SUPABASE_SERVICE_KEY "
            "(see backend/.env.example) and run supabase_schema.sql."))


# ----------------------------------------------------------------- models

class LookupBody(BaseModel):
    mobile: str


class OperatorBody(BaseModel):
    name: str
    format: str = "{num}"
    target_num: str = ""


class RequestBody(BaseModel):
    mobile: str
    operator: str | None = None


class IntakeBody(BaseModel):
    mobile: str
    from_wa: str | None = None


class SettingBody(BaseModel):
    key: str
    value: dict | list | str | int | float | bool | None


class WaSendBody(BaseModel):
    to: str
    text: str


# ----------------------------------------------------------------- whatsapp sidecar proxy

def _wa(method, path, **kw):
    srv = server_settings()
    headers = {}
    if srv["sidecar_token"]:
        headers["x-sidecar-token"] = srv["sidecar_token"]
    try:
        r = requests.request(method, f"{srv['whatsapp_url']}{path}",
                             headers=headers, timeout=20, **kw)
    except requests.RequestException as e:
        raise HTTPException(status_code=503, detail=f"WhatsApp service unreachable: {e}")
    return r


@app.get("/whatsapp/status")
def wa_status():
    r = _wa("GET", "/status")
    return r.json()


@app.get("/whatsapp/qr")
def wa_qr():
    """Return the current QR as a PNG (for linking a device), or 204 if none."""
    r = _wa("GET", "/qr.png")
    if r.status_code == 204 or not r.content:
        return Response(status_code=204)
    return Response(content=r.content, media_type="image/png")


@app.post("/whatsapp/start")
def wa_start():
    return _wa("POST", "/start").json()


@app.post("/whatsapp/send")
def wa_send(body: WaSendBody):
    return _wa("POST", "/send", json={"to": body.to, "text": body.text}).json()


# ----------------------------------------------------------------- health

@app.get("/health")
def health():
    ok, detail = gateway.health()
    return {
        "ok": True,
        "gateway": {"reachable": ok, "mode": gateway_settings()["mode"], **detail},
        "supabase": supabase_configured(),
    }


# ----------------------------------------------------------------- operators

@app.get("/operators")
def list_operators():
    _require_db()
    return db.select("operators")


@app.post("/operators")
def upsert_operator(body: OperatorBody):
    _require_db()
    row = {
        "name": operator_key(body.name),
        "format": body.format or "{num}",
        "target_num": normalize(body.target_num) if body.target_num else "",
    }
    return db.insert("operators", row, upsert=True)


@app.delete("/operators/{name}")
def delete_operator(name: str):
    _require_db()
    db.delete("operators", {"name": operator_key(name)})
    return {"ok": True}


# ----------------------------------------------------------------- lookup

@app.post("/lookup")
def lookup(body: LookupBody):
    if not is_valid_mobile(body.mobile):
        raise HTTPException(status_code=400, detail="Not a valid 10-digit Indian mobile.")
    try:
        res = operator_lookup.lookup(normalize(body.mobile))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Lookup failed: {e}")
    return {"mobile": normalize(body.mobile), "operator": res.get("operator"),
            "error": res.get("error")}


# ----------------------------------------------------------------- requests

@app.get("/requests")
def list_requests():
    _require_db()
    return db.select("locate_requests", {"order": "created_at.desc"})


@app.post("/requests")
def create_request(body: RequestBody):
    """Create a locate request (status 'pending'). Does NOT send — see /send."""
    _require_db()
    if not is_valid_mobile(body.mobile):
        raise HTTPException(status_code=400, detail="Not a valid 10-digit Indian mobile.")
    mobile = normalize(body.mobile)
    operator = (body.operator or "").strip()
    if not operator:
        try:
            operator = (operator_lookup.lookup(mobile) or {}).get("operator") or ""
        except Exception:
            operator = ""
    row = {
        "mobile": mobile,
        "operator": operator,
        "status": "pending",
        "created_at": _now(),
    }
    return db.insert("locate_requests", row)


@app.post("/requests/{req_id}/send")
def send_request(req_id: str):
    """Explicitly dispatch the SMS for a pending request to the operator's number."""
    _require_db()
    found = db.select("locate_requests", {"id": f"eq.{req_id}"})
    if not found:
        raise HTTPException(status_code=404, detail="Request not found.")
    req = found[0]
    ops = db.select("operators", {"name": f"eq.{operator_key(req.get('operator'))}"})
    if not ops:
        raise HTTPException(status_code=400, detail=(
            f"No operator route for '{req.get('operator')}'. Add it under /operators."))
    route = ops[0]
    target = route.get("target_num") or ""
    if not target:
        raise HTTPException(status_code=400, detail="Operator has no service number set.")
    message = build_message(route.get("format"), req["mobile"])
    try:
        gateway.send_sms([operator_lookup.DEFAULT_DIAL_CODE + normalize(target)], message)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Send failed: {e}")
    patch = {"status": "sent", "sent_at": _now(), "target_num": target, "message": message}
    db.update("locate_requests", {"id": req_id}, patch)
    return {"ok": True, **patch}


@app.delete("/requests/{req_id}")
def delete_request(req_id: str):
    _require_db()
    db.delete("locate_requests", {"id": req_id})
    return {"ok": True}


# ----------------------------------------------------------------- inbox + webhook

def _record_reply(sender, text, at):
    """Match an incoming SMS to a sent request by the queried number it echoes,
    and fill its reply/location. Best-effort; always stores the raw message."""
    stored = None
    try:
        db.insert("received_sms", {
            "id": f"{sender}:{at}", "from_number": sender, "text": text,
            "received_at": at or _now(),
        }, upsert=True)
        stored = True
    except Exception:
        stored = False
    lat, lng, link = parse_location(text)
    for cand in queried_numbers(text):
        matches = db.select("locate_requests",
                            {"mobile": f"eq.{cand}", "status": "eq.sent"})
        if matches:
            db.update("locate_requests", {"id": matches[0]["id"]}, {
                "status": "located" if (lat or link) else "replied",
                "reply": text, "reply_at": at or _now(),
                "lat": lat, "long": lng, "maps_link": link,
            })
            break
    return stored


@app.get("/inbox")
def inbox(limit: int = 100):
    g = gateway_settings()
    if g["mode"] == "cloud":
        _require_db()
        rows = db.select("received_sms", {"order": "received_at.desc", "limit": str(limit)})
        return {"mode": "cloud", "source": "webhook", "messages": rows}
    try:
        return {"mode": "local", "source": "gateway", "messages": gateway.fetch_inbox(limit)}
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.post("/webhook")
async def webhook(payload: dict):
    """Receive the gateway's sms:received push (cloud mode). Stores and matches."""
    if payload.get("event") != "sms:received":
        return {"ok": True, "ignored": True}
    p = payload.get("payload") or {}
    sender = str(p.get("phoneNumber") or p.get("sender") or "")
    text = str(p.get("message") or "")
    at = str(p.get("receivedAt") or _now())
    if supabase_configured():
        _record_reply(sender, text, at)
    return {"ok": True}


# ----------------------------------------------------------------- whatsapp intake

@app.get("/whatsapp/intake")
def list_intake(status: str = "pending"):
    _require_db()
    return db.select("whatsapp_intake",
                    {"status": f"eq.{status}", "order": "received_at.desc"})


@app.post("/whatsapp/intake")
def add_intake(body: IntakeBody):
    """A number arrived over WhatsApp. Validate + look up carrier, queue for review.
    It is NOT located here — an operator must approve it first."""
    _require_db()
    if not is_valid_mobile(body.mobile):
        raise HTTPException(status_code=400, detail="Not a valid 10-digit Indian mobile.")
    mobile = normalize(body.mobile)
    try:
        operator = (operator_lookup.lookup(mobile) or {}).get("operator") or ""
    except Exception:
        operator = ""
    row = {
        "mobile": mobile, "operator": operator, "from_wa": body.from_wa or "",
        "status": "pending", "received_at": _now(),
    }
    return db.insert("whatsapp_intake", row, upsert=True)


@app.post("/whatsapp/intake/{intake_id}/approve")
def approve_intake(intake_id: str):
    """Approve a reviewed number -> create a pending locate request. Still does
    not send; dispatch stays an explicit /requests/{id}/send action."""
    _require_db()
    found = db.select("whatsapp_intake", {"id": f"eq.{intake_id}"})
    if not found:
        raise HTTPException(status_code=404, detail="Intake item not found.")
    item = found[0]
    created = db.insert("locate_requests", {
        "mobile": item["mobile"], "operator": item.get("operator") or "",
        "status": "pending", "created_at": _now(),
    })
    db.update("whatsapp_intake", {"id": intake_id}, {"status": "approved"})
    return {"ok": True, "request": created}


@app.post("/whatsapp/intake/{intake_id}/reject")
def reject_intake(intake_id: str):
    _require_db()
    db.update("whatsapp_intake", {"id": intake_id}, {"status": "rejected"})
    return {"ok": True}


# ----------------------------------------------------------------- settings

@app.get("/settings")
def get_settings():
    _require_db()
    rows = db.select("app_settings")
    return {r["key"]: r["value"] for r in rows}


@app.put("/settings")
def put_setting(body: SettingBody):
    _require_db()
    return db.insert("app_settings",
                    {"key": body.key, "value": body.value, "updated_at": _now()},
                    upsert=True)


# ----------------------------------------------------------------- webhook registration

@app.post("/webhook/register")
def register_webhook():
    """Point the gateway's sms:received webhook at PUBLIC_BASE_URL + /webhook.
    On a VPS with a public HTTPS URL this needs no tunnel."""
    srv = server_settings()
    base = srv["public_base_url"]
    if not base:
        raise HTTPException(status_code=400, detail="PUBLIC_BASE_URL is not set.")
    if not base.startswith("https://"):
        raise HTTPException(status_code=400,
                           detail="PUBLIC_BASE_URL must be https:// (the gateway requires TLS).")
    try:
        rec = gateway.register_received_webhook(base + "/webhook")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Webhook registration failed: {e}")
    return {"ok": True, "registered": base + "/webhook", "record": rec}


@app.on_event("startup")
def _startup_register():
    srv = server_settings()
    g = gateway_settings()
    if (srv["auto_register_webhook"] and g["mode"] == "cloud"
            and srv["public_base_url"].startswith("https://")):
        try:
            gateway.register_received_webhook(srv["public_base_url"] + "/webhook")
            print(f"[startup] registered sms:received webhook -> {srv['public_base_url']}/webhook")
        except Exception as e:
            print(f"[startup] webhook auto-registration skipped: {e}")


# ----------------------------------------------------------------- static web dashboard
# Mounted LAST so every API route above takes precedence. Serves web/index.html
# at "/" and its assets. Absent in some dev setups — guard so import never fails.

_WEB_DIR = Path(__file__).resolve().parent.parent / "web"
if _WEB_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(_WEB_DIR), html=True), name="web")
