@echo off
rem One-shot database refresh (no HTTP server, no token, exits when done).
rem Use this instead of leaving the bridge running in the background.
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (echo .venv python not found: %PY% & exit /b 1)
"%PY%" -m function_bridge.server --ingest-now --trae-cloud-import --workbuddy-cloud-import %*
exit /b %ERRORLEVEL%
