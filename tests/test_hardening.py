"""Regression tests for the Session-1 audit fixes (all offline, mocked gateway)."""
import sqlite3

import pytest

import sms_tool as app
import workflow_store as store
import workflow_api

REQ = "9876543210"
TARGET = "9999999999"
SERVICE = "1234567890"
OPS = {"jio": {"format": "{num}", "target_num": SERVICE}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "workflow.db")
    store.init_db()
    monkeypatch.setattr(app, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app, "CONFIG", {"workflow": {}})
    monkeypatch.setattr(app, "operators", dict(OPS))
    monkeypatch.setattr(app, "save_table", lambda: True)
    monkeypatch.setattr(app, "refresh_operators_if_changed", lambda: None)
    monkeypatch.setattr(app, "dirty", True)  # keep sender_pass from reloading a file
    monkeypatch.setattr(app, "rows", [])
    return tmp_path


def queued_request(operator="Jio", target=TARGET, key="k1"):
    store.add_allowed_sender(REQ, "Dispatcher")
    req, _ = store.create_request(key, REQ, target, f"LOC {target}")
    rid = req["request_id"]
    store.review_request(rid, operator, "X", "CASE-1", "op1")
    store.record_target_consent(rid, target, "YES", "YES", f"c-{key}")
    store.mark_queued(rid)
    return rid


def workflow_row(rid, status="sent", operator="Jio"):
    return {"mobile": "+91" + TARGET, "operator": operator, "status": status, "sent_at": "2026-12-04 10:00:00",
            "reply": "", "reply_at": "", "lat": "", "long": "", "maps_link": "", "request_id": rid,
            "requester_mobile": "+91" + REQ, "assignment_code": "X", "target_num": "", "message": ""}


LOCATION_SMS = f"MOB 91{TARGET} Lat: 19.0760 Long: 72.8777"


# ---- spoofed location replies -------------------------------------------------
def test_location_from_untrusted_sender_is_not_forwarded(env, monkeypatch):
    rid = queued_request()
    row = workflow_row(rid)
    monkeypatch.setattr(app, "rows", [row])
    assert app.record_reply("+919000000001", LOCATION_SMS, "2026-12-04T10:20:00Z") is False
    assert store.get_request(rid)["status"] == "queued"
    assert row["lat"] == "" and not store.list_requests(status="completed_pending_reply")


def test_location_from_configured_operator_service_is_accepted(env, monkeypatch):
    rid = queued_request()
    monkeypatch.setattr(app, "rows", [workflow_row(rid)])
    assert app.record_reply("+91" + SERVICE, LOCATION_SMS, "2026-12-04T10:20:00Z") is True
    assert store.get_request(rid)["status"] == "completed_pending_reply"


def test_alphanumeric_operator_header_only_trusted_when_configured(env, monkeypatch):
    rid = queued_request()
    monkeypatch.setattr(app, "rows", [workflow_row(rid)])
    assert app.record_reply("AD-OPSVC", LOCATION_SMS, "t") is False
    monkeypatch.setattr(app, "CONFIG", {"workflow": {"trusted_reply_senders": ["OPSVC"]}})
    assert app.record_reply("AD-OPSVC", LOCATION_SMS, "t") is True


def test_legacy_rows_without_request_id_keep_content_matching(env, monkeypatch):
    row = workflow_row("")
    monkeypatch.setattr(app, "rows", [row])
    assert app.record_reply("+919000000001", LOCATION_SMS, "t") is True
    assert row["status"] == "replied"


# ---- consent enforced at send time ---------------------------------------------
def test_sender_pass_never_sends_unconsented_workflow_row(env, monkeypatch):
    store.add_allowed_sender(REQ, "Dispatcher")
    req, _ = store.create_request("k2", REQ, TARGET, "LOC")  # still pending_review
    row = workflow_row(req["request_id"], status="")
    monkeypatch.setattr(app, "rows", [row])
    monkeypatch.setattr(app, "send_sms_rate_limited", lambda *a: pytest.fail("SMS must not be sent"))
    app.sender_pass()
    assert row["status"].startswith("blocked")


def test_sender_pass_sends_consented_row_exactly_once(env, monkeypatch):
    rid = queued_request()
    row = workflow_row(rid, status="")
    sent = []
    monkeypatch.setattr(app, "rows", [row])
    monkeypatch.setattr(app, "reserve_daily_send_slot", lambda: True)
    monkeypatch.setattr(app, "send_sms_rate_limited", lambda nums, text: sent.append((nums, text)) or {"id": "g1"})
    app.sender_pass()
    app.sender_pass()
    assert len(sent) == 1 and row["status"] == "sent"
    assert sent[0][0] == ["+" + "91" + SERVICE]


def test_definite_send_failure_releases_request_and_notifies_requester(env, monkeypatch):
    rid = queued_request(operator="Jio")
    row = workflow_row(rid, status="", operator="Nowhere")
    monkeypatch.setattr(app, "rows", [row])
    monkeypatch.setattr(app, "send_sms_rate_limited", lambda *a: pytest.fail("no route, nothing to send"))
    app.sender_pass()
    assert store.get_request(rid)["status"] == "failed"
    purposes = [store.claim_next_outbox()["purpose"] for _ in range(1)]
    assert "request_failed_notice" in purposes
    # the target can be requested again once the failed request no longer blocks it
    store.create_request("k-new", REQ, TARGET, "LOC")


# ---- inbox poison message ------------------------------------------------------
def test_poison_inbox_message_is_quarantined_not_blocking(env, monkeypatch):
    bad = {"id": "1", "sender": "+919111111111", "createdAt": "2026-12-04T10:00:00Z", "contentPreview": "bad"}
    good = {"id": "2", "sender": "+919222222222", "createdAt": "2026-12-04T10:01:00Z", "contentPreview": "good"}
    seen, handled = set(), []
    monkeypatch.setattr(app, "seen_inbox_ids", seen)
    monkeypatch.setattr(app, "legacy_seen_ids", set())
    monkeypatch.setattr(app, "seen_file_existed", True)
    monkeypatch.setattr(app, "last_inbox_created_at", "")
    monkeypatch.setattr(app, "inbox_online", True)
    monkeypatch.setattr(app, "inbox_failures", {})
    monkeypatch.setattr(app, "fetch_inbox", lambda **kw: [bad, good])
    monkeypatch.setattr(app, "remember_inbox_message", lambda m: seen.add(app.inbox_fingerprint(m)))

    def process(sender, text, message, received_at, quiet=False):
        if text == "bad":
            raise RuntimeError("boom")
        handled.append(text)

    monkeypatch.setattr(app, "process_incoming_sms", process)
    for _ in range(app.MAX_INBOX_FAILURES - 1):
        app.poll_inbox()
        assert handled == []  # ordering preserved while retries remain
    app.poll_inbox()
    assert handled == ["good"]
    assert app.inbox_fingerprint(bad) in seen


# ---- expiry / retry guards ------------------------------------------------------
def _age(request_id, hours):
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    with store.connect() as db:
        db.execute("UPDATE requests SET updated_at=? WHERE request_id=?", (old, request_id))


def test_unanswered_consent_expires_and_late_yes_is_rejected(env):
    store.add_allowed_sender(REQ, "D")
    req, _ = store.create_request("k3", REQ, TARGET, "LOC")
    rid = req["request_id"]
    store.review_request(rid, "Jio", "X", "CASE-3", "op", consent_text="consent please")
    assert store.expire_stale_requests(24, 24) == 0
    _age(rid, 25)
    assert store.expire_stale_requests(24, 24) == 1
    assert store.get_request(rid)["status"] == "expired"
    with pytest.raises(ValueError):
        store.record_target_consent(rid, TARGET, "YES", "YES", "late")
    with store.connect() as db:  # unsent consent SMS is cancelled, requester is told
        states = {r["purpose"]: r["status"] for r in db.execute("SELECT purpose,status FROM outbox")}
    assert states["target_consent_request"] == "cancelled" and states["request_expired_notice"] == "pending"
    store.create_request("k4", REQ, TARGET, "LOC")  # number is free again


def test_queued_request_without_result_expires(env):
    rid = queued_request()
    _age(rid, 30)
    assert store.expire_stale_requests(24, 24) == 1
    assert store.get_request(rid)["status"] == "expired"


def test_consent_sms_cannot_be_retried_after_rejection(env):
    store.add_allowed_sender(REQ, "D")
    req, _ = store.create_request("k5", REQ, TARGET, "LOC")
    rid = req["request_id"]
    store.review_request(rid, "Jio", "X", "CASE-5", "op", consent_text="consent please")
    item = store.claim_next_outbox()
    store.finish_outbox(item["id"], "unknown", error="timeout")
    store.reject_request(rid, "no", "op")
    with pytest.raises(ValueError, match="no longer awaiting"):
        store.retry_outbox(item["id"], "op", "gateway checked")


# ---- misc ---------------------------------------------------------------------
def test_connections_are_closed(env):
    with store.connect() as db:
        db.execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")


def test_bad_response_template_does_not_wedge_result_delivery(env):
    rid = queued_request()
    out = store.mark_request_completed(rid, "19.1", "72.8", "https://maps.google.com/?q=19.1,72.8", "{nonexistent_field}")
    assert out["status"] == "completed_pending_reply"
    assert rid in store.claim_next_outbox()["body"]


# ---- dashboard hardening --------------------------------------------------------
@pytest.fixture
def client(env, monkeypatch):
    from fastapi.testclient import TestClient
    store.create_account("admin-user", "correct horse battery", "admin")
    workflow_api._login_failures.clear()
    return TestClient(workflow_api.app, headers={"X-Requested-With": "LocationAutomate"})


GOOD = ("admin-user", "correct horse battery")


def test_post_without_csrf_header_is_refused(client):
    r = client.post("/api/allowlist", json={"phone": "9876543210"}, auth=GOOD, headers={"X-Requested-With": ""})
    assert r.status_code == 403


def test_foreign_host_and_origin_are_refused(client, monkeypatch):
    workflow_api.app.state.allowed_hosts = {"127.0.0.1:8787"}
    monkeypatch.setattr(workflow_api.app.state, "_state", dict(workflow_api.app.state._state))
    assert client.get("/api/status", auth=GOOD, headers={"Host": "evil.example:8787"}).status_code == 403
    assert client.get("/api/status", auth=GOOD, headers={"Host": "127.0.0.1:8787"}).status_code == 200
    r = client.post("/api/allowlist", json={"phone": "9876543210"}, auth=GOOD,
                    headers={"Host": "127.0.0.1:8787", "Origin": "http://evil.example"})
    assert r.status_code == 403
    workflow_api.app.state.allowed_hosts = None


def test_repeated_bad_logins_are_throttled(client):
    for _ in range(workflow_api._LOGIN_MAX_FAILURES):
        assert client.get("/api/status", auth=("admin-user", "wrong-password-1")).status_code == 401
    assert client.get("/api/status", auth=GOOD).status_code == 429


def test_dashboard_sends_security_headers(client):
    r = client.get("/", auth=GOOD)
    assert r.headers["x-frame-options"] == "DENY" and "default-src 'none'" in r.headers["content-security-policy"]


# ---- configuration validation ------------------------------------------------
@pytest.mark.parametrize("bad", [
    {"consent_ttl_hours": "soon"}, {"result_ttl_hours": -1}, {"strict_reply_sender": "yes"},
    {"trusted_reply_senders": "AD-OPSVC"}, {"trusted_reply_senders": [""]},
])
def test_invalid_new_workflow_settings_are_rejected(monkeypatch, bad):
    cfg = dict(app.CONFIG)
    cfg["workflow"] = {**cfg.get("workflow", {}), **bad}
    monkeypatch.setattr(app, "CONFIG", cfg)
    with pytest.raises(ValueError):
        app.validate_configuration()
