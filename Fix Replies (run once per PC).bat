@echo off
REM ============================================================================
REM OPTIONAL: run this only when use_webhook=true in config.json.
REM
REM The default reply-capture mode polls the phone's authenticated /inbox API
REM and does NOT require an inbound firewall rule or PC-side TLS certificate.
REM
REM This script prepares HTTPS webhook delivery for this PC's LAN IP and opens
REM the configured webhook port. Run as Administrator if Windows asks for it.
REM ============================================================================
cd /d "%~dp0"

python setup_webhook.py
if errorlevel 1 (
  echo.
  echo Webhook setup failed. Inbox polling remains available as fallback.
  echo Check config.json, Python dependencies, network access and admin rights.
)
echo.
pause
