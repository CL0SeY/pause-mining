@ECHO OFF
rem Graceful stop for the proxy started by start.bat: asks it to exit, which
rem resumes the miners and lets the proxy window close by itself - no Ctrl+C
rem (and no "Terminate batch job (Y/N)?" prompt) needed.
rem Keep PROXY_PORT in sync with start.bat.
set "PROXY_PORT=9931"
curl -s -X POST http://127.0.0.1:%PROXY_PORT%/_proxy/shutdown >nul 2>&1
if errorlevel 1 (
    echo Proxy is not running on port %PROXY_PORT%.
) else (
    echo Proxy is shutting down; miners will be resumed.
)
