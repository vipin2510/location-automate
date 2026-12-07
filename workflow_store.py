"""SQLite workflow store for consent-gated incoming SMS requests.

This module deliberately keeps request intake, allowlisting, consent evidence,
operator review, audit events and outbound replies separate from the legacy
CSV/XLSX result workbook.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "workflow.db"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _mask_phone(value: str) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return "***" + digits[-4:] if len(digits) >= 4 else "***"


def normalize_phone(raw: Any, country_code: str = "91") -> str:
    value = str(raw or "").strip()
    digits = re.sub(r"\D", "", value)
    if len(digits) == 10 and digits[0] in "6789":
        return f"+{country_code}{digits}"
    if digits.startswith(country_code) and len(digits) == len(country_code) + 10 and digits[len(country_code)] in "6789":
        return f"+{digits}"
    # This project currently routes Indian mobile numbers only. Reject
    # international numbers here rather than accepting requests the existing
    # operator-routing engine cannot process.
    return ""


class _ClosingConnection(sqlite3.Connection):
    """`with connect() as db` commits/rolls back AND closes the connection.

    The stock sqlite3 context manager never closes, which leaked a handle (and
    WAL sidecar locks) on every call from the poller, outbox worker and API.
    """

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, factory=_ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 15000")
    # Request, consent and result data are sensitive. Restrict the database and
    # SQLite sidecar files to the current OS user where POSIX permissions exist.
    try:
        path.chmod(0o600)
        for sidecar in (Path(str(path) + "-wal"), Path(str(path) + "-shm")):
            if sidecar.exists():
                sidecar.chmod(0o600)
    except OSError:
        # Windows ACLs control access there; do not make normal DB usage fail.
        pass
    return conn


def init_db(db_path: Path | str | None = None) -> None:
    with connect(db_path) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS accounts (
            username TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin','operator')),
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS allowed_senders (
            phone TEXT PRIMARY KEY,
            label TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS requests (
            request_id TEXT PRIMARY KEY,
            inbound_key TEXT NOT NULL UNIQUE,
            requester_mobile TEXT NOT NULL,
            target_mobile TEXT NOT NULL,
            raw_message TEXT NOT NULL,
            status TEXT NOT NULL,
            operator TEXT NOT NULL DEFAULT '',
            assignment_code TEXT NOT NULL DEFAULT '',
            authorization_ref TEXT NOT NULL DEFAULT '',
            reviewed_by TEXT NOT NULL DEFAULT '',
            reviewed_at TEXT NOT NULL DEFAULT '',
            consent_message_key TEXT NOT NULL DEFAULT '',
            consent_reply TEXT NOT NULL DEFAULT '',
            consent_confirmed_at TEXT NOT NULL DEFAULT '',
            consent_declined_at TEXT NOT NULL DEFAULT '',
            result_lat TEXT NOT NULL DEFAULT '',
            result_long TEXT NOT NULL DEFAULT '',
            maps_link TEXT NOT NULL DEFAULT '',
            response_status TEXT NOT NULL DEFAULT '',
            response_sent_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            idempotency_key TEXT NOT NULL UNIQUE,
            request_id TEXT NOT NULL DEFAULT '',
            destination TEXT NOT NULL,
            body TEXT NOT NULL,
            purpose TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            gateway_message_id TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_requests_status_created ON requests(status, created_at);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_request_per_target ON requests(target_mobile)
          WHERE status IN ('pending_review','awaiting_consent','consent_confirmed','queued','completed_pending_reply');
        CREATE INDEX IF NOT EXISTS idx_outbox_status_created ON outbox(status, created_at);
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor TEXT NOT NULL,
            action TEXT NOT NULL,
            request_id TEXT NOT NULL DEFAULT '',
            details_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        """)


def _audit(db: sqlite3.Connection, actor: str, action: str, request_id: str = "", details: dict | None = None) -> None:
    db.execute(
        "INSERT INTO audit_log(actor,action,request_id,details_json,created_at) VALUES(?,?,?,?,?)",
        (actor or "system", action, request_id, json.dumps(details or {}, ensure_ascii=False), utc_now()),
    )


def make_password_hash(password: str, *, salt: bytes | None = None) -> str:
    if len(password) < 12:
        raise ValueError("Password must be at least 12 characters")
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310_000)
    return f"pbkdf2_sha256$310000${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, rounds, salt_hex, digest_hex = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        test = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(rounds)).hex()
        return hmac.compare_digest(test, digest_hex)
    except (ValueError, TypeError):
        return False


def create_account(username: str, password: str, role: str = "operator", db_path=None) -> None:
    username = str(username or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,40}", username):
        raise ValueError("Username must be 3-40 characters: letters, digits, dot, underscore or hyphen")
    if role not in {"admin", "operator"}:
        raise ValueError("Role must be admin or operator")
    password_hash = make_password_hash(password)
    with connect(db_path) as db:
        db.execute(
            "INSERT INTO accounts(username,password_hash,role,active,created_at) VALUES(?,?,?,?,?)",
            (username, password_hash, role, 1, utc_now()),
        )
        _audit(db, username, "account_created", details={"role": role})


def get_account(username: str, db_path=None) -> dict | None:
    with connect(db_path) as db:
        row = db.execute("SELECT username,password_hash,role,active FROM accounts WHERE username=?", (username,)).fetchone()
        return dict(row) if row else None


def add_allowed_sender(phone: str, label: str = "", note: str = "", actor: str = "admin", db_path=None) -> str:
    normalized = normalize_phone(phone)
    if not normalized:
        raise ValueError("Enter a valid mobile number")
    now = utc_now()
    with connect(db_path) as db:
        db.execute("""
            INSERT INTO allowed_senders(phone,label,active,note,created_at,updated_at)
            VALUES(?,?,1,?,?,?)
            ON CONFLICT(phone) DO UPDATE SET label=excluded.label,active=1,note=excluded.note,updated_at=excluded.updated_at
        """, (normalized, str(label or "").strip(), str(note or "").strip(), now, now))
        _audit(db, actor, "allowlist_add_or_enable", details={"phone": normalized})
    return normalized


def set_allowed_sender_active(phone: str, active: bool, actor: str = "admin", db_path=None) -> bool:
    normalized = normalize_phone(phone)
    if not normalized:
        raise ValueError("Invalid mobile number")
    with connect(db_path) as db:
        cur = db.execute("UPDATE allowed_senders SET active=?,updated_at=? WHERE phone=?", (1 if active else 0, utc_now(), normalized))
        if cur.rowcount:
            _audit(db, actor, "allowlist_enabled" if active else "allowlist_disabled", details={"phone": normalized})
        return cur.rowcount > 0


def is_allowed_sender(phone: str, db_path=None) -> bool:
    normalized = normalize_phone(phone)
    if not normalized:
        return False
    with connect(db_path) as db:
        row = db.execute("SELECT active FROM allowed_senders WHERE phone=?", (normalized,)).fetchone()
        return bool(row and row["active"])


def list_allowed_senders(db_path=None) -> list[dict]:
    with connect(db_path) as db:
        return [dict(r) for r in db.execute("SELECT phone,label,active,note,created_at,updated_at FROM allowed_senders ORDER BY created_at DESC")]


def create_request(inbound_key: str, sender: str, target: str, raw_message: str, received_at: str = "", db_path=None, ack_template: str | None = None) -> tuple[dict, bool]:
    sender_n = normalize_phone(sender)
    target_n = normalize_phone(target)
    if not sender_n or not target_n:
        raise ValueError("Sender and target must be valid mobile numbers")
    if sender_n == target_n:
        raise ValueError("Requester and target cannot be the same number")
    now = received_at or utc_now()
    with connect(db_path) as db:
        existing = db.execute("SELECT * FROM requests WHERE inbound_key=?", (inbound_key,)).fetchone()
        if existing:
            return dict(existing), False
        allowed = db.execute("SELECT active FROM allowed_senders WHERE phone=?", (sender_n,)).fetchone()
        if not allowed or not allowed["active"]:
            raise PermissionError("Requester is not on the active allowlist")
        active = db.execute("SELECT request_id FROM requests WHERE target_mobile=? AND status IN "
                            "('pending_review','awaiting_consent','consent_confirmed','queued','completed_pending_reply')", (target_n,)).fetchone()
        if active:
            raise ValueError("This target already has an active request")
        request_id = uuid.uuid4().hex.upper()
        try:
            db.execute("""
                INSERT INTO requests(request_id,inbound_key,requester_mobile,target_mobile,raw_message,status,created_at,updated_at)
                VALUES(?,?,?,?,?,'pending_review',?,?)
            """, (request_id, inbound_key, sender_n, target_n, str(raw_message), now, now))
        except sqlite3.IntegrityError as exc:
            if "idx_one_active_request_per_target" in str(exc) or "UNIQUE constraint failed: requests.target_mobile" in str(exc):
                raise ValueError("This target already has an active request") from exc
            raise
        _audit(db, sender_n, "request_received", request_id, {"target_mobile": target_n})
        if ack_template is not None:
            ack_body = str(ack_template).format(request_id=request_id)
            db.execute("""
                INSERT OR IGNORE INTO outbox(idempotency_key,request_id,destination,body,purpose,status,created_at,updated_at)
                VALUES(?,?,?,?,?,'pending',?,?)
            """, (f"ack:{inbound_key}", request_id, sender_n, ack_body,
                  "request_acknowledgement", now, now))
        row = db.execute("SELECT * FROM requests WHERE request_id=?", (request_id,)).fetchone()
        return dict(row), True


def get_request(request_id: str, db_path=None) -> dict | None:
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM requests WHERE request_id=?", (str(request_id).upper(),)).fetchone()
        return dict(row) if row else None


def list_requests(status: str = "", limit: int = 200, db_path=None) -> list[dict]:
    limit = min(max(int(limit), 1), 500)
    with connect(db_path) as db:
        select = """
            SELECT r.*,
              (SELECT o.status FROM outbox o WHERE o.request_id=r.request_id AND o.purpose='target_consent_request' ORDER BY o.id DESC LIMIT 1) AS consent_sms_status,
              (SELECT o.id FROM outbox o WHERE o.request_id=r.request_id AND o.purpose='target_consent_request' ORDER BY o.id DESC LIMIT 1) AS consent_outbox_id,
              (SELECT o.error FROM outbox o WHERE o.request_id=r.request_id AND o.purpose='target_consent_request' ORDER BY o.id DESC LIMIT 1) AS consent_sms_error,
              (SELECT o.status FROM outbox o WHERE o.request_id=r.request_id AND o.purpose='location_result' ORDER BY o.id DESC LIMIT 1) AS result_sms_status,
              (SELECT o.id FROM outbox o WHERE o.request_id=r.request_id AND o.purpose='location_result' ORDER BY o.id DESC LIMIT 1) AS result_outbox_id,
              (SELECT o.error FROM outbox o WHERE o.request_id=r.request_id AND o.purpose='location_result' ORDER BY o.id DESC LIMIT 1) AS result_sms_error
            FROM requests r
        """
        if status:
            rows = db.execute(select + " WHERE r.status=? ORDER BY r.created_at DESC LIMIT ?", (status, limit))
        else:
            rows = db.execute(select + " ORDER BY r.created_at DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]


def review_request(request_id: str, operator: str, assignment_code: str, authorization_ref: str, actor: str, db_path=None, consent_text: str | None = None) -> dict:
    operator = str(operator or "").strip()
    assignment_code = str(assignment_code or "").strip()
    authorization_ref = str(authorization_ref or "").strip()
    if not operator:
        raise ValueError("Select an operator")
    if not assignment_code:
        raise ValueError("Enter the assignment code")
    if not authorization_ref:
        raise ValueError("An authorisation/case reference is required")
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM requests WHERE request_id=?", (request_id.upper(),)).fetchone()
        if not row:
            raise LookupError("Request not found")
        if row["status"] != "pending_review":
            raise ValueError(f"Request is not awaiting review (status: {row['status']})")
        now = utc_now()
        db.execute("""
            UPDATE requests SET operator=?,assignment_code=?,authorization_ref=?,reviewed_by=?,reviewed_at=?,status='awaiting_consent',updated_at=?
            WHERE request_id=?
        """, (operator, assignment_code, authorization_ref, actor, now, now, request_id.upper()))
        _audit(db, actor, "operator_review_approved_consent_requested", request_id.upper(), {
            "operator": operator, "assignment_code": assignment_code, "authorization_ref": authorization_ref
        })
        if consent_text is not None:
            destination = row["target_mobile"]
            db.execute("""
                INSERT OR IGNORE INTO outbox(idempotency_key,request_id,destination,body,purpose,status,created_at,updated_at)
                VALUES(?,?,?,?,?,'pending',?,?)
            """, (f"consent:{request_id.upper()}", request_id.upper(), destination,
                  str(consent_text), "target_consent_request", now, now))
        return dict(db.execute("SELECT * FROM requests WHERE request_id=?", (request_id.upper(),)).fetchone())


def queue_outbox(idempotency_key: str, destination: str, body: str, purpose: str, request_id: str = "", db_path=None) -> int:
    dest = normalize_phone(destination)
    if not dest:
        raise ValueError("Invalid SMS destination")
    now = utc_now()
    with connect(db_path) as db:
        db.execute("""
            INSERT OR IGNORE INTO outbox(idempotency_key,request_id,destination,body,purpose,status,created_at,updated_at)
            VALUES(?,?,?,?,?,'pending',?,?)
        """, (idempotency_key, request_id.upper(), dest, str(body), purpose, now, now))
        row = db.execute("SELECT id FROM outbox WHERE idempotency_key=?", (idempotency_key,)).fetchone()
        return int(row["id"])


def record_target_consent(request_id: str, sender: str, decision: str, raw_reply: str, inbound_key: str, db_path=None) -> dict:
    sender_n = normalize_phone(sender)
    decision = decision.upper()
    if decision not in {"YES", "NO"}:
        raise ValueError("Consent decision must be YES or NO")
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM requests WHERE request_id=?", (request_id.upper(),)).fetchone()
        if not row:
            raise LookupError("Unknown consent request")
        if sender_n != row["target_mobile"]:
            raise PermissionError("Consent reply must come from the target mobile number")
        if row["status"] != "awaiting_consent":
            # Idempotent duplicate replies are safe; every other state is rejected.
            if row["consent_message_key"] == inbound_key and row["consent_reply"] == decision:
                return dict(row)
            raise ValueError(f"Request is not awaiting target consent (status: {row['status']})")
        now = utc_now()
        if decision == "YES":
            db.execute("""
                UPDATE requests SET status='consent_confirmed',consent_message_key=?,consent_reply='YES',consent_confirmed_at=?,updated_at=?
                WHERE request_id=?
            """, (inbound_key, now, now, request_id.upper()))
        else:
            db.execute("""
                UPDATE requests SET status='declined',consent_message_key=?,consent_reply='NO',consent_declined_at=?,updated_at=?
                WHERE request_id=?
            """, (inbound_key, now, now, request_id.upper()))
        # The consent event and request ID are sufficient for audit purposes.
        # Do not persist the raw SMS text or a full phone number in audit metadata.
        _audit(db, _mask_phone(sender_n), f"target_consent_{decision.lower()}", request_id.upper(), {})
        return dict(db.execute("SELECT * FROM requests WHERE request_id=?", (request_id.upper(),)).fetchone())


def mark_queued(request_id: str, actor: str = "system", db_path=None) -> None:
    with connect(db_path) as db:
        row = db.execute("SELECT status FROM requests WHERE request_id=?", (request_id.upper(),)).fetchone()
        if not row:
            raise LookupError("Request not found")
        if row["status"] == "queued":
            return
        if row["status"] != "consent_confirmed":
            raise ValueError("Target consent has not been confirmed")
        db.execute("UPDATE requests SET status='queued',updated_at=? WHERE request_id=?", (utc_now(), request_id.upper()))
        _audit(db, actor, "request_queued_for_operator_service", request_id.upper())


def reject_request(request_id: str, reason: str, actor: str, db_path=None) -> dict:
    reason = str(reason or "Rejected by operator").strip()[:300]
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM requests WHERE request_id=?", (request_id.upper(),)).fetchone()
        if not row:
            raise LookupError("Request not found")
        if row["status"] not in {"pending_review", "awaiting_consent"}:
            raise ValueError(f"Cannot reject request in status {row['status']}")
        now = utc_now()
        db.execute("UPDATE requests SET status='rejected',updated_at=? WHERE request_id=?", (now, request_id.upper()))
        # A consent request that has not left the outbox must not be sent after rejection.
        db.execute("UPDATE outbox SET status='cancelled',error='Request rejected before SMS submission',updated_at=? "
                   "WHERE request_id=? AND purpose='target_consent_request' AND status='pending'",
                   (now, request_id.upper()))
        _audit(db, actor, "request_rejected", request_id.upper(), {"reason": reason})
        result = dict(db.execute("SELECT * FROM requests WHERE request_id=?", (request_id.upper(),)).fetchone())
        message = f"Your request {request_id.upper()} was not approved. {reason}"
        db.execute("""
            INSERT OR IGNORE INTO outbox(idempotency_key,request_id,destination,body,purpose,status,created_at,updated_at)
            VALUES(?,?,?,?,?,'pending',?,?)
        """, (f"rejected:{request_id.upper()}", request_id.upper(), result["requester_mobile"],
              message, "request_rejected", now, now))
    return result


def mark_request_completed(request_id: str, lat: str, lng: str, maps_link: str, response_template: str, db_path=None) -> dict | None:
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM requests WHERE request_id=?", (request_id.upper(),)).fetchone()
        if not row:
            return None
        if row["status"] in {"completed", "completed_pending_reply"}:
            return dict(row)
        if row["status"] != "queued":
            raise ValueError(f"Request is not in queued state (status: {row['status']})")
        fields = {**dict(row), "lat": lat, "long": lng, "maps_link": maps_link}
        try:
            body = response_template.format(**fields).strip()
        except (KeyError, IndexError, ValueError, AttributeError):
            # A mistyped placeholder in config must not wedge result delivery.
            body = ("Your request {request_id} is complete. Assignment: {assignment_code}. Map: {maps_link}").format(**fields)
        now = utc_now()
        db.execute("""
            UPDATE requests SET status='completed_pending_reply',result_lat=?,result_long=?,maps_link=?,response_status='pending',updated_at=?
            WHERE request_id=?
        """, (lat, lng, maps_link, now, request_id.upper()))
        _audit(db, "system", "location_result_recorded_response_queued", request_id.upper())
        db.execute("""
            INSERT OR IGNORE INTO outbox(idempotency_key,request_id,destination,body,purpose,status,created_at,updated_at)
            VALUES(?,?,?,?,?,'pending',?,?)
        """, (f"result:{request_id.upper()}", request_id.upper(), row["requester_mobile"], body, "location_result", now, now))
        return dict(db.execute("SELECT * FROM requests WHERE request_id=?", (request_id.upper(),)).fetchone())


def _queue_notice(db, key: str, request_id: str, destination: str, body: str, purpose: str, now: str) -> None:
    db.execute("""
        INSERT OR IGNORE INTO outbox(idempotency_key,request_id,destination,body,purpose,status,created_at,updated_at)
        VALUES(?,?,?,?,?,'pending',?,?)
    """, (key, request_id, destination, body, purpose, now, now))


def mark_request_failed(request_id: str, reason: str, actor: str = "system", db_path=None) -> bool:
    """Close a consented request whose operator SMS definitely could not be sent.

    Releases the one-active-request-per-target slot and tells the requester.
    Returns False when the request was not in a state that can fail.
    """
    rid = str(request_id).upper()
    reason = str(reason or "Processing failed")[:200]
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM requests WHERE request_id=?", (rid,)).fetchone()
        if not row or row["status"] not in {"consent_confirmed", "queued"}:
            return False
        now = utc_now()
        db.execute("UPDATE requests SET status='failed',updated_at=? WHERE request_id=?", (now, rid))
        _audit(db, actor, "request_failed", rid, {"reason": reason})
        _queue_notice(db, f"failed:{rid}", rid, row["requester_mobile"],
                      f"Request {rid} could not be processed. No location was obtained.", "request_failed_notice", now)
        return True


def expire_stale_requests(awaiting_consent_hours: float = 24, queued_hours: float = 24, db_path=None) -> int:
    """Expire requests whose consent or operator reply never arrived.

    Without this a single unanswered consent SMS (or a lost operator reply)
    would block that target number permanently via the unique active index.
    A late YES after expiry is rejected because the status is no longer
    'awaiting_consent'; a late location reply is not forwarded.
    """
    now_dt = datetime.now(timezone.utc)
    count = 0
    with connect(db_path) as db:
        for status, hours, text in (
            ("awaiting_consent", awaiting_consent_hours, "Request {rid} expired: the target did not confirm consent in time. No location request was submitted."),
            ("queued", queued_hours, "Request {rid} expired: no location result was received in time."),
        ):
            if hours <= 0:
                continue
            rows = db.execute("SELECT request_id,requester_mobile,updated_at FROM requests WHERE status=?", (status,)).fetchall()
            for row in rows:
                try:
                    age = (now_dt - datetime.fromisoformat(row["updated_at"])).total_seconds() / 3600
                except ValueError:
                    continue
                if age < hours:
                    continue
                rid = row["request_id"]
                now = utc_now()
                db.execute("UPDATE requests SET status='expired',updated_at=? WHERE request_id=? AND status=?", (now, rid, status))
                db.execute("UPDATE outbox SET status='cancelled',error='Request expired before SMS submission',updated_at=? "
                           "WHERE request_id=? AND purpose='target_consent_request' AND status='pending'", (now, rid))
                _audit(db, "system", "request_expired", rid, {"from_status": status})
                _queue_notice(db, f"expired:{rid}", rid, row["requester_mobile"], text.format(rid=rid), "request_expired_notice", now)
                count += 1
    return count


def claim_next_outbox(db_path=None) -> dict | None:
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM outbox WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
        if not row:
            return None
        now = utc_now()
        cur = db.execute("UPDATE outbox SET status='sending',attempts=attempts+1,updated_at=? WHERE id=? AND status='pending'", (now, row["id"]))
        if cur.rowcount != 1:
            return None
        result = dict(db.execute("SELECT * FROM outbox WHERE id=?", (row["id"],)).fetchone())
        _audit(db, "system", "outbox_submission_started", result.get("request_id", ""), {"outbox_id": result["id"], "purpose": result["purpose"]})
        return result


def finish_outbox(outbox_id: int, status: str, error: str = "", gateway_message_id: str = "", db_path=None) -> None:
    if status not in {"sent", "failed", "unknown"}:
        raise ValueError("Invalid outbox final status")
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone()
        if not row:
            return
        now = utc_now()
        db.execute("UPDATE outbox SET status=?,error=?,gateway_message_id=?,updated_at=? WHERE id=?",
                   (status, str(error)[:500], str(gateway_message_id)[:120], now, outbox_id))
        if row["purpose"] == "location_result":
            db.execute("UPDATE requests SET response_status=?,response_sent_at=?,status=? ,updated_at=? WHERE request_id=?",
                       (status, now if status == "sent" else "", "completed" if status == "sent" else "completed_pending_reply", now, row["request_id"]))
        _audit(db, "system", f"outbox_{status}", row["request_id"], {"outbox_id": outbox_id, "error": str(error)[:200]})


def retry_outbox(outbox_id: int, actor: str, reason: str, db_path=None) -> None:
    reason = str(reason or "").strip()[:300]
    if len(reason) < 5:
        raise ValueError("Enter a short reason for the manual retry")
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM outbox WHERE id=?", (int(outbox_id),)).fetchone()
        if not row:
            raise LookupError("Outbound message not found")
        if row["status"] not in {"failed", "unknown"}:
            raise ValueError(f"Only failed or unknown messages can be manually retried (status: {row['status']})")
        if row["purpose"] == "target_consent_request":
            req = db.execute("SELECT status FROM requests WHERE request_id=?", (row["request_id"],)).fetchone()
            if not req or req["status"] != "awaiting_consent":
                raise ValueError("The consent request is no longer awaiting consent (rejected, declined, expired or completed); it cannot be re-sent")
        db.execute("UPDATE outbox SET status='pending',error='',updated_at=? WHERE id=?", (utc_now(), int(outbox_id)))
        _audit(db, actor, "outbox_manual_retry_authorised", row["request_id"], {
            "outbox_id": int(outbox_id), "previous_status": row["status"], "reason": reason,
        })


def mark_interrupted_outbox_unknown(db_path=None) -> int:
    with connect(db_path) as db:
        rows = db.execute("SELECT id,request_id FROM outbox WHERE status='sending'").fetchall()
        if rows:
            now = utc_now()
            db.execute("UPDATE outbox SET status='unknown',error='Process stopped during submission; verify gateway history before any manual retry',updated_at=? WHERE status='sending'", (now,))
            for row in rows:
                _audit(db, "system", "outbox_interrupted_unknown", row["request_id"], {"outbox_id": row["id"]})
        return len(rows)


def dashboard_counts(db_path=None) -> dict:
    with connect(db_path) as db:
        requests = {r["status"]: r["n"] for r in db.execute("SELECT status,COUNT(*) AS n FROM requests GROUP BY status")}
        outbox = {r["status"]: r["n"] for r in db.execute("SELECT status,COUNT(*) AS n FROM outbox GROUP BY status")}
        return {"requests": requests, "outbox": outbox, "allowlisted": db.execute("SELECT COUNT(*) FROM allowed_senders WHERE active=1").fetchone()[0]}


def list_audit(limit: int = 100, db_path=None) -> list[dict]:
    with connect(db_path) as db:
        rows = db.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (min(max(limit, 1), 500),)).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["details"] = json.loads(item.pop("details_json"))
            except ValueError:
                item["details"] = {}
            out.append(item)
        return out
