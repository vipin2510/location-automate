@echo off
REM Double-click this to open the SMS Tool desktop app.
REM Runs the bundled Electron binary directly - no npm or PATH setup needed.
cd /d "%~dp0electron"
if not exist "node_modules\electron\dist\electron.exe" (
  echo Electron is not installed yet.
  echo Open a terminal in this folder and run:  npm install
  pause
  exit /b 1
)
"node_modules\electron\dist\electron.exe" .
