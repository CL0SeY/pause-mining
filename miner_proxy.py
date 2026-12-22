"""Reverse proxy in front of an upstream LLM API (127.0.0.1:UPSTREAM_PORT) that suspends
Kryptex miner processes during LLM inference and resumes them after idle.

Run as Administrator (OpenProcess needs PROCESS_SUSPEND_RESUME).
"""

import asyncio
import ctypes
import logging
import os
from contextlib import asynccontextmanager

import httpx
import psutil
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

PROXY_HOST = "0.0.0.0"
PROXY_PORT = int(os.environ.get("PROXY_PORT", "8080"))
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT", "8081"))
UPSTREAM_URL = f"http://127.0.0.1:{UPSTREAM_PORT}"
IDLE_TIMEOUT = 120  # seconds of no inference before resuming miners (2 min)
MINER_EXES = {
    "srbminer-multi.exe",  # vanilla SRBMiner (handoff name)
    "peakminer.exe",  # vanilla PeakMiner (handoff name)
    "kryptex_peakminer.exe",  # observed on this rig (PIDs 17556/22572)
    "kryptex_srbminer.exe",  # Kryptex-prefixed variant, if it appears
    "kryptex_xmrig.exe", # xmr mining, it affects the whole system anyway
    "kryptex_SRBMiner-MULTI.exe",
}
INFERENCE_PATH_SUFFIXES = ("/chat/completions", "/completions", "/messages",
                           "/embeddings", "/responses")

def is_model_call(method: str, path: str) -> bool:
    # Only POSTs to inference endpoints run the model; GETs (models list,
    # health, static assets like service-worker.js) and other methods must
    # not pause miners.
    return method == "POST" and path.rstrip("/").endswith(INFERENCE_PATH_SUFFIXES)

# Hop-by-hop / framing headers must not be forwarded with a streamed body.
SKIP_HEADERS = {
    "host", "content-length", "transfer-encoding", "connection",
    "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "upgrade",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("miner-proxy")
# Per-request lines come from call_dedup below; these two loggers would
# repeat them (httpx echoes the upstream URL, uvicorn.access the client IP).
logging.getLogger("httpx").setLevel(logging.WARNING)

class _CallDedup:
    """Logs one line per request. Repeats of the same non-model call are
    hidden; when the call type changes, the suppressed run is summarised
    with its count and time span (from -> to). Model calls are always
    logged and reset the run."""

    def __init__(self) -> None:
        self._key: str | None = None
        self._count = 0
        self._first: datetime | None = None
        self._last: datetime | None = None

    def call(self, method: str, path: str, status: int) -> None:
        line = f"/{path}"
        if is_model_call(method, line):
            self.flush()
            log.info("%s %s %d", method, line, status)
            return
        now = datetime.now()
        key = f"{method} {line}"
        if key == self._key:
            self._count += 1
            self._last = now
            return
        self.flush()
        log.info("%s %s %d", method, line, status)
        self._key, self._count, self._first, self._last = key, 1, now, now

    def flush(self) -> None:
        if self._key is not None and self._count >= 2:
            log.info("%s repeated %dx (%s -> %s)", self._key, self._count,
                     self._first.strftime("%H:%M:%S"), self._last.strftime("%H:%M:%S"))
        self._key = None
        self._count = 0
        self._first = self._last = None


call_dedup = _CallDedup()


PROCESS_SUSPEND_RESUME = 0x0800
ntdll = ctypes.WinDLL("ntdll.dll")
kernel32 = ctypes.WinDLL("kernel32.dll")

state_lock = asyncio.Lock()
resume_task: asyncio.Task | None = None
is_paused = False
active_requests = 0
SWEEP_INTERVAL = 5  # re-suspend respawned miners this often while paused
sweep_task: asyncio.Task | None = None


def _miner_procs():
    # Yield live miner processes as (pid, name, create_time) tuples.
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = (proc.info["name"] or "").lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if name in MINER_EXES:
            try:
                ctime = proc.create_time()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            yield proc.info["pid"], name, ctime


# pid -> create_time for miners WE suspended. NtSuspendProcess is counted:
# each suspend needs a matching resume, so never suspend a pid twice.
# create_time guards against PID reuse after a miner exits.
suspended: dict[int, float] = {}


def _nt(fn, pid: int, name: str, action: str) -> bool:
    handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
    if not handle:
        log.warning("%s %s (pid %d): OpenProcess failed", action, name, pid)
        return False
    try:
        status = fn(handle)
        if status != 0:
            log.warning("%s %s (pid %d) failed: NTSTATUS 0x%08X", action, name, pid, status & 0xFFFFFFFF)
            return False
        log.info("%sd %s (pid %d)", "Suspende" if action == "Suspend" else "Resume", name, pid)
        return True
    finally:
        kernel32.CloseHandle(handle)


def toggle_miners(suspend: bool) -> None:
    if suspend:
        for pid, name, ctime in _miner_procs():
            if suspended.get(pid) == ctime:
                continue  # already frozen by us; re-suspending would stack the count
            if _nt(ntdll.NtSuspendProcess, pid, name, "Suspend"):
                suspended[pid] = ctime
    else:
        for pid, name, ctime in _miner_procs():
            if suspended.get(pid) not in (None, ctime):
                suspended.pop(pid, None)  # pid reused by a fresh process; old entry stale
            if pid not in suspended:
                # Not ours (e.g. leftover from an unclean stop): one resume is a no-op if running.
                _nt(ntdll.NtResumeProcess, pid, name, "Resume")
        for pid, ctime in list(suspended.items()):
            handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
            if not handle:
                suspended.pop(pid, None)  # exited while frozen; nothing to resume
                continue
            try:
                status = ntdll.NtResumeProcess(handle)
                if status != 0:
                    log.warning("Resume pid %d failed: NTSTATUS 0x%08X", pid, status & 0xFFFFFFFF)
                else:
                    log.info("Resumed pid %d", pid)
            finally:
                kernel32.CloseHandle(handle)
            suspended.pop(pid, None)


async def _sweep_loop() -> None:
    # Kryptex respawns suspended miners under new PIDs; re-freeze strays
    # until the idle cooldown resumes everything.
    try:
        while True:
            await asyncio.sleep(SWEEP_INTERVAL)
            async with state_lock:
                paused = is_paused and active_requests > 0
            if paused:
                await asyncio.to_thread(toggle_miners, True)
    except asyncio.CancelledError:
        pass


async def pause_miners() -> None:
    global is_paused, sweep_task
    async with state_lock:
        if not is_paused:
            await asyncio.to_thread(toggle_miners, True)
            is_paused = True
        if sweep_task is None or sweep_task.done():
            sweep_task = asyncio.create_task(_sweep_loop())


async def _stop_sweep() -> None:
    global sweep_task
    if sweep_task is not None:
        sweep_task.cancel()
        sweep_task = None


async def schedule_resume() -> None:
    global is_paused
    try:
        await asyncio.sleep(IDLE_TIMEOUT)
        async with state_lock:
            if active_requests == 0 and is_paused:
                await asyncio.to_thread(toggle_miners, False)
                is_paused = False
                await _stop_sweep()
    except asyncio.CancelledError:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Unfreeze leftovers from an unclean stop: suspended processes stay
    # suspended after the proxy dies, so always start unpaused.
    toggle_miners(suspend=False)
    app.state.client = httpx.AsyncClient(base_url=UPSTREAM_URL, timeout=None)
    try:
        yield
    finally:
        # Graceful stop (Ctrl+C / service stop): never leave miners frozen.
        call_dedup.flush()
        await _stop_sweep()
        toggle_miners(suspend=False)
        await app.state.client.aclose()


app = FastAPI(title="Miner Proxy", lifespan=lifespan)


@app.get("/_proxy/status")
async def proxy_status():
    call_dedup.call("GET", "_proxy/status", 200)
    async with state_lock:
        return {"paused": is_paused, "active_requests": active_requests,
                "idle_timeout": IDLE_TIMEOUT}


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def proxy(request: Request, path: str):
    global resume_task, active_requests
    is_inference = is_model_call(request.method, path)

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
        return JSONResponse({"error": f"cannot reach upstream at {UPSTREAM_URL}"}, status_code=502)

    call_dedup.call(request.method, path, r.status_code)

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
