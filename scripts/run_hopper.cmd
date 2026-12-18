@echo off
rem Double-click launcher for idea triage with publish.
setlocal
cd /d "%~dp0.."
set "PYTHONPATH=src"
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" (
  echo Next steps: Create the local .venv before running the hopper launcher.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m adapters.cli triage --from-gdoc --publish --limit 5
set "TRIAGE_EXIT=%ERRORLEVEL%"
echo.
pause
exit /b %TRIAGE_EXIT%
