# Sisyphus Voice Agent (Marcus)

A personal voice assistant (**Marcus**) with a shared software brain, low-latency Rust audio gateway, Python/Pipecat media plane, and lightweight ESP32 hardware terminal support (`sisyphus-voice`).

Four processes compose the running stack (ports pinned in [`scripts/ports.env`](scripts/ports.env)):

- **Python media plane** (`app/`, port `7860`, built on [Pipecat](https://github.com/pipecat-ai/pipecat)): handles WebRTC (`/api/offer`) and ESP32 hardware WebSocket (`/ws/device`), Silero VAD, manual/auto audio gating, semantic transcript buffering, and `/debug`. Deliberately carries **no** business LLM/reasoning (verified in `tests/realtime/test_media_pipeline.py`) and keeps STT/TTS functional even if the sidecar disconnects.
- **TypeScript `agent-runtime` sidecar** (`agent-runtime/`, port `7861`): the brain — Jev typed decision layer + rule fallback, `ReflexRouter`, 8 resident Pi roles (`@earendil-works/pi-coding-agent@0.86.0`), multi-provider `web_search`, mail/device tools, Scribe topic ledger, and SQLite (`worker_threads` + FTS5).
- **Rust `model-gateway`** (`model-gateway/`, port `7862`): primary low-latency cloud ASR/TTS router with warm HTTP/2 and MiniMax WebSocket connection pools, Mandarin-fitness + EWMA efficiency ranking, and hedged failover.
- **Voice client** (`client/` + `client/src-tauri/`, port `1420`): React/Vite UI (with Tauri desktop shell foundation) for standalone voice interaction, Serve/provider management, and hardware visibility.

Authoritative architecture and milestone tracking:
- Architecture & boundaries: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- Roadmap & blockers: [`docs/ROADMAP.md`](docs/ROADMAP.md)
- Ports & process control: [`docs/ports.md`](docs/ports.md)

## Current Stack

- **LLM**: DeepSeek `deepseek-flash` (all roles, `thinkingLevel: "off"` for low voice latency).
- **Decision layer**: TypeSafe `jev-latest` (`TYPESAFE_API_KEY`) with deterministic rule fallback (`docs/jev-decision-layer.md`).
- **Cloud ASR / TTS pool** (configured in `model_providers.json`, routed via `model-gateway` with Python fallback): MiniMax (`asr-1.0` / `speech-2.8-hd`), Xiaomi MiMo, Zhipu GLM ASR, AssemblyAI, Cartesia, OpenRouter, and LAN VoxCPM2-CUDA.
- **Offline / Mac dev engines**: `ENGINE=offline` uses `faster-whisper` + `Piper`; `ENGINE=omlx` uses local Apple Silicon oMLX (`http://127.0.0.1:6789/v1`).
- **Hardware wrapper**: ESP32-S3 (`sisyphus-voice`) connects to `ws://<host>:7860/ws/device` (16 kHz PCM16 mono `640 B / 20 ms` + JSON events).

## Setup

Requires Python 3.11+ with [uv](https://docs.astral.sh/uv/), Node.js `>=22.19.0`, and Rust (`cargo`).

```bash
uv sync
cp .env.example .env
```

Populate `.env` with the API keys for the providers you enable (`DEEPSEEK_API_KEY`, `MINIMAX_API_KEY`, `MIMO_API_KEY`, `ZHIPU_API_KEY`, `TYPESAFE_API_KEY`, `BRAVE_SEARCH_API_KEY`, etc.), or set `ENGINE=omlx` / `ENGINE=offline` for local-only media tests.

## Run & Verify

`scripts/start.sh` stops stale repo-owned processes and starts all four services (`sidecar` -> `gateway` -> `backend` -> `frontend`), rebuilding `agent-runtime/dist/` and `model-gateway` when needed:

```bash
scripts/start.sh                 # start sidecar, gateway, backend, frontend
scripts/start.sh status          # check port ownership and stale builds
scripts/stop.sh                  # stop all four services
scripts/restart-backend.sh       # restart backend (pass --hard to force device reconnect)
```

Smoke tests and diagnostics:

```bash
uv run python scripts/doctor.py --live       # check keys, ports, and provider reachability
uv run python scripts/voice-smoke.py --suite # end-to-end WebRTC voice smoke test
uv run python scripts/device-smoke.py        # end-to-end /ws/device hardware protocol smoke test
scripts/query-hci-events.sh --latency        # per-turn latency breakdown from SQLite events
```

Test suites:

```bash
(cd model-gateway && cargo test)
(cd agent-runtime && npm run build && npm test)
(cd client && npm test -- --run && npm run build)
uv run pytest -q --ignore=tests/performance --ignore=tests/validate
```

## Repository Layout

- `app/` — Python/Pipecat media plane (`server.py`, `realtime/`, `providers/`, `provider_pool.py`, `gateway_client.py`, `device_context.py`, `debug_hub.py`, `model_providers.py`, `model_adapters/`).
- `agent-runtime/` — TypeScript sidecar (`src/index.ts`, `decision/`, `roles/`, `tasks/`, `routing/`, `voice/`, `search/`, `tools/`, `scribe/`, `storage/`, `telemetry/`).
- `model-gateway/` — Rust/Axum low-latency cloud ASR/TTS gateway (`src/pool.rs`, `src/hedge.rs`, `src/routes.rs`, `src/providers/`).
- `client/` — React/Vite UI and `src-tauri/` desktop shell.
- `scripts/` — Unified startup, port resolution (`ports.env`), smoke tests, and HCI query tools.
- `docs/` — Single-source architecture, roadmap, duplex specs, UX plan, and performance baseline.
- `archives/` — Preserved Gen-3 Swarm Ecology modules (`archives/swarm-ecology/`), retired Raspberry Pi kiosk scripts (`archives/raspberry-pi/`), and historical snapshots (`archives/docs/`).

## Known Gaps

- Browser/desktop WebRTC and ESP32 `/ws/device` sessions currently share sidecar broadcast output rather than strict per-session routing (tracked for Phase 2).
- `CapabilityGateway.approve()` elevation UI loop is not wired end-to-end (`docs/ROADMAP.md` blocker B1).
- `model-gateway/` unit/integration test coverage for `hedge.rs`, `routes.rs`, `config.rs`, and `providers/` is minimal (tracked for Phase 1).
- Full human microphone/speaker duplex and ESP32 hardware HCI acceptance runs remain to be logged in `docs/hci-observations.md`.
