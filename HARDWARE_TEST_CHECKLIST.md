# Android SMS Gateway — Hardware Verification Checklist

These checks require the Android phone running SMS Gateway for Android in Local Server mode and a second phone/number you control. Use only numbers and operator services for which you have consent and authorization.

## A. Prepare the Android phone

- [ ] Install/update SMS Gateway for Android.
- [ ] Grant the SMS permissions requested by Android.
- [ ] Open **Local Server** and start the service; confirm it shows **Online**.
- [ ] Note the phone's local IP, port, username and password.
- [ ] Connect the PC and Android phone to the same Wi-Fi/LAN.
- [ ] Set battery use to Unrestricted / allow background activity so Android does not stop the gateway service.

## B. Configure the PC

- [ ] Install Python 3.10+.
- [ ] Run `pip install -r requirements.txt`.
- [ ] Copy `config.example.json` to `config.json`.
- [ ] Put the phone's local IP, port, username and password into `config.json` or use the desktop connection form.
- [ ] Copy `operators.example.csv` to `operators.csv` and populate only the authorized service routes and formats required by your organization.
- [ ] Run `python create_sample.py` if `messages.csv` does not exist.

## C. Verify gateway connectivity

- [ ] Open `http://<PHONE-IP>:8080/health` in a browser or use an authenticated API client.
- [ ] Confirm the authenticated `/health` response is HTTP 200 and reports a healthy status.
- [ ] In the desktop application, scan for the gateway or enter its IP, enter the password and select **Test connection**.
- [ ] Confirm wrong credentials produce a clear authentication error rather than a false successful connection.
- [ ] Confirm the application reports an unreachable phone when Local Server is stopped.

## D. Verify outbound SMS

- [ ] Replace `CONTROLLED_NUMBER` with a number you control, then run `python diag_send.py +91NUMBER "SMS gateway test"`.
- [ ] Confirm `POST /message` is accepted by the phone.
- [ ] Confirm `diag_send.py` displays a message ID and then polls the gateway's status endpoint.
- [ ] Record whether the gateway reports Pending, Processed, Sent, Delivered or Failed. Do not treat HTTP acceptance alone as delivery confirmation.
- [ ] Confirm an invalid destination is rejected before submission.
- [ ] Stop/restart the Python application and verify the daily counter in `send_state.json` is retained.

## E. Verify incoming SMS and recovery

- [ ] From a second phone you control, send a normal SMS to the Android SIM.
- [ ] Confirm the message appears in the Android gateway inbox.
- [ ] Start the Python application and confirm the inbox poll retrieves it.
- [ ] Confirm `seen_inbox.json` is created and records the processed fingerprint.
- [ ] Stop the PC application, send another controlled SMS, then restart the application.
- [ ] Confirm the stored inbox message is captured after restart.
- [ ] Send multiple messages quickly and confirm no messages are lost or processed repeatedly.
- [ ] Temporarily disconnect Wi-Fi, send a controlled SMS, reconnect and confirm the inbox sync recovers.

## F. Verify reply matching (only with an authorized test workflow)

- [ ] Use a test request only with an authorized operator service and a number whose location use is consented to and permitted.
- [ ] Confirm an acknowledgement does not mark the row complete.
- [ ] Confirm a reply with only one coordinate does not mark the row complete.
- [ ] Confirm an invalid coordinate pair is rejected.
- [ ] Confirm a complete, valid latitude/longitude pair updates the correct row.
- [ ] Confirm an unmatched SMS is recorded in `unmatched_replies.log` without attaching it to another row.

## G. Optional webhook test

Skip this section if `use_webhook` is `false` (the default). Inbox polling does not require these steps.

- [ ] Set `use_webhook` to `true`.
- [ ] Configure a strong webhook signing key in `config.json` and the same key in Android Webhooks settings. Webhook mode will not start without it.
- [ ] Run `Fix Replies (run once per PC).bat` as Administrator to generate a PC-IP TLS certificate and open the configured port.
- [ ] Start the application and confirm webhook registration succeeds.
- [ ] Send a controlled SMS to the Android SIM and confirm the webhook reaches the PC.
- [ ] Confirm invalid signatures receive HTTP 401 and are not processed.
- [ ] Confirm polling still works if the webhook listener cannot start.

## H. Verify the new intake and operator workflow

Use only requester and target numbers you control, and only an authorised test route.

- [ ] Create the first admin account with `python workflow_admin.py create-account admin --role admin`.
- [ ] Add a controlled requester number to the allowlist.
- [ ] Start the desktop backend and open the operator dashboard.
- [ ] Send `LOC <controlled-target-number>` from the allowlisted requester to the Android SIM.
- [ ] Confirm the request appears once and the acknowledgement is queued to the requester.
- [ ] Confirm an unallowlisted sender cannot create a request.
- [ ] Review the request with a configured test operator route, assignment code and valid internal case/authorisation reference.
- [ ] Confirm a consent SMS is queued to the target and the dashboard distinguishes gateway acceptance from delivery confirmation.
- [ ] Reply `NO <request-id>` from the target; confirm the request is declined and no operator location SMS is submitted.
- [ ] For a separate authorised test request, reply `YES <request-id>` from the target; confirm the existing operator-SMS engine receives exactly one row.
- [ ] Reply from a different number with the same YES code; confirm it is rejected.
- [ ] Confirm a valid test result is saved and the final response is queued to the original requester.
- [ ] Confirm failed/unknown outbox messages require an explicit manual retry reason and prior gateway-history check.
- [ ] Confirm an operator account cannot manage the allowlist, while an admin account can.

## I. Final acceptance

- [ ] Outbound SMS works on the actual SIM.
- [ ] Incoming SMS is captured after normal operation and after restart.
- [ ] Duplicate incoming messages do not create duplicate reply updates.
- [ ] Gateway disconnection does not crash the desktop application.
- [ ] `unknown` outbound state is checked in the Android gateway before any manual resend.
- [ ] No real credentials, private keys, message files or personal numbers are included in the distributed package.


## Added in Session 1 (hardware-only verification required)
- [ ] **Operator reply sender**: with a controlled, authorised test, note exactly which number/header the operator's location reply arrives from. Confirm it is accepted under `strict_reply_sender: true`; if it is ignored ("untrusted sender" in the log), add that sender to `workflow.trusted_reply_senders`. Do not leave strict mode off.
- [ ] Send a location-style SMS (`MOB 91<test number> Lat: 19.1 Long: 72.8`) from an unrelated phone while a workflow request is awaiting its reply; confirm it is **ignored** and nothing is forwarded to the requester.
- [ ] Let a consent SMS go unanswered past `consent_ttl_hours` (temporarily set to a small value such as `0.05`); confirm the request shows `expired`, the requester gets the notice, and a late `YES <ID>` is refused.
- [ ] Kill the app after a consent YES but before the operator SMS is sent; restart; confirm the operator SMS is sent exactly once.
- [ ] Open the dashboard from Electron/browser, approve and reject a request, and confirm buttons work with the new anti-CSRF header; confirm `http://<PC-LAN-IP>:8787` is not reachable from another device.
