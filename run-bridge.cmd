@echo off
rem Function bridge - on-demand foreground server (Ctrl+C stops it; bounded final ingest runs).
rem Local only: 127.0.0.1:8765, bearer token required. Never installed as a background service.
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (echo .venv python not found: %PY% & exit /b 1)
if "%FUNCTION_BRIDGE_TOKEN%"=="" (
  echo FUNCTION_BRIDGE_TOKEN is required. Set it in this window first:
  echo   set FUNCTION_BRIDGE_TOKEN=your-token
  exit /b 2
)
"%PY%" -m function_bridge.server --port 8765 --allow-agents dsh trae workbuddy codebuddy orca %*
exit /b %ERRORLEVEL%
