import hashlib
import hmac
import json
import sys
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import sms_tool as app  # noqa: E402


class FakeResponse:
    def __init__(self, payload=None, status=200, headers=None, content=None):
        self._payload = payload
        self.status_code = status
        self.headers = headers or {}
        self.content = content if content is not None else json.dumps(payload).encode()
        self.text = self.content.decode(errors="replace")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


def test_fetch_inbox_retrieves_all_pages(monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        offset = kwargs["params"]["offset"]
        calls.append(offset)
        size = 500 if offset < 1000 else 1
        rows = [{"id": str(offset + i)} for i in range(size)]
        return FakeResponse(rows, headers={"X-Total-Count": "1001"})

    monkeypatch.setattr(app.requests, "get", fake_get)
    rows = app.fetch_inbox()
    assert len(rows) == 1001
    assert calls == [0, 500, 1000]


def test_poll_does_not_mark_message_seen_when_processing_fails(monkeypatch, tmp_path):
    message = {
        "id": "same-id",
        "sender": "+919999999999",
        "recipient": "+918888888888",
        "simNumber": 1,
        "createdAt": "2026-12-04T10:00:00Z",
        "contentPreview": "test message",
    }
    monkeypatch.setattr(app, "SEEN_INBOX_PATH", tmp_path / "seen.json")
    monkeypatch.setattr(app, "seen_inbox_ids", set())
    monkeypatch.setattr(app, "seen_inbox_order", app.deque())
    monkeypatch.setattr(app, "legacy_seen_ids", set())
    monkeypatch.setattr(app, "seen_file_existed", True)
    monkeypatch.setattr(app, "inbox_online", True)
    monkeypatch.setattr(app, "fetch_inbox", lambda **kwargs: [message])
    monkeypatch.setattr(app, "process_incoming_sms", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk busy")))

    app.poll_inbox()
    key = app.inbox_fingerprint(message)
    assert key not in app.seen_inbox_ids


def test_poll_persists_successfully_processed_message(monkeypatch, tmp_path):
    message = {
        "id": "same-id",
        "sender": "+919999999999",
        "recipient": "+918888888888",
        "simNumber": 1,
        "createdAt": "2026-12-04T10:00:00Z",
        "contentPreview": "test message",
    }
    cache = tmp_path / "seen.json"
    monkeypatch.setattr(app, "SEEN_INBOX_PATH", cache)
    monkeypatch.setattr(app, "seen_inbox_ids", set())
    monkeypatch.setattr(app, "seen_inbox_order", app.deque())
    monkeypatch.setattr(app, "legacy_seen_ids", set())
    monkeypatch.setattr(app, "seen_file_existed", True)
    monkeypatch.setattr(app, "inbox_online", True)
    monkeypatch.setattr(app, "fetch_inbox", lambda **kwargs: [message])
    monkeypatch.setattr(app, "process_incoming_sms", lambda *a, **k: True)

    app.poll_inbox()
    assert app.inbox_fingerprint(message) in app.seen_inbox_ids
    assert json.loads(cache.read_text())["version"] == 2


def test_inbox_fingerprint_uses_message_metadata():
    base = {"id": "content-id", "sender": "+911111111111", "createdAt": "2026-12-04T10:00:00Z", "contentPreview": "same"}
    different_sender = {**base, "sender": "+922222222222"}
    assert app.inbox_fingerprint(base) != app.inbox_fingerprint(different_sender)


def test_webhook_signature_verification(monkeypatch):
    secret = "test-webhook-secret"
    body = b'{"event":"sms:received"}'
    stamp = str(int(app.time.time()))
    expected = hmac.new(secret.encode(), body + stamp.encode(), hashlib.sha256).hexdigest()
    monkeypatch.setattr(app, "WEBHOOK_SIGNING_KEY", secret)
    assert app.verify_webhook_signature(body, stamp, expected)
    assert not app.verify_webhook_signature(body, stamp, "bad-signature")


def test_health_check_rejects_unauthorized_gateway(monkeypatch):
    monkeypatch.setattr(app.requests, "get", lambda *a, **k: FakeResponse({"error": "unauthorized"}, status=401))
    with pytest.raises(RuntimeError, match="authentication failed"):
        app.check_gateway_health()


def test_health_check_fails_when_gateway_reports_failure(monkeypatch):
    monkeypatch.setattr(app.requests, "get", lambda *a, **k: FakeResponse({"status": "fail", "version": "1.2"}))
    with pytest.raises(RuntimeError, match="unhealthy"):
        app.check_gateway_health()


def test_send_sms_uses_local_server_payload(monkeypatch):
    captured = {}

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return FakeResponse({"id": "gateway-message-1"})

    monkeypatch.setattr(app.requests, "post", fake_post)
    result = app.send_sms(["+919876543210"], "controlled test")
    assert captured["url"].endswith("/message")
    assert captured["json"] == {"textMessage": {"text": "controlled test"}, "phoneNumbers": ["+919876543210"]}
    assert result["id"] == "gateway-message-1"


def test_daily_send_counter_survives_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "SEND_STATE_PATH", tmp_path / "send_state.json")
    monkeypatch.setattr(app, "sent_count", 3)
    assert app.save_daily_send_count()
    monkeypatch.setattr(app, "sent_count", 0)
    app.load_daily_send_count()
    assert app.sent_count == 3


def test_mobile_and_destination_validation():
    assert app.validated_mobile("+91 98765-43210") == "9876543210"
    assert app.validated_mobile("12345") == ""
    assert app.destination_e164("9876543210") == "+919876543210"
    assert app.destination_e164("+447700900123") == "+447700900123"
    with pytest.raises(ValueError):
        app.destination_e164("12345")


def test_xlsx_missing_result_columns_are_added(monkeypatch, tmp_path):
    from openpyxl import Workbook, load_workbook

    path = tmp_path / "input.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["mobile"])
    ws.append(["9876543210"])
    wb.save(path)

    monkeypatch.setattr(app, "DATA_PATH", path)
    monkeypatch.setattr(app, "IS_CSV", False)
    app.load_table()
    assert set(app.HEADERS).issubset(app._col)
    assert app.rows[0]["mobile"] == "9876543210"
    assert app.save_table()
    check = load_workbook(path, read_only=True).active
    headers = [str(c.value).lower() for c in check[1]]
    assert set(app.HEADERS).issubset(headers)


def test_to_e164_rejects_malformed_number():
    from operator_lookup import to_e164
    assert to_e164("9876543210") == "+919876543210"
    assert to_e164("+447700900123") == "+447700900123"
    with pytest.raises(ValueError):
        to_e164("12345")


def test_parse_location_requires_both_valid_coordinates():
    parsed = app.parse_location("Lat: 19.0760 Long: 72.8777")
    assert parsed[:2] == ("19.0760", "72.8777")
    assert parsed[2] == "https://maps.google.com/?q=19.0760,72.8777"
    assert app.parse_location("Lat: 19.0760 only") == ("", "", "")
    assert app.parse_location("Lat: 91.0 Long: 72.0") == ("", "", "")
    assert app.parse_location("Lat: 19.0 Long: 181.0") == ("", "", "")


def test_reply_with_incomplete_coordinates_does_not_complete_row(monkeypatch):
    row = {
        "mobile": "9876543210", "status": "sent", "sent_at": "2026-12-04 10:00:00",
        "reply": "", "lat": "", "long": "", "maps_link": "",
    }
    monkeypatch.setattr(app, "rows", [row])
    monkeypatch.setattr(app, "save_table", lambda: True)

    app.record_reply("+911234567890", "MOB 919876543210 Lat: 19.0760", "2026-12-04T10:01:00Z")
    assert row["reply"]
    assert row["status"] == "sent"
    assert row["lat"] == ""
    assert row["long"] == ""


def test_shared_file_lock_is_released(tmp_path):
    target = tmp_path / "messages.csv"
    lock_path = tmp_path / "messages.csv.lock"
    with app.shared_file_lock(target):
        assert lock_path.exists()
    assert not lock_path.exists()


def test_webhook_returns_500_when_reply_persistence_fails(monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    body = json.dumps({
        "event": "sms:received",
        "payload": {"sender": "+911234567890", "message": "MOB 919876543210", "receivedAt": "2026-12-04T10:00:00Z"},
    }).encode()
    replies = []
    secret = "unit-test-webhook-secret"
    stamp = str(int(app.time.time()))
    signature = hmac.new(secret.encode(), body + stamp.encode(), hashlib.sha256).hexdigest()
    handler = SimpleNamespace(
        headers={"Content-Length": str(len(body)), "X-Timestamp": stamp, "X-Signature": signature},
        rfile=BytesIO(body),
        MAX_BODY_BYTES=64 * 1024,
        _reply=lambda status: replies.append(status),
    )
    monkeypatch.setattr(app, "WEBHOOK_SIGNING_KEY", secret)
    monkeypatch.setattr(app, "process_incoming_sms", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk error")))

    app.WebhookHandler.do_POST(handler)
    assert replies == [500]


def test_webhook_accepts_documented_sms_received_payload(monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    body = json.dumps({
        "deviceId": "device-1", "event": "sms:received", "id": "event-1",
        "payload": {
            "messageId": "content-id", "message": "MOB 919876543210",
            "sender": "+911234567890", "recipient": "+919999999999",
            "simNumber": 1, "receivedAt": "2026-12-04T10:00:00Z",
        },
        "webhookId": "webhook-1",
    }).encode()
    replies, captured = [], []
    secret = "unit-test-webhook-secret"
    stamp = str(int(app.time.time()))
    signature = hmac.new(secret.encode(), body + stamp.encode(), hashlib.sha256).hexdigest()
    handler = SimpleNamespace(
        headers={"Content-Length": str(len(body)), "X-Timestamp": stamp, "X-Signature": signature},
        rfile=BytesIO(body),
        MAX_BODY_BYTES=64 * 1024,
        _reply=lambda status: replies.append(status),
    )
    monkeypatch.setattr(app, "WEBHOOK_SIGNING_KEY", secret)
    monkeypatch.setattr(app, "process_incoming_sms", lambda *a, **k: captured.append(a) or True)

    app.WebhookHandler.do_POST(handler)
    assert replies == [200]
    assert captured[0][0] == "+911234567890"
    assert captured[0][1] == "MOB 919876543210"


def test_validate_configuration_rejects_bad_gateway_port(monkeypatch, tmp_path):
    good = {
        "gateway": {"host": "192.168.1.20", "port": 8080, "username": "sms", "password": "secret"},
        "webhook": {"port": 8090},
        "file_path": "messages.csv",
        "send_delay_seconds": 15,
        "daily_send_limit": 90,
        "rescan_seconds": 30,
        "inbox_poll_seconds": 15,
        "use_webhook": False,
    }
    monkeypatch.setattr(app, "CONFIG", good)
    monkeypatch.setattr(app, "CONFIG_ERROR", None)
    monkeypatch.setattr(app, "DATA_PATH", tmp_path / "messages.csv")
    app.validate_configuration()

    bad = {**good, "gateway": {**good["gateway"], "port": 70000}}
    monkeypatch.setattr(app, "CONFIG", bad)
    with pytest.raises(ValueError, match="gateway.port"):
        app.validate_configuration()


def test_daily_counter_resets_and_persists_at_new_local_day(monkeypatch, tmp_path):
    path = tmp_path / "send_state.json"
    monkeypatch.setattr(app, "SEND_STATE_PATH", path)
    monkeypatch.setattr(app, "sent_count", 12)
    monkeypatch.setattr(app, "sent_count_date", "2000-01-01")
    app.ensure_daily_send_date()
    state = json.loads(path.read_text())
    assert state["accepted_count"] == 0
    assert state["date"] == app.datetime.now().date().isoformat()
    assert app.sent_count == 0


def test_uncertain_send_outcome_is_not_automatically_retried(monkeypatch):
    row = {"mobile": "9876543210", "operator": "Jio", "status": ""}
    monkeypatch.setattr(app, "rows", [row])
    monkeypatch.setattr(app, "dirty", True)  # preserve the in-memory test row
    monkeypatch.setattr(app, "refresh_operators_if_changed", lambda: None)
    monkeypatch.setattr(app, "operators", {"jio": {"format": "{num}", "target_num": "1234567890"}})
    monkeypatch.setattr(app, "route_for", lambda name: app.operators["jio"])
    monkeypatch.setattr(app, "save_table", lambda: True)
    monkeypatch.setattr(app, "save_daily_send_count", lambda: True)
    monkeypatch.setattr(app, "ensure_daily_send_date", lambda: None)
    monkeypatch.setattr(app, "sent_count", 0)
    monkeypatch.setattr(app, "DAILY_LIMIT", 90)
    monkeypatch.setattr(app, "SEND_DELAY", 0)
    monkeypatch.setattr(app.time, "sleep", lambda _: None)
    monkeypatch.setattr(app, "send_sms", lambda *a, **k: (_ for _ in ()).throw(requests.Timeout("simulated timeout")))

    app.sender_pass()
    assert row["status"].startswith("unknown:")
    assert app.sent_count == 1


def test_create_sample_creates_header_only_file(tmp_path):
    import subprocess
    import shutil

    script = tmp_path / "create_sample.py"
    shutil.copy(ROOT / "create_sample.py", script)
    subprocess.run([sys.executable, str(script), "csv"], cwd=tmp_path, check=True, capture_output=True, text=True)
    import csv as csv_module
    with (tmp_path / "messages.csv").open(newline="", encoding="utf-8-sig") as f:
        data = list(csv_module.reader(f))
    assert data == [app.HEADERS]


def test_diag_send_reports_missing_config_without_traceback():
    import subprocess

    result = subprocess.run(
        [sys.executable, str(ROOT / "diag_send.py"), "+919999999999", "test"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "config.json is missing" in result.stderr
    assert "Traceback" not in result.stderr


def test_webhook_rejects_unsigned_request_when_no_signing_key(monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    body = json.dumps({"event": "sms:received", "payload": {"sender": "+919999999999", "message": "LOC 9876543210"}}).encode()
    replies = []
    handler = SimpleNamespace(
        headers={"Content-Length": str(len(body))},
        rfile=BytesIO(body),
        MAX_BODY_BYTES=64 * 1024,
        _reply=lambda status: replies.append(status),
    )
    monkeypatch.setattr(app, "WEBHOOK_SIGNING_KEY", "")
    app.WebhookHandler.do_POST(handler)
    assert replies == [401]


def test_validate_configuration_rejects_unknown_workflow_template_field(monkeypatch, tmp_path):
    good = {
        "gateway": {"host": "192.168.1.20", "port": 8080, "username": "sms", "password": "secret"},
        "webhook": {"port": 8090},
        "file_path": "messages.csv",
        "send_delay_seconds": 15,
        "daily_send_limit": 90,
        "rescan_seconds": 30,
        "inbox_poll_seconds": 15,
        "use_webhook": False,
        "workflow": {"enabled": True, "port": 8787, "host": "127.0.0.1", "response_template": "Result {unknown_field}"},
    }
    monkeypatch.setattr(app, "CONFIG", good)
    monkeypatch.setattr(app, "CONFIG_ERROR", None)
    monkeypatch.setattr(app, "DATA_PATH", tmp_path / "messages.csv")
    with pytest.raises(ValueError, match="unsupported field"):
        app.validate_configuration()


def test_routine_log_phone_masking():
    assert app.mask_phone_for_log("+91 98765 43210") == "***3210"
    assert app.mask_phone_for_log("") == "[unknown]"
