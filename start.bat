@ECHO OFF
rem Ports: change these, then restart.
rem   PROXY_PORT    - port the proxy listens on (clients connect here)
rem   UPSTREAM_PORT - upstream LLM API port to forward to (e.g. Unsloth Desktop Settings -> API)
set "PROXY_PORT=9931"
set "UPSTREAM_PORT=9932"
cd C:\Users\Farken\Code\pause-mining
uv run miner_proxy.py
