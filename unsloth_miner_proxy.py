"""Reverse proxy in front of Unsloth Desktop (127.0.0.1:8888) that suspends
Kryptex miner processes during LLM inference and resumes them after idle.

Run as Administrator (OpenProcess needs PROCESS_SUSPEND_RESUME).
"""

import asyncio
import ctypes
import logging
from contextlib import asynccontextmanager

import httpx
import psutil
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

UNSLOTH_URL = "http://127.0.0.1:8888"  # Settings -> API in Unsloth Desktop
PROXY_HOST = "0.0.0.0"
PROXY_PORT = 8080
IDLE_TIMEOUT = 120  # seconds of no inference before resuming miners (2 min)
MINER_EXES = {
    "srbminer-multi.exe",  # vanilla SRBMiner (handoff name)
    "peakminer.exe",  # vanilla PeakMiner (handoff name)
    "kryptex_peakminer.exe",  # observed on this rig (PIDs 17556/22572)
    "kryptex_srbminer.exe",  # Kryptex-prefixed variant, if it appears
    "kryptex_xmrig.exe", # xmr mining, it affects the whole system anyway
}
INFERENCE_KEYWORDS = ("completions", "messages", "embeddings")

# Hop-by-hop / framing headers must not be forwarded with a streamed body.
SKIP_HEADERS = {
    "host", "content-length", "transfer-encoding", "connection",
    "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "upgrade",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("miner-proxy")

PROCESS_SUSPEND_RESUME = 0x0800
ntdll = ctypes.WinDLL("ntdll.dll")
kernel32 = ctypes.WinDLL("kernel32.dll")

state_lock = asyncio.Lock()
resume_task: asyncio.Task | None = None
is_paused = False
active_requests = 0


def toggle_miners(suspend: bool) -> None:
    action = "Suspend" if suspend else "Resume"
    found = False
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = (proc.info["name"] or "").lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if name in MINER_EXES:
            found = True
            handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, proc.info["pid"])
            if not handle:
                log.warning("%s %s (pid %d): OpenProcess failed", action, name, proc.info["pid"])
                continue
            try:
                fn = ntdll.NtSuspendProcess if suspend else ntdll.NtResumeProcess
                status = fn(handle)
                if status != 0:
                    log.warning("%s %s (pid %d) failed: NTSTATUS 0x%08X", action, name, proc.info["pid"], status & 0xFFFFFFFF)
                else:
                    log.info("%sed %s (pid %d)", action.rstrip("e") or action, name, proc.info["pid"])
            finally:
                kernel32.CloseHandle(handle)
    if not found:
        log.info("%s: no miner process running (%s)", action, ", ".join(sorted(MINER_EXES)))


async def pause_miners() -> None:
    global is_paused
    async with state_lock:
        if not is_paused:
            await asyncio.to_thread(toggle_miners, True)
            is_paused = True


async def schedule_resume() -> None:
    global is_paused
    try:
        await asyncio.sleep(IDLE_TIMEOUT)
        async with state_lock:
            if active_requests == 0 and is_paused:
                await asyncio.to_thread(toggle_miners, False)
                is_paused = False
    except asyncio.CancelledError:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Unfreeze leftovers from an unclean stop: suspended processes stay
    # suspended after the proxy dies, so always start unpaused.
    toggle_miners(suspend=False)
    app.state.client = httpx.AsyncClient(base_url=UNSLOTH_URL, timeout=None)
    try:
        yield
    finally:
        # Graceful stop (Ctrl+C / service stop): never leave miners frozen.
        toggle_miners(suspend=False)
        await app.state.client.aclose()


app = FastAPI(title="Unsloth Miner Proxy", lifespan=lifespan)


@app.get("/_proxy/status")
async def proxy_status():
    async with state_lock:
        return {"paused": is_paused, "active_requests": active_requests,
                "idle_timeout": IDLE_TIMEOUT}


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def proxy(request: Request, path: str):
    global resume_task, active_requests
    is_inference = any(k in path for k in INFERENCE_KEYWORDS)

    if is_inference:
        async with state_lock:
            active_requests += 1
            if resume_task is not None:
                resume_task.cancel()
                resume_task = None
        await pause_miners()

    client: httpx.AsyncClient = request.app.state.client
    url = httpx.URL(path=f"/{path}", query=request.url.query.encode("utf-8"))
    headers = {k: v for k, v in request.headers.items() if k.lower() not in SKIP_HEADERS}
    body = await request.body()
    req = client.build_request(request.method, url, headers=headers, content=body)

    try:
        r = await client.send(req, stream=True)
    except httpx.ConnectError:
        if is_inference:
            async with state_lock:
                active_requests -= 1
                if active_requests == 0:
                    resume_task = asyncio.create_task(schedule_resume())
        return JSONResponse({"error": f"cannot reach Unsloth at {UNSLOTH_URL}"}, status_code=502)

    async def stream_and_cleanup():
        global resume_task, active_requests
        try:
            async for chunk in r.aiter_raw():
                yield chunk
        finally:
            await r.aclose()
            if is_inference:
                async with state_lock:
                    active_requests -= 1
                    if active_requests == 0:
                        resume_task = asyncio.create_task(schedule_resume())

    resp_headers = {k: v for k, v in r.headers.items() if k.lower() not in SKIP_HEADERS}
    return StreamingResponse(stream_and_cleanup(), status_code=r.status_code,
                             headers=resp_headers, media_type=r.headers.get("content-type"))


if __name__ == "__main__":
    uvicorn.run(app, host=PROXY_HOST, port=PROXY_PORT)
