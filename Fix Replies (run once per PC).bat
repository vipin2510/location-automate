@echo off
REM ============================================================================
REM  Run this ONCE on each new PC (and again if the PC's IP changes) so that
REM  the phone's incoming-SMS replies can be delivered to this machine.
REM
REM  It re-issues the webhook TLS certificate for THIS PC's IP and opens the
REM  firewall. Sending works without it; RECEIVING replies needs it.
REM
REM  For the firewall step to succeed, right-click this file and choose
REM  "Run as administrator".
REM ============================================================================
cd /d "%~dp0"

REM Make sure config.json's gateway.host points at the phone first (set it in
REM the app: Connection - Test connection), otherwise IP detection may be wrong.

python setup_webhook.py
if errorlevel 1 (
  echo.
  echo Something went wrong. Make sure Python is installed and you ran:
  echo    pip install -r requirements.txt
)
echo.
pause
