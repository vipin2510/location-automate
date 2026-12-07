"""Local operator dashboard and API for consent-gated SMS requests."""
from __future__ import annotations

import csv
import html
import threading
import time
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

import workflow_store as store

BASE_DIR = Path(__file__).resolve().parent
OPERATORS_PATH = BASE_DIR / "operators.csv"
app = FastAPI(title="Location Automate Operator Console", docs_url=None, redoc_url=None)
security = HTTPBasic()

# The console listens on loopback, but a browser on the same PC can still be
# tricked into talking to it (DNS rebinding, cross-site form/fetch POSTs that
# reuse cached Basic-auth credentials). Guard against both.
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "LocationAutomate"
app.state.allowed_hosts = None  # set by create_server(); None disables the check (tests)

_LOGIN_WINDOW_SECONDS = 300
_LOGIN_MAX_FAILURES = 5
_login_failures: dict[str, list[float]] = {}
_login_lock = threading.Lock()


@app.middleware("http")
async def security_guard(request: Request, call_next):
    allowed = getattr(app.state, "allowed_hosts", None)
    if allowed is not None and request.headers.get("host", "").lower() not in allowed:
        return JSONResponse({"detail": "Host not allowed"}, status_code=403)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        if origin and allowed is not None and origin.lower() not in {f"http://{h}" for h in allowed}:
            return JSONResponse({"detail": "Cross-origin request refused"}, status_code=403)
        if request.headers.get(CSRF_HEADER) != CSRF_VALUE:
            return JSONResponse({"detail": "Missing anti-CSRF header"}, status_code=403)
    response = await call_next(request)
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    )
    return response


def _throttle_key(request: Request, username: str) -> str:
    return f"{request.client.host if request.client else '?'}|{username.lower()}"


def _login_blocked(key: str) -> bool:
    now = time.monotonic()
    with _login_lock:
        recent = [t for t in _login_failures.get(key, []) if now - t < _LOGIN_WINDOW_SECONDS]
        _login_failures[key] = recent
        return len(recent) >= _LOGIN_MAX_FAILURES


def _login_failed(key: str) -> None:
    with _login_lock:
        _login_failures.setdefault(key, []).append(time.monotonic())


class ReviewBody(BaseModel):
    operator: str = Field(min_length=1, max_length=60)
    assignment_code: str = Field(min_length=1, max_length=100)
    authorization_ref: str = Field(min_length=1, max_length=120)


class RejectBody(BaseModel):
    reason: str = Field(default="Not approved", max_length=300)


class RetryBody(BaseModel):
    gateway_checked: bool = False
    reason: str = Field(min_length=5, max_length=300)


class AllowlistBody(BaseModel):
    phone: str = Field(min_length=10, max_length=24)
    label: str = Field(default="", max_length=80)
    note: str = Field(default="", max_length=300)


def current_user(request: Request, credentials: HTTPBasicCredentials = Depends(security)) -> dict:
    key = _throttle_key(request, credentials.username)
    if _login_blocked(key):
        raise HTTPException(status_code=429, detail="Too many failed sign-ins; wait a few minutes")
    account = store.get_account(credentials.username)
    if (not account or not account.get("active")
            or not store.verify_password(credentials.password, account["password_hash"])):
        _login_failed(key)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid dashboard credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    return {"username": account["username"], "role": account["role"]}


def admin_user(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user


def read_operator_routes() -> list[dict]:
    if not OPERATORS_PATH.exists():
        return []
    with OPERATORS_PATH.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = []
        for raw in reader:
            # Be tolerant of Excel's UTF-8 BOM and case/spacing changes in headers.
            row = {str(k or "").strip().lstrip("\ufeff").lower(): v for k, v in raw.items()}
            operator = str(row.get("operator") or "").strip()
            target_num = str(row.get("target_num") or "").strip()
            if not operator or not target_num or target_num.startswith("<"):
                continue
            rows.append({
                "operator": operator,
                "format": str(row.get("format") or "").strip(),
                "target_num": target_num,
            })
        return rows


@app.get("/", response_class=HTMLResponse)
def dashboard(user: dict = Depends(current_user)):
    page = (BASE_DIR / "dashboard" / "index.html").read_text(encoding="utf-8")
    page = page.replace("__USERNAME__", html.escape(user["username"]))
    page = page.replace("__ROLE__", html.escape(user["role"]))
    return HTMLResponse(page, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@app.get("/api/status")
def status_summary(_user: dict = Depends(current_user)):
    return store.dashboard_counts()


@app.get("/api/requests")
def requests_list(status_filter: Optional[str] = None, _user: dict = Depends(current_user)):
    return store.list_requests(status=status_filter or "", limit=300)


@app.get("/api/operators")
def operators_list(_user: dict = Depends(current_user)):
    return read_operator_routes()


@app.post("/api/requests/{request_id}/review")
def review(request_id: str, body: ReviewBody, user: dict = Depends(current_user)):
    routes = read_operator_routes()
    if not any(r["operator"].strip().lower() == body.operator.strip().lower() for r in routes):
        raise HTTPException(status_code=400, detail="Operator is not configured with a valid service route")
    try:
        existing = store.get_request(request_id)
        if not existing:
            raise LookupError("Request not found")
        requester_suffix = existing["requester_mobile"][-4:]
        consent_text = (
            f"Location request from number ending {requester_suffix}. ID: {existing['request_id']}. "
            f"Reply YES or NO followed by ID. YES means you agree to share your location."
        )
        # Approval and the corresponding consent-SMS outbox record commit together.
        row = store.review_request(
            request_id, body.operator, body.assignment_code, body.authorization_ref,
            user["username"], consent_text=consent_text,
        )
        return {"ok": True, "request": row, "message": "Consent SMS queued for target"}
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/requests/{request_id}/reject")
def reject(request_id: str, body: RejectBody, user: dict = Depends(current_user)):
    try:
        row = store.reject_request(request_id, body.reason, user["username"])
        return {"ok": True, "request": row}
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/outbox/{outbox_id}/retry")
def retry_sms(outbox_id: int, body: RetryBody, user: dict = Depends(current_user)):
    if not body.gateway_checked:
        raise HTTPException(status_code=400, detail="Confirm that you checked the Android gateway history first")
    try:
        store.retry_outbox(outbox_id, user["username"], body.reason)
        return {"ok": True, "message": "SMS queued for one manual retry"}
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/allowlist")
def allowlist_list(_user: dict = Depends(admin_user)):
    return store.list_allowed_senders()


@app.post("/api/allowlist")
def allowlist_add(body: AllowlistBody, user: dict = Depends(admin_user)):
    try:
        phone = store.add_allowed_sender(body.phone, body.label, body.note, user["username"])
        return {"ok": True, "phone": phone}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/allowlist/{phone}/disable")
def allowlist_disable(phone: str, user: dict = Depends(admin_user)):
    try:
        changed = store.set_allowed_sender_active(phone, False, user["username"])
        if not changed:
            raise HTTPException(status_code=404, detail="Allowlisted number not found")
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/audit")
def audit_list(_user: dict = Depends(current_user)):
    return store.list_audit(150)


def create_server(host: str = "127.0.0.1", port: int = 8787):
    """Return a configured Uvicorn Server; callers run it in a managed thread."""
    import uvicorn
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("The dashboard only binds to loopback. Use a TLS reverse proxy for remote operator access.")
    app.state.allowed_hosts = {f"{h}:{int(port)}" for h in ("127.0.0.1", "localhost", "[::1]")}
    config = uvicorn.Config(app, host=host, port=int(port), log_level="warning", access_log=False)
    return uvicorn.Server(config)
