# Sisyphus Architecture (v2.0)

> Single source of truth for Sisyphus's product positioning, 4-process runtime topology, repository boundaries, and evolution strategy.

## 1. Product Vision

**Marcus（马库斯）** is a general-purpose personal voice assistant — **not** a translation appliance and **not** a coding-only CLI. It handles everyday conversation, multi-source web search and deep research, email/device operations, and serves as the shared brain for both the standalone desktop client and lightweight ESP32 voice terminals.

## 2. Four-Process Runtime Topology

All ports are pinned in [`scripts/ports.env`](../scripts/ports.env) (see [`docs/ports.md`](ports.md)):

```mermaid
flowchart TB
    subgraph Clients["Terminals"]
        Desktop["Desktop / Web Client (:1420)<br/>client/ + client/src-tauri/<br/>WebRTC + Serve/Config UI"]
        ESP["ESP32 Hardware Wrapper<br/>sisyphus-voice<br/>/ws/device (16 kHz PCM16 + JSON)"]
    end

    subgraph Media["Media & Audio Gateway Layer (No business LLM)"]
        Backend["Python Pipecat Media Plane (app/, :7860)<br/>/api/offer · /ws/device · VAD · AudioGate · Debug Hub"]
        Gateway["Rust model-gateway (:7862)<br/>Primary cloud ASR/TTS router<br/>Warm pool · Mandarin/efficiency ranking · Hedged failover"]
        Local["Local / Offline Engines<br/>omlx (Mac dev) · faster-whisper + Piper (offline)"]
        Backend --> Gateway
        Backend -.fallback / local.-> Local
    end

    subgraph Brain["Voice Harness Brain (agent-runtime/, :7861)"]
        Runtime["TS Sidecar (@earendil-works/pi-coding-agent@0.86.0)<br/>8 resident roles · deepseek-flash · Jev decision layer<br/>Multi-provider web_search · Mail/Device tools · Scribe · SQLite FTS5"]
    end

    Desktop <-->|WebRTC| Backend
    ESP <-->|WebSocket| Backend
    Backend <-->|ws://127.0.0.1:7861/events| Runtime
```

### Subsystem Responsibilities

| Process / Component | Port / Bind | Responsibility | Key Constraint |
|---|---|---|---|
| **`app/`** (Python / Pipecat + FastAPI) | `0.0.0.0:7860` | WebRTC (`/api/offer`), hardware WebSocket (`/ws/device`), Silero VAD, `MicGateProcessor` / `TTSOutputGateProcessor`, semantic transcript buffer, `/debug` hub | Deliberately contains **no** business LLM; continues working for STT/TTS even if the sidecar disconnects |
| **`agent-runtime/`** (TypeScript / Node >=22.19) | `127.0.0.1:7861` | Task routing (`ReflexRouter`), Jev typed decision layer + ack gate, 8 Pi roles (`general`, `code`, `web`, `device`, `mail`, `inspector`, `memory`, `scribe`), multi-source `web_search`, Scribe topic ledger, SQLite (`worker_threads` + FTS5) | All roles default to `deepseek:deepseek-flash` with `thinkingLevel: "off"` for voice latency; raw PCM/audio never crosses `/events` |
| **`model-gateway/`** (Rust / Axum) | `127.0.0.1:7862` | Primary low-latency cloud ASR/TTS routing engine: warm HTTP/2 & MiniMax WS connection pools, Mandarin-fitness + EWMA efficiency scoring, hedged failover | Target single source of truth for cloud audio routing; designed to be reusable across applications |
| **`client/`** (React / Vite + `src-tauri/`) | `localhost:1420` | Future standalone desktop software for Sisyphus: Serve lifecycle/monitoring, Provider & ESP32 setup/config, and independent voice interaction + debugging | `client/src-tauri/` is the desktop shell foundation; heavy multi-model benchmarking lives in external `voice-agent-lab` |

## 3. Hardware & Client Boundaries

- **Standalone Software First**: `sisyphus` must remain independently usable and debuggable on the host desktop without requiring external hardware.
- **Thin Hardware Wrapper (`sisyphus-voice`)**: Physical hardware is standardized on lightweight MCU nodes (currently `esp32-s3-n16r8-kit` over `/ws/device` defined in `sisyphus-voice/docs/spec/device-protocol-v1.md`), keeping heavy compute and state inside `sisyphus`.
- **Raspberry Pi Retired**: Raspberry Pi kiosk scripts are archived in [`archives/raspberry-pi/`](../archives/raspberry-pi/README.md).
- **Multi-Endpoint Session Convention**: By operational convention, when an ESP32 hardware terminal is active, the desktop software defaults to Serve/Monitor mode rather than speaking simultaneously on both devices. Technical `session_id` isolation across concurrent clients is scheduled for Phase 2.

## 4. Sibling Projects & Archived Evolution

- **Swarm Ecology (`archives/swarm-ecology/`)**: The Gen-3 decentralized swarm governance modules (`Queen`, `PopulationRegistry`, `GeneBank`, `PheromoneMap`, `RoleIncubator`, `RoleExperienceTracker`, `ApiBudgetLedger`, `ProviderRouter`, `RpcChamber`, `Inspector`) are archived intact with unit tests and decoupled from the active startup path. Re-integration seams are preserved in [`agent-runtime/src/tasks/task-assimilation.ts`](../agent-runtime/src/tasks/task-assimilation.ts) (`onOutcome`) and [`agent-runtime/src/index.ts`](../agent-runtime/src/index.ts).
- **`voice-agent-lab` (External Sibling Repo)**: Heavy multi-model tuning, parameter sweeps, and comparative benchmarking belong in `voice-agent-lab`. `sisyphus` retains provider pool management, voice selection, and runtime health diagnostics, moving toward a unified capability exchange contract.

## 5. Key Design Specs & ADRs

- Duplex Voice Harness design: [`docs/spec/duplex-voice-architecture.md`](spec/duplex-voice-architecture.md)
- Client UX optimization plan: [`docs/spec/voice-ux-optimization-plan.md`](spec/voice-ux-optimization-plan.md)
- Jev typed decision layer: [`docs/jev-decision-layer.md`](jev-decision-layer.md)
- Multi-provider web search: [`docs/web-search.md`](web-search.md)
- Port table & process ownership: [`docs/ports.md`](ports.md)
- Pi SDK Phase A/B ADR: [`docs/adr/0001-phase-a-b-path-for-oh-my-pi.md`](adr/0001-phase-a-b-path-for-oh-my-pi.md)
- Performance baseline: [`docs/performance-baseline.md`](performance-baseline.md)
