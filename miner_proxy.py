"""Reverse proxy in front of an upstream LLM API (127.0.0.1:UPSTREAM_PORT) that suspends
Kryptex miner processes during LLM inference and resumes them after idle.

Run as Administrator (OpenProcess needs PROCESS_SUSPEND_RESUME).
"""

import asyncio
import ctypes
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime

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
# Daily quiet hours: miners stay suspended for the whole window even when no
# inference is running. Start inclusive, end exclusive; the window may span
# midnight (e.g. 22:00-06:00). QUIET_ENABLED=0 turns the feature off.
QUIET_ENABLED = os.environ.get("QUIET_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
QUIET_START = os.environ.get("QUIET_START", "16:00")
QUIET_END = os.environ.get("QUIET_END", "20:00")
QUIET_CHECK_INTERVAL = 30  # seconds between quiet-window checks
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


def _parse_quiet_time(text: str) -> int | None:
    """'16:00', '4:30pm' or '20' -> minutes since midnight; None if invalid."""
    t = text.strip().lower().replace(" ", "")
    suffix = t[-2:] if t[-2:] in ("am", "pm") else ""
    if suffix:
        t = t[:-2]
    try:
        hours, _, minutes = t.partition(":")
        h, m = int(hours), int(minutes or 0)
    except ValueError:
        return None
    if suffix == "pm" and h < 12:
        h += 12
    elif suffix == "am" and h == 12:
        h = 0
    if not (0 <= h < 24 and 0 <= m < 60):
        return None
    return h * 60 + m


QUIET_START_MIN = _parse_quiet_time(QUIET_START)
QUIET_END_MIN = _parse_quiet_time(QUIET_END)
if QUIET_ENABLED and (QUIET_START_MIN is None or QUIET_END_MIN is None
                      or QUIET_START_MIN == QUIET_END_MIN):
    log.warning("Invalid QUIET_START/QUIET_END (%r / %r): quiet hours disabled",
                QUIET_START, QUIET_END)
    QUIET_ENABLED = False
elif QUIET_ENABLED:
    log.info("Quiet hours %s-%s daily: miners stay suspended throughout the window",
             QUIET_START, QUIET_END)


def _in_quiet_hours(now: datetime) -> bool:
    # Start inclusive, end exclusive; windows crossing midnight are allowed.
    if not QUIET_ENABLED:
        return False
    t = now.hour * 60 + now.minute
    if QUIET_START_MIN < QUIET_END_MIN:
        return QUIET_START_MIN <= t < QUIET_END_MIN
    return t >= QUIET_START_MIN or t < QUIET_END_MIN


PROCESS_SUSPEND_RESUME = 0x0800
ntdll = ctypes.WinDLL("ntdll.dll")
kernel32 = ctypes.WinDLL("kernel32.dll")

state_lock = asyncio.Lock()
resume_task: asyncio.Task | None = None
is_paused = False
active_requests = 0
SWEEP_INTERVAL = 5  # re-suspend respawned miners this often while paused
sweep_task: asyncio.Task | None = None
quiet_active = False  # inside the daily quiet window -> miners stay suspended
quiet_task: asyncio.Task | None = None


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
    # while paused (inference cooldown or quiet hours).
    try:
        while True:
            await asyncio.sleep(SWEEP_INTERVAL)
            async with state_lock:
                paused = quiet_active or (is_paused and active_requests > 0)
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
            # During quiet hours the quiet loop owns the resume: miners must
            # stay suspended until the window ends.
            if active_requests == 0 and is_paused and not quiet_active:
                await asyncio.to_thread(toggle_miners, False)
                is_paused = False
                await _stop_sweep()
    except asyncio.CancelledError:
        pass


async def _quiet_loop() -> None:
    global quiet_active, sweep_task, is_paused
    # Edge-triggered poll: acts only when the window state flips, so the
    # 30 s tick can't spam suspend/resume. The first pass applies the state
    # without announcing a (non-)transition.
    was_in_quiet: bool | None = None
    try:
        while True:
            quiet = _in_quiet_hours(datetime.now())
            if quiet != was_in_quiet:
                first = was_in_quiet is None
                was_in_quiet = quiet
                async with state_lock:
                    if quiet:
                        log.info("Quiet hours (%s-%s): suspending miners", QUIET_START, QUIET_END)
                        quiet_active = True
                        await asyncio.to_thread(toggle_miners, True)
                        if sweep_task is None or sweep_task.done():
                            sweep_task = asyncio.create_task(_sweep_loop())
                    elif not first:
                        quiet_active = False
                        if active_requests == 0:
                            log.info("Quiet hours over: resuming miners")
                            await asyncio.to_thread(toggle_miners, False)
                            is_paused = False
                            await _stop_sweep()
                        else:
                            # Inference still in flight: stay paused and let the
                            # normal idle-resume path take over.
                            log.info("Quiet hours over, inference still running: staying paused")
            await asyncio.sleep(QUIET_CHECK_INTERVAL)
    except asyncio.CancelledError:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Unfreeze leftovers from an unclean stop: suspended processes stay
    # suspended after the proxy dies, so always start unpaused.
    global quiet_task
    toggle_miners(suspend=False)
    app.state.client = httpx.AsyncClient(base_url=UPSTREAM_URL, timeout=None)
    if QUIET_ENABLED:
        quiet_task = asyncio.create_task(_quiet_loop())
    try:
        yield
    finally:
        # Graceful stop (Ctrl+C / service stop): never leave miners frozen.
        call_dedup.flush()
        if quiet_task is not None:
            quiet_task.cancel()
        await _stop_sweep()
        toggle_miners(suspend=False)
        await app.state.client.aclose()


app = FastAPI(title="Miner Proxy", lifespan=lifespan)


@app.get("/_proxy/status")
async def proxy_status():
    call_dedup.call("GET", "_proxy/status", 200)
    async with state_lock:
        return {"paused": is_paused or quiet_active, "active_requests": active_requests,
                "idle_timeout": IDLE_TIMEOUT,
                "quiet_hours": {"enabled": QUIET_ENABLED,
                                "window": f"{QUIET_START}-{QUIET_END}",
                                "active": quiet_active}}


@app.post("/_proxy/shutdown")
async def proxy_shutdown(request: Request):
    # Localhost-only: nothing on the LAN should be able to stop the proxy.
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1"):
        log.warning("Shutdown request from %s rejected (localhost only)", host)
        return JSONResponse({"error": "shutdown is localhost-only"}, status_code=403)
    server = getattr(request.app.state, "server", None)
    if server is None:
        return JSONResponse({"error": "server handle unavailable"}, status_code=500)
    log.info("Shutdown requested from localhost: resuming miners, then exiting")
    server.should_exit = True  # uvicorn shuts down cleanly -> lifespan resumes miners
    return JSONResponse({"ok": True})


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
    except httpx.TransportError as exc:
        # Upstream unreachable or dropped before it sent any response headers.
        log.warning("Upstream %s %s failed: %s: %s", request.method, path,
                    type(exc).__name__, exc)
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
        except (httpx.HTTPError, OSError) as exc:
            # Upstream died mid-stream (crash, restart, aborted request).
            # Response headers are already on the wire, so we can only end
            # the stream; cleanup in finally still runs.
            log.warning("Upstream stream interrupted: %s: %s",
                        type(exc).__name__, exc)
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
    # Keep a Server handle on app.state so /_proxy/shutdown can request a
    # clean exit (should_exit) instead of Ctrl+C + cmd's "Terminate batch job?".
    server = uvicorn.Server(uvicorn.Config(app, host=PROXY_HOST, port=PROXY_PORT))
    # Config.__init__ already applied uvicorn's dictConfig (which forces
    # uvicorn.access back to INFO); its access lines are replaced by
    # call_dedup's per-call lines, so silence it here.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    app.state.server = server
    server.run()
