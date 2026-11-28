# pause-mining

Reverse proxy that pauses Kryptex miners while Unsloth Desktop is doing LLM inference, then resumes them when idle. Frees VRAM/CPU for inference without stopping mining the rest of the time.

## How it works

- Listens on `:8080`, forwards everything to Unsloth Desktop at `127.0.0.1:8888`.
- Any request path containing `completions`, `messages`, or `embeddings` counts as inference → `NtSuspendProcess` on known miner EXEs, immediately.
- Non-inference requests (models list, health checks) pass through without touching miners.
- After the last inference stream closes, waits `IDLE_TIMEOUT` (120 s) with zero active inference requests, then `NtResumeProcess`.
- Tracks concurrent inference requests (`active_requests`), so overlapping chat/completion calls can't trigger an early resume.
- Startup and graceful shutdown both resume miners, so an unclean stop never leaves them frozen.

Suspended miners stay in RAM holding no GPU/CPU; resume continues hashing where it left off.

## Requirements

- Windows (uses `ntdll.NtSuspendProcess` / `NtResumeProcess` via `ctypes`)
- **Run as Administrator** — `OpenProcess(PROCESS_SUSPEND_RESUME)` fails otherwise
- Unsloth Desktop running with API enabled (`Settings → API`, default `127.0.0.1:8888`)
- Python ≥ 3.13 ([uv](https://docs.astral.sh/uv/) recommended)

## Miner processes handled

Matched case-insensitively by EXE name (edit `MINER_EXES` in `unsloth_miner_proxy.py` to add yours):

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
uv run unsloth_miner_proxy.py
```

Then point OpenAI-compatible clients at the proxy instead of Unsloth directly:

- Base URL: `http://localhost:8080/v1`
- Example: `POST http://localhost:8080/v1/chat/completions`

Unsloth itself keeps listening on `:8888`; only traffic through `:8080` triggers pause/resume.

## Status endpoint

```powershell
curl http://localhost:8080/_proxy/status
# {"paused":true,"active_requests":1,"idle_timeout":120}
```

| Field | Meaning |
|---|---|
| `paused` | miners currently suspended |
| `active_requests` | inference streams in flight |
| `idle_timeout` | seconds of zero activity before resume |

## Configuration

Constants at the top of `unsloth_miner_proxy.py`:

| Constant | Default | Meaning |
|---|---|---|
| `UNSLOTH_URL` | `http://127.0.0.1:8888` | Unsloth Desktop API |
| `PROXY_HOST` / `PROXY_PORT` | `0.0.0.0` / `8080` | where the proxy listens |
| `IDLE_TIMEOUT` | `120` | idle seconds before resume |
| `MINER_EXES` | see table | EXE names to suspend |
| `INFERENCE_KEYWORDS` | `completions`, `messages`, `embeddings` | path substrings that count as inference |

## Troubleshooting

- `OpenProcess failed` in logs → not running as Admin. Restart terminal as Administrator.
- `cannot reach Unsloth at ...` (HTTP 502) → Unsloth Desktop isn't running or API port changed; fix `UNSLOTH_URL`.
- Miners never pause → client is hitting `:8888` directly instead of `:8080`, or the path lacks an inference keyword.
- Miners never resume → an inference stream is still open (check `active_requests`), or the proxy was killed; just restart it — startup always resumes.
