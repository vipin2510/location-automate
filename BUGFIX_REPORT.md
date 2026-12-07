# Location Automate — Stabilization and Workflow Expansion Report

## Summary

This release takes the previously stabilized Python + Electron SMS Gateway application and adds a consent-gated incoming-SMS request workflow with a local operator console. The existing Android SMS Gateway Local Server integration and CSV/XLSX processing remain the execution engine.

The project has **not** been verified against a physical Android phone or carrier network in this environment. The automated tests use mocked gateway responses and local SQLite/files.

## Existing gateway and desktop fixes retained

- Kept the documented Android Local Server `POST /message`, `GET /inbox` and `/health` APIs.
- Added explicit timeouts, HTTP status handling and actionable gateway authentication/health errors.
- Added paginated inbox retrieval, incremental timestamp polling, persistent message fingerprints and poll/webhook duplicate correlation.
- Only mark an inbox message processed after successful handler persistence; failed processing remains retryable.
- Persist the daily outbound SMS quota across application restarts; serialise sends from the legacy sender and workflow outbox.
- Mark ambiguous network outcomes as `unknown` and avoid automatic resend. A manual retry requires the operator to check the Android gateway's outgoing history and record a reason.
- Improve coordinate-pair validation, reply matching and CSV/XLSX persistence.
- Use a shared lock between the Python backend and Electron when writing the CSV file.
- Improve Electron startup, backend communication, status/error display and configuration checks.
- Fix the diagnostic command so missing or malformed config is reported cleanly.
- Keep machine-specific credentials, private TLS keys, certificates, messages and runtime database/state out of the distributed template package.

## New request-intake and operator workflow

1. An admin creates dashboard accounts and allowlists permitted requester numbers.
2. An allowlisted requester sends `LOC <target-mobile>` to the Android SIM.
3. The backend validates the sender and target, creates a request in SQLite and queues the acknowledgement in the same transaction.
4. The request appears in an authenticated local dashboard. An operator selects a configured network, enters the X/Y assignment code and records an authorisation/case reference.
5. Approval and the target-consent SMS outbox record commit together. The target must reply `YES <request-id>` or `NO <request-id>` from the same mobile number on the request.
6. Only a matching YES queues a row into the existing operator-SMS engine. A NO or rejected request does not queue the location request.
7. A parsed location result is stored in the existing result file and queues a result SMS to the original requester.
8. A SQLite audit trail records account/allowlist changes, reviews, consent events, outbox actions and manual retry authorisations.

## Reliability and safety changes in the workflow

- SQLite stores allowlist, request, consent, accounts, audit history and outbox state; the existing CSV/XLSX file remains the execution/result store.
- Request IDs are random 128-bit hexadecimal values.
- A partial unique index prevents more than one active request for the same target.
- Requester allowlist status is checked both before parsing and transactionally during request creation.
- Request creation plus acknowledgement queueing and operator approval plus consent queueing are atomic database transactions.
- A rejection cancels any still-pending consent SMS and queues a rejection notice transactionally.
- Consent is accepted only from the target number recorded on that request.
- The dashboard binds to loopback only; the API requires named user accounts, password hashes and admin/operator roles.
- Webhook mode now fails closed: without a configured shared HMAC key it does not start, and unsigned or invalidly signed callbacks are rejected. Inbox polling remains the default/fallback.
- The dashboard distinguishes gateway acceptance from delivery confirmation and exposes a guarded manual retry for failed/unknown outbox messages.
- The target consent prompt is limited to one GSM-7 segment by automated test.
- Operator route CSV headers tolerate UTF-8 BOMs, whitespace and case differences.
- Routine logs mask mobile numbers, omit inbound SMS bodies and avoid printing raw coordinates.
- Routine console/webhook logs mask mobile numbers and omit SMS bodies; unmatched-reply logs no longer copy raw message text.

## Commands to verify the project

From the repository root:

```bash
pip install -r requirements-dev.txt
python -m compileall -q .
python -m pytest -q
node --check electron/main.js
node --check electron/preload.js
node --check electron/renderer/renderer.js
```

Also extract the inline script from `dashboard/index.html` and run `node --check` on it, and validate `config.example.json`, `electron/build-extra/config.json` and `electron/package.json` as JSON.

Earlier result (not reproducible on a clean install until `httpx` was added to `requirements-dev.txt`; see the Session 1 audit below): 48 tests passed. Python compilation, Electron source syntax checks, dashboard inline JavaScript syntax and shipped JSON validation passed.

## Not verified here

- Actual Android Local Server connection/authentication on the user's phone.
- Actual outbound SMS submission/delivery by a SIM and carrier.
- Actual inbound SMS delivery to the Android gateway.
- Real operator service availability, operator-specific format correctness or authorised location service response.
- Live webhook certificate issuance, Android signature configuration and callback delivery.
- Windows Electron NSIS/portable packaging and launch.

Complete `HARDWARE_TEST_CHECKLIST.md` on a Windows PC with the actual Android phone and controlled test numbers before using the system operationally.

## Important authorisation limitation

The software records an operator-entered authorisation reference and a YES/NO SMS reply from the target number. It cannot independently validate that reference, prove the sender's legal identity, or establish legal authority. SMS consent is not cryptographic identity proof. Use only for requests with the necessary consent, lawful basis, organisational approval and operator-service permissions.


---

# Independent audit — Session 1 (2026-12-04)

Every item below was verified against the source or by a failing test first. All tests use mocked gateway responses; **nothing here was run against a phone, SIM or carrier.**

## What was already working (verified)
SQLite request lifecycle, allowlist, atomic request+ack and review+consent-SMS transactions, consent only from the recorded target number, idempotent duplicate replies, daily-quota persistence, ambiguous-send → `unknown` with guarded manual retry, coordinate validation, password hashing (PBKDF2-SHA256, 310k), loopback-only bind, webhook fail-closed, escaped dashboard output (no XSS found), JS/Python syntax.

## Broken, now fixed
| # | Problem | Fix | Test |
|---|---|---|---|
| 1 | Previous report claimed 48 passing tests; on a clean install 3 failed (`httpx` missing from `requirements-dev.txt`). | Added `httpx`. | full suite |
| 2 | **Spoofable results**: any SMS to the SIM containing `MOB 91<target>` and `Lat/Long` was recorded as the operator's reply and forwarded to the requester. | Workflow rows accept replies only from configured operator service numbers / listed headers (`strict_reply_sender`). Legacy rows keep content matching. | `test_location_from_untrusted_sender…`, `…configured_operator_service…`, `…alphanumeric_header…`, `…legacy_rows…` |
| 3 | Consent was checked when queuing but **not when sending**: the sender loop sent any CSV row with a request ID. | Re-checks DB state (consented, matching target) immediately before sending; otherwise row is marked `blocked`. | `test_sender_pass_never_sends_unconsented…`, `…exactly_once` |
| 4 | **Poison message**: an exception while processing one inbox SMS stopped the loop at that message forever (e.g. a late reply for an expired/failed request). | State conflicts are logged, not raised; any other repeated failure is quarantined after 5 attempts. | `test_poison_inbox_message_is_quarantined…` |
| 5 | A request whose operator SMS definitely failed (no route, invalid number, gateway 4xx) stayed `queued` forever, silently blocking that target and leaving the requester uninformed. | New `failed` status, requester notified, target released. | `test_definite_send_failure…` |
| 6 | Unanswered consent or lost reply blocked the target number permanently (unique active-request index, no expiry). | `expired` status, background sweep every 60 s, configurable TTLs; unsent consent SMS cancelled; late YES refused. | `test_unanswered_consent_expires…`, `test_queued_request_without_result_expires` |
| 7 | A consent SMS could be manually re-sent after the request was rejected/declined/expired. | Retry refused unless still `awaiting_consent`. | `test_consent_sms_cannot_be_retried…` |
| 8 | SQLite connections were never closed (`with` only commits) — handle/WAL-lock leak from poller, outbox worker and API. | Connection subclass that closes on exit. | `test_connections_are_closed` |
| 9 | Dashboard had no CSRF/DNS-rebinding defence and no login throttling. | Host allow-list, Origin check, required `X-Requested-With` header on mutating calls, 5-failures/5-min throttle, CSP + frame/sniff headers. | 4 dashboard tests |
| 10 | A mistyped `response_template` placeholder raised on every attempt and wedged result delivery. | Falls back to the default template (config validation already rejects it at startup). | `test_bad_response_template…` |
| 11 | Dead code / lint (unused globals, empty f-strings, unused import). | Removed; `pyflakes` clean. | — |

## Not changed — decisions for the owner
- **The spreadsheet path has no consent gate** and can message operator services for any number typed into `messages.csv`. It was left intact (instruction: do not discard functionality). Restrict who can edit that file and who holds the SIM.
- **The authorisation/case reference is free text** and is not verified against any system. It is only recorded.
- **Target consent is an SMS reply from a phone number**, which can be spoofed or given by someone holding the target's SIM. It is a consent signal, not identity proof.
- Operators may reply from a number or header other than the service number you text; if so, add it to `trusted_reply_senders` (see hardware checklist).

## Test status
`python -m pytest -q` → **70 passed** (48 original + 22 new). `pyflakes`, `node --check` on all Electron JS and the dashboard inline script, and JSON validation pass. Electron was not launched; the Windows installer was not built.
