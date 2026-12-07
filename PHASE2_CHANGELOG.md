# Phase 2 — Incoming SMS and operator workflow

## What's new

- Allowlisted requester intake using `LOC <target-mobile>`.
- SQLite tables for accounts, allowed senders, requests, consent, audit events and outbound SMS state.
- Local authenticated operator dashboard with admin/operator roles.
- Operator review with network selection, X/Y assignment and required case/authorisation reference.
- Target consent SMS; only `YES <request-id>` from the target number queues the existing operator SMS engine. `NO <request-id>` declines.
- Final result SMS to the original requester after a valid location response is parsed.
- Persistent outbox with idempotency, ambiguous-send state and manually authorised retry after gateway-history review.
- Loopback-only dashboard, no default account, password hashing and SQLite file permission hardening.
- Fail-closed webhook signature requirement; inbox polling remains fallback.

## Reliability changes

- Atomic request + acknowledgement transaction.
- Atomic operator approval + consent-SMS outbox transaction.
- Rejection cancels a pending consent SMS and queues a requester notice.
- 128-bit request identifiers and one-active-request-per-target constraint.
- Transactional allowlist re-check when requests are inserted.
- Dashboard shows gateway acceptance vs delivery confirmation and exposes manual retry for failed/unknown messages.
- Shared send quota and send serialization across legacy and new workflow messages.
- Routine logs mask mobile numbers and omit inbound SMS bodies; audit entries retain the consent event without copying the raw reply.

## SMS protocol

- Requester: `LOC 9876543210`
- Target consent: `YES <32-character-request-id>`
- Target decline: `NO <32-character-request-id>`

Only the same target number stored on the request can confirm or decline. This is number-based consent evidence, not cryptographic identity proof or a substitute for legal authority.

## First-time setup

```powershell
pip install -r requirements.txt
copy config.example.json config.json
copy operators.example.csv operators.csv
python create_sample.py
python workflow_admin.py create-account admin --role admin
python workflow_admin.py allowlist-add +919876543210 --label "Control room"
```

Run the desktop application, start the SMS backend, then open the local operator dashboard at `http://127.0.0.1:8787/`.

## Verification

- 48 local automated tests passed (mocked gateway; no real SMS sent).
- Python compilation and Electron JavaScript syntax checks passed.
- Dashboard inline JavaScript syntax and shipped JSON validation passed.
- Android/SIM carrier behaviour and Windows installer execution still require hardware/Windows verification. See `HARDWARE_TEST_CHECKLIST.md`.
