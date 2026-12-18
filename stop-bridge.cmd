@echo off
rem Ask a running Function bridge to stop gracefully (bounded final ingest, then exit).
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (echo .venv python not found: %PY% & exit /b 1)
if "%FUNCTION_BRIDGE_TOKEN%"=="" (echo FUNCTION_BRIDGE_TOKEN is required & exit /b 2)
"%PY%" -m function_bridge.client shutdown %*
exit /b %ERRORLEVEL%
