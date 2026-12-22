# pause-mining

Reverse proxy that pauses Kryptex miners while the upstream LLM API is doing inference, then resumes them when idle. Frees VRAM/CPU for inference without stopping mining the rest of the time.

## How it works

- Listens on `:8080`, forwards everything to the upstream API at `127.0.0.1:8081` (configurable via `UPSTREAM_PORT`).
- Only `POST` requests to model-call endpoints (`/chat/completions`, `/completions`, `/messages`, `/embeddings`, `/responses`) pause miners → `NtSuspendProcess` on known miner EXEs, immediately. `GET`s (models list, health, static assets) never pause.
- Non-inference requests (models list, health checks) pass through without touching miners.
- Request logging is deduplicated: one line per call; repeats of the same non-model call are hidden, and when the call type changes a summary line reports the count and the time span (`GET /service-worker.js repeated 6x (18:02:19 -> 18:03:19)`).
- After the last inference stream closes, waits `IDLE_TIMEOUT` (120 s) with zero active inference requests, then `NtResumeProcess`.
- **Quiet hours**: every day between `QUIET_START` and `QUIET_END` (default 16:00–20:00) miners stay suspended even when no inference is running. When the window ends they resume — unless inference is still in flight, in which case the normal idle-resume path applies. `QUIET_ENABLED=0` turns the feature off.
- Tracks concurrent inference requests (`active_requests`), so overlapping chat/completion calls can't trigger an early resume.
- Startup and graceful shutdown both resume miners, so an unclean stop never leaves them frozen.

Suspended miners stay in RAM holding no GPU/CPU; resume continues hashing where it left off.

## Requirements

- Windows (uses `ntdll.NtSuspendProcess` / `NtResumeProcess` via `ctypes`)
- **Run as Administrator** — `OpenProcess(PROCESS_SUSPEND_RESUME)` fails otherwise
- An OpenAI-compatible LLM API server running (e.g. Unsloth Desktop with API enabled, `Settings → API`) on `127.0.0.1:8081` by default
- Python ≥ 3.13 ([uv](https://docs.astral.sh/uv/) recommended)

## Miner processes handled

Matched case-insensitively by EXE name (edit `MINER_EXES` in `miner_proxy.py` to add yours):

| EXE | What it is |
|---|---|
| `srbminer-multi.exe` | vanilla SRBMiner |
| `peakminer.exe` | vanilla PeakMiner |
| `kryptex_peakminer.exe` | Kryptex PeakMiner (observed on dev rig) |
| `kryptex_srbminer.exe` | Kryptex-prefixed variant |
| `kryptex_xmrig.exe` | Kryptex XMRig (CPU — affects whole system) |

Unknown PIDs / `OpenProcess` failures are logged, not fatal.

## Usage

```powershell
# from this folder, Admin terminal:
uv sync
uv run miner_proxy.py
```

Then point OpenAI-compatible clients at the proxy instead of the upstream API directly:

- Base URL: `http://localhost:8080/v1`
- Example: `POST http://localhost:8080/v1/chat/completions`

The upstream API keeps listening on `:8081`; only traffic through `:8080` triggers pause/resume.

To stop, run `stop.bat` (or `POST http://localhost:8080/_proxy/shutdown`, localhost only). The proxy resumes the miners and exits cleanly, so its window closes by itself — no Ctrl+C needed.

## Status endpoint

```powershell
curl http://localhost:8080/_proxy/status
# {"paused":true,"active_requests":1,"idle_timeout":120,
#  "quiet_hours":{"enabled":true,"window":"16:00-20:00","active":false}}
```

| Field | Meaning |
|---|---|
| `paused` | miners currently suspended (inference pause or quiet hours) |
| `active_requests` | inference streams in flight |
| `idle_timeout` | seconds of zero activity before resume |
| `quiet_hours.enabled` | quiet-hours feature on/off |
| `quiet_hours.window` | daily window, `QUIET_START`-`QUIET_END` |
| `quiet_hours.active` | currently inside the quiet window |

## Configuration

Ports and quiet hours are set in `start.bat` (env vars) or by setting those env vars before running `miner_proxy.py` directly. Other constants are at the top of `miner_proxy.py`:

| Constant | Default | Meaning |
|---|---|---|
| `UPSTREAM_URL` | `http://127.0.0.1:8081` (from `UPSTREAM_PORT`) | upstream LLM API |
| `PROXY_HOST` / `PROXY_PORT` | `0.0.0.0` / `8080` (from `PROXY_PORT`) | where the proxy listens |
| `IDLE_TIMEOUT` | `120` | idle seconds before resume |
| `QUIET_ENABLED` | `1` | `0` disables quiet hours |
| `QUIET_START` / `QUIET_END` | `16:00` / `20:00` | daily quiet window (24h or am/pm, e.g. `4pm`); may span midnight |
| `MINER_EXES` | see table | EXE names to suspend |
| `INFERENCE_PATH_SUFFIXES` | `/chat/completions`, `/completions`, `/messages`, `/embeddings`, `/responses` | `POST` path suffixes that count as model calls |

## Troubleshooting

- `OpenProcess failed` in logs → not running as Admin. Restart terminal as Administrator.
- `cannot reach upstream at ...` (HTTP 502) → upstream API isn't running or port changed; fix `UPSTREAM_PORT` in `start.bat`.
- Miners never pause → client is hitting the upstream (`:8081`) directly instead of `:8080`, or the request isn't a `POST` to a model-call endpoint.
- Miners never resume → an inference stream is still open (check `active_requests`), or the proxy was killed; just restart it — startup always resumes.
- `Terminate batch job (Y/N)?` when pressing Ctrl+C → that prompt is baked into cmd.exe and can't be disabled. Answer `N` and the proxy's graceful shutdown finishes (the window then closes on its own), or use `stop.bat` instead. A hasty `Y` can kill the proxy before it resumes the miners — the next start resumes them anyway.
