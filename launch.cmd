@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  py -3.12 -m venv .venv || goto failed
)
".venv\Scripts\python.exe" -c "import fastapi, uvicorn, pydantic, websockets, telethon, segno; from importlib.metadata import version; raise SystemExit(version('opentelemetry-api') != '1.45.3')" >nul 2>&1
if errorlevel 1 (
  ".venv\Scripts\python.exe" -m pip install . || goto failed
)
".venv\Scripts\python.exe" -m edging_hub %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo Launch failed. See the message above.
pause
exit /b 1
