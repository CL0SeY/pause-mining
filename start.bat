@ECHO OFF
rem Ports: change these, then restart.
rem   PROXY_PORT    - port the proxy listens on (clients connect here)
rem   UPSTREAM_PORT - upstream LLM API port to forward to (e.g. Unsloth Desktop Settings -> API)
set "PROXY_PORT=9931"
set "UPSTREAM_PORT=8081"
rem Quiet hours: miners stay suspended every day between these times.
rem Accepts 24h ("16:00") or am/pm ("4pm"); set QUIET_ENABLED=0 to turn off.
set "QUIET_ENABLED=1"
set "QUIET_START=16:00"
set "QUIET_END=20:00"
rem To stop: run stop.bat. Avoid Ctrl+C here - cmd always asks "Terminate
rem batch job (Y/N)?" (can't be disabled), and a hasty Y can kill the proxy
rem before it resumes the miners.
cd C:\Users\Farken\Code\pause-mining
uv run miner_proxy.py
