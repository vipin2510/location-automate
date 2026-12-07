import json

import pytest

import workflow_store as store
import sms_tool as app


@pytest.fixture

def isolated_db(tmp_path, monkeypatch):
    path = tmp_path / "workflow.db"
    monkeypatch.setattr(store, "DB_PATH", path)
    store.init_db()
    return path


def test_phone_normalization_and_password_hash(isolated_db):
    assert store.normalize_phone("98765 43210") == "+919876543210"
    assert store.normalize_phone("+91-98765-43210") == "+919876543210"
    assert store.normalize_phone("12345") == ""
    assert store.normalize_phone("+447700900123") == ""  # current operator engine is India-only
    hashed = store.make_password_hash("a-strong-password-123")
    assert store.verify_password("a-strong-password-123", hashed)
    assert not store.verify_password("wrong-password", hashed)


def test_allowlist_and_request_deduplication(isolated_db):
    store.add_allowed_sender("9876543210", "Dispatcher", actor="admin")
    assert store.is_allowed_sender("+919876543210")
    one, created = store.create_request("inbox:1", "+919876543210", "+919999999999", "LOC 9999999999")
    two, created_again = store.create_request("inbox:1", "+919876543210", "9999999999", "LOC 9999999999")
    assert created is True
    assert created_again is False
    assert one["request_id"] == two["request_id"]
    assert len(one["request_id"]) == 32  # 128-bit random request/consent identifier
    assert len(store.list_requests()) == 1


def test_requester_cannot_request_itself(isolated_db):
    with pytest.raises(ValueError, match="cannot be the same"):
        store.create_request("inbox:2", "9876543210", "+919876543210", "LOC 9876543210")


def test_review_requires_operator_assignment_and_authorization(isolated_db):
    store.add_allowed_sender("9876543210", "Dispatcher")
    req, _ = store.create_request("inbox:3", "9876543210", "9999999999", "LOC 9999999999")
    with pytest.raises(ValueError, match="authorisation"):
        store.review_request(req["request_id"], "Jio", "X", "", "operator1")
    updated = store.review_request(req["request_id"], "Jio", "X", "CASE-123", "operator1")
    assert updated["status"] == "awaiting_consent"
    assert updated["authorization_ref"] == "CASE-123"


def test_target_consent_requires_exact_target_and_yes_confirmation(isolated_db):
    store.add_allowed_sender("9876543210", "Dispatcher")
    req, _ = store.create_request("inbox:4", "9876543210", "9999999999", "LOC 9999999999")
    store.review_request(req["request_id"], "Jio", "X", "CASE-44", "operator1")
    with pytest.raises(PermissionError):
        store.record_target_consent(req["request_id"], "+919888888888", "YES", "YES", "sms:a")
    accepted = store.record_target_consent(req["request_id"], "+919999999999", "YES", "YES", "sms:b")
    assert accepted["status"] == "consent_confirmed"
    duplicate = store.record_target_consent(req["request_id"], "+919999999999", "YES", "YES", "sms:b")
    assert duplicate["status"] == "consent_confirmed"


def test_consent_audit_omits_raw_sms_and_masks_sender(isolated_db):
    store.add_allowed_sender("9876543210", "Dispatcher")
    req, _ = store.create_request("inbox-audit", "9876543210", "9999999999", "LOC 9999999999")
    store.review_request(req["request_id"], "Jio", "X", "CASE-AUDIT", "operator1")
    store.record_target_consent(
        req["request_id"], "9999999999", "YES", f"YES {req['request_id']} extra-sensitive-text", "sms:audit"
    )
    event = next(row for row in store.list_audit() if row["action"] == "target_consent_yes")
    assert event["actor"] == "***9999"
    assert event["details"] == {}
    assert "extra-sensitive-text" not in json.dumps(event)


def test_target_can_decline_and_no_request_is_queued(isolated_db):
    store.add_allowed_sender("9876543210")
    req, _ = store.create_request("inbox:5", "9876543210", "9999999999", "LOC 9999999999")
    store.review_request(req["request_id"], "Jio", "Y", "CASE-45", "operator1")
    declined = store.record_target_consent(req["request_id"], "9999999999", "NO", "NO", "sms:no")
    assert declined["status"] == "declined"
    assert store.get_request(req["request_id"])["status"] == "declined"


def test_outbox_is_idempotent_and_interrupted_send_is_unknown(isolated_db):
    one = store.queue_outbox("ack:1", "9876543210", "Received", "ack")
    two = store.queue_outbox("ack:1", "9876543210", "Received", "ack")
    assert one == two
    claimed = store.claim_next_outbox()
    assert claimed["status"] == "sending"
    assert store.mark_interrupted_outbox_unknown() == 1
    assert store.claim_next_outbox() is None


def test_incoming_loc_requires_allowlisted_sender(isolated_db, monkeypatch, tmp_path):
    monkeypatch.setattr(app, "CONFIG", {"workflow": {"request_keyword": "LOC"}})
    msg = {"id": "in-unauth", "sender": "+919111111111", "createdAt": "2026-12-04T10:00:00Z", "contentPreview": "LOC 9999999999"}
    app.process_incoming_sms(msg["sender"], msg["contentPreview"], msg, msg["createdAt"])
    assert store.list_requests() == []
    assert store.dashboard_counts()["outbox"] == {}


def test_incoming_loc_creates_request_and_ack_outbox(isolated_db, monkeypatch):
    store.add_allowed_sender("9876543210", "Dispatcher")
    monkeypatch.setattr(app, "CONFIG", {"workflow": {"request_keyword": "LOC"}})
    msg = {"id": "in-1", "sender": "+919876543210", "createdAt": "2026-12-04T10:00:00Z", "contentPreview": "LOC 9999999999"}
    app.process_incoming_sms(msg["sender"], msg["contentPreview"], msg, msg["createdAt"])
    reqs = store.list_requests()
    assert len(reqs) == 1
    assert reqs[0]["status"] == "pending_review"
    assert reqs[0]["target_mobile"] == "+919999999999"
    assert store.dashboard_counts()["outbox"]["pending"] == 1
    outbox = store.claim_next_outbox()
    assert outbox["purpose"] == "request_acknowledgement"
    assert reqs[0]["request_id"] in outbox["body"]


def test_consent_yes_queues_only_after_sender_matches_target(isolated_db, monkeypatch, tmp_path):
    store.add_allowed_sender("9876543210", "Dispatcher")
    req, _ = store.create_request("source-in", "+919876543210", "+919999999999", "LOC 9999999999")
    store.review_request(req["request_id"], "Jio", "X", "CASE-999", "operator1")
    monkeypatch.setattr(app, "CONFIG", {"workflow": {"request_keyword": "LOC"}})
    data_path = tmp_path / "messages.csv"
    data_path.write_text(",".join(app.HEADERS) + "\n", encoding="utf-8-sig")
    monkeypatch.setattr(app, "DATA_PATH", data_path)
    monkeypatch.setattr(app, "IS_CSV", True)
    monkeypatch.setattr(app, "rows", [])
    monkeypatch.setattr(app, "dirty", False)
    monkeypatch.setattr(app, "operators", {"jio": {"format": "{num}", "target_num": "1234567890"}})
    monkeypatch.setattr(app, "save_table", lambda: True)
    msg = {"messageId": "target-consent-1", "sender": "+919999999999", "receivedAt": "2026-12-04T10:10:00Z", "message": f"YES {req['request_id']}"}
    app.process_incoming_sms(msg["sender"], msg["message"], msg, msg["receivedAt"])
    assert store.get_request(req["request_id"])["status"] == "queued"
    assert len(app.rows) == 1
    assert app.rows[0]["request_id"] == req["request_id"]
    assert app.rows[0]["requester_mobile"] == "+919876543210"
    assert app.rows[0]["operator"] == "Jio"


def test_location_reply_creates_final_outbox_response(isolated_db, monkeypatch):
    store.add_allowed_sender("9876543210", "Dispatcher")
    req, _ = store.create_request("source-2", "+919876543210", "+919999999999", "LOC 9999999999")
    store.review_request(req["request_id"], "Airtel", "Y", "CASE-22", "operator1")
    store.record_target_consent(req["request_id"], "+919999999999", "YES", "YES", "consent-2")
    store.mark_queued(req["request_id"])
    row = {
        "mobile": "+919999999999", "operator": "Airtel", "status": "sent",
        "sent_at": "2026-12-04 10:00:00", "reply": "", "lat": "", "long": "",
        "maps_link": "", "request_id": req["request_id"], "requester_mobile": "+919876543210",
        "assignment_code": "Y",
    }
    monkeypatch.setattr(app, "operators", {"jio": {"format": "{num}", "target_num": "1234567890"}, "airtel": {"format": "{num}", "target_num": "1234567890"}})
    monkeypatch.setattr(app, "rows", [row])
    monkeypatch.setattr(app, "save_table", lambda: True)
    monkeypatch.setattr(app, "CONFIG", {"workflow": {"response_template": "Request {request_id} done. {assignment_code}: {maps_link}"}})
    assert app.record_reply("+911234567890", "MOB 919999999999 Lat: 19.0760 Long: 72.8777", "2026-12-04T10:20:00Z")
    current = store.get_request(req["request_id"])
    assert current["status"] == "completed_pending_reply"
    pending = store.list_requests(status="completed_pending_reply")[0]
    assert pending["result_lat"] == "19.0760"
    out = store.claim_next_outbox()
    assert out["purpose"] == "location_result"
    assert req["request_id"] in out["body"]
    assert "Y" in out["body"]
    assert "https://maps.google.com/?q=19.0760,72.8777" in out["body"]


def test_inbox_fingerprint_matches_poll_and_webhook_aliases():
    poll = {"id": "msg-1", "sender": "+919999999999", "recipient": "+918888888888", "simNumber": 1,
            "createdAt": "2026-12-04T10:00:00Z", "contentPreview": "YES ABCD1234"}
    hook = {"messageId": "msg-1", "sender": "+919999999999", "recipient": "+918888888888", "simNumber": 1,
            "receivedAt": "2026-12-04T10:00:00Z", "message": "YES ABCD1234"}
    assert app.inbox_fingerprint(poll) == app.inbox_fingerprint(hook)


def test_duplicate_location_reply_retries_failed_workflow_db_update(isolated_db, monkeypatch):
    store.add_allowed_sender("9876543210", "Dispatcher")
    req, _ = store.create_request("source-duplicate", "+919876543210", "+919999999999", "LOC 9999999999")
    store.review_request(req["request_id"], "Jio", "Z", "CASE-77", "operator1")
    store.record_target_consent(req["request_id"], "+919999999999", "YES", "YES", "consent-77")
    store.mark_queued(req["request_id"])
    row = {
        "mobile": "+919999999999", "operator": "Jio", "status": "replied",
        "sent_at": "2026-12-04 10:00:00", "reply": "MOB 919999999999 Lat: 19.1 Long: 72.8",
        "lat": "19.1", "long": "72.8", "maps_link": "https://maps.google.com/?q=19.1,72.8",
        "request_id": req["request_id"], "requester_mobile": "+919876543210", "assignment_code": "Z",
    }
    monkeypatch.setattr(app, "operators", {"jio": {"format": "{num}", "target_num": "1234567890"}, "airtel": {"format": "{num}", "target_num": "1234567890"}})
    monkeypatch.setattr(app, "rows", [row])
    monkeypatch.setattr(app, "save_table", lambda: True)
    monkeypatch.setattr(app, "CONFIG", {"workflow": {"response_template": "{request_id} {maps_link}"}})
    assert app.record_reply("+911234567890", row["reply"], "2026-12-04T10:20:00Z")
    assert store.get_request(req["request_id"])["status"] == "completed_pending_reply"


def test_dashboard_operator_review_queues_consent_sms(isolated_db, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    import workflow_api

    store.create_account("reviewer", "reviewer-password-123", "operator")
    store.add_allowed_sender("9876543210", "Dispatcher")
    req, _ = store.create_request("api-inbound", "+919876543210", "+919999999999", "LOC 9999999999")
    routes = tmp_path / "operators.csv"
    routes.write_text("operator,format,target_num\nJio,{num},1234567890\n", encoding="utf-8")
    monkeypatch.setattr(workflow_api, "OPERATORS_PATH", routes)

    client = TestClient(workflow_api.app, headers={"X-Requested-With": "LocationAutomate"})
    response = client.post(
        f"/api/requests/{req['request_id']}/review",
        auth=("reviewer", "reviewer-password-123"),
        json={"operator": "Jio", "assignment_code": "X-14", "authorization_ref": "CASE-API-3"},
    )
    assert response.status_code == 200
    current = store.get_request(req["request_id"])
    assert current["status"] == "awaiting_consent"
    outbox = store.claim_next_outbox()
    assert outbox["purpose"] == "target_consent_request"
    assert outbox["destination"] == "+919999999999"
    assert f"ID: {req['request_id']}" in outbox["body"]
    assert "Reply YES or NO followed by ID" in outbox["body"]
    assert len(outbox["body"]) <= 160  # keep the target consent prompt to one GSM-7 segment


def test_manual_outbox_retry_requires_known_failed_or_unknown_and_audit(isolated_db):
    outbox_id = store.queue_outbox("result:retry", "9876543210", "A result", "location_result", "ABC12345")
    claimed = store.claim_next_outbox()
    assert claimed["id"] == outbox_id
    store.finish_outbox(outbox_id, "unknown", error="timeout")
    with pytest.raises(ValueError, match="reason"):
        store.retry_outbox(outbox_id, "operator1", "")
    store.retry_outbox(outbox_id, "operator1", "Checked gateway history; not accepted")
    next_item = store.claim_next_outbox()
    assert next_item["id"] == outbox_id
    assert next_item["attempts"] == 2
    assert any(r["action"] == "outbox_manual_retry_authorised" for r in store.list_audit())


def test_retry_api_requires_gateway_history_confirmation(isolated_db):
    from fastapi.testclient import TestClient
    import workflow_api

    store.create_account("opretry", "retry-operator-password-123", "operator")
    outbox_id = store.queue_outbox("help:retry", "9876543210", "Help", "request_help")
    store.claim_next_outbox()
    store.finish_outbox(outbox_id, "unknown", error="timeout")
    client = TestClient(workflow_api.app, headers={"X-Requested-With": "LocationAutomate"})
    auth = ("opretry", "retry-operator-password-123")
    bad = client.post(f"/api/outbox/{outbox_id}/retry", auth=auth, json={"gateway_checked": False, "reason": "Not yet confirmed"})
    assert bad.status_code == 400
    good = client.post(f"/api/outbox/{outbox_id}/retry", auth=auth, json={"gateway_checked": True, "reason": "Checked gateway history"})
    assert good.status_code == 200


def test_review_approval_and_consent_sms_outbox_are_atomic(isolated_db):
    store.add_allowed_sender("9876543210", "Dispatcher")
    req, _ = store.create_request("atomic-review", "+919876543210", "+919999999999", "LOC 9999999999")
    updated = store.review_request(
        req["request_id"], "Jio", "X", "CASE-ATOMIC", "operator1",
        consent_text=f"Reply YES {req['request_id']} to consent",
    )
    assert updated["status"] == "awaiting_consent"
    pending = store.claim_next_outbox()
    assert pending["purpose"] == "target_consent_request"
    assert pending["request_id"] == req["request_id"]
    assert req["request_id"] in pending["body"]


def test_reject_cancels_unsent_consent_message(isolated_db):
    store.add_allowed_sender("9876543210", "Dispatcher")
    req, _ = store.create_request("reject-pending", "+919876543210", "+919999999999", "LOC 9999999999")
    store.review_request(
        req["request_id"], "Jio", "X", "CASE-REJECT", "operator1",
        consent_text=f"Reply YES {req['request_id']} to consent",
    )
    store.reject_request(req["request_id"], "Authorisation could not be verified", "operator1")
    with store.connect() as db:
        statuses = {r["purpose"]: r["status"] for r in db.execute("SELECT purpose,status FROM outbox")}
    assert statuses["target_consent_request"] == "cancelled"
    assert statuses["request_rejected"] == "pending"


def test_only_one_active_request_per_target(isolated_db):
    store.add_allowed_sender("9876543210", "Dispatcher")
    req, _ = store.create_request("active-one", "+919876543210", "+919999999999", "LOC 9999999999")
    with pytest.raises(ValueError, match="active request"):
        store.create_request("active-two", "+919876543210", "+919999999999", "LOC 9999999999")
    assert store.get_request(req["request_id"])["status"] == "pending_review"


def test_dashboard_authentication_and_operator_permissions(isolated_db):
    from fastapi.testclient import TestClient
    import workflow_api

    store.create_account("operator_ui", "operator-ui-password-123", "operator")
    client = TestClient(workflow_api.app, headers={"X-Requested-With": "LocationAutomate"})
    assert client.get("/").status_code == 401
    auth = ("operator_ui", "operator-ui-password-123")
    dashboard = client.get("/", auth=auth)
    assert dashboard.status_code == 200
    assert "Location Automate" in dashboard.text
    assert "operator_ui" in dashboard.text
    assert client.get("/api/allowlist", auth=auth).status_code == 403


def test_request_and_acknowledgement_roll_back_together_on_outbox_error(isolated_db):
    import sqlite3

    store.add_allowed_sender("9876543210", "Dispatcher")
    with store.connect() as db:
        db.execute("CREATE TRIGGER reject_ack BEFORE INSERT ON outbox "
                   "WHEN NEW.purpose='request_acknowledgement' "
                   "BEGIN SELECT RAISE(ABORT, 'simulated outbox failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="simulated outbox failure"):
        store.create_request(
            "atomic-ack", "+919876543210", "+919999999999", "LOC 9999999999",
            ack_template="Request {request_id} received",
        )
    assert store.list_requests() == []


def test_operator_route_reader_handles_excel_bom_and_mixed_case_headers(monkeypatch, tmp_path):
    import workflow_api

    routes = tmp_path / "operators.csv"
    routes.write_text("\ufeffOperator, Format , Target_Num\nJio,{num},1234567890\n<example>,{num},<service-number>\n", encoding="utf-8")
    monkeypatch.setattr(workflow_api, "OPERATORS_PATH", routes)
    assert workflow_api.read_operator_routes() == [
        {"operator": "Jio", "format": "{num}", "target_num": "1234567890"}
    ]
