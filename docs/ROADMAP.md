# Sisyphus Roadmap (v2.0)

> Single source of truth for milestone status, phased refactoring execution, active blockers, and acceptance gates.
> Detailed architecture specs: [`docs/ARCHITECTURE.md`](ARCHITECTURE.md) · [`docs/spec/duplex-voice-architecture.md`](spec/duplex-voice-architecture.md) · [`docs/spec/voice-ux-optimization-plan.md`](spec/voice-ux-optimization-plan.md)

Status legend: ✅ Done · 🚧 In Progress · ⏸ Blocked · ⏳ Planned

---

## Milestone Overview

| Phase | Scope | Status | Key Outcome |
|---|---|---|---|
| **Phase 0** | Baseline freeze, archival & doc consolidation | ✅ | Tagged `archive/v0-legacy-monolith` & `archive/xiaoai-research`; removed `legacy/` & `.proj-init/`; archived Raspberry Pi & Swarm Ecology (`archives/swarm-ecology/`); cleaned dead media-plane LLM builders; consolidated docs |
| **Phase 1** | Rust gateway consolidation, `server.py` modularization & capability contract | ✅ | Hardened `model-gateway` tests (`hedge.rs`, `routes.rs`, `config.rs`, `pool.rs`); retired broken `edge_tts` across Rust & Python; split `app/server.py` (1,241 → 165 lines) into `app/api/`; added `voice-agent-lab` capability contract + importer; resolved B1 elevation loop |
| **Phase 2** | Multi-endpoint `session_id` isolation & **Hardware M1** | ✅ | Verified live on `esp32-s3-n16r8-kit` (USB flash + LAN HTTP OTA + multi-turn acoustic E2E); aligned WebRTC `/api/offer` with `/ws/device`; added `ConversationSessionLedger` (timeline boundary + session-pinned MiniMax `speech-2.8-turbo` + 16/24 kHz warm WS pool + direct gateway TTS) and `uvicorn websockets-sansio` |
| **Phase 3** | Duplex Voice Harness (S1 Live → S5 Decoupling) | ✅ | Enabled Ack Gate `live`; added `ToolLatencyAnalyzer` (S1), `Ticker` & `ProgressNarrator` (S2), `TurnJudgeD1` (S3), `OverlapClassifierD2` + PCM16 media-plane ducking/pause/resume (S4), and `ConversationHost` + `FloorManager` wired into `TaskExecutor` (S5) |
| **Phase 4** | Standalone Desktop Client (Tauri) & UX P1–P3 | ✅ | Refactored home screen around `VoiceOrb` + `LiveCaption` + collapsible `SessionDrawer` with Serve/Monitor hardware telemetry (`HardwareMonitorCard`), Space/Esc shortcuts, light/dark/system theme toggle (`useTheme`), Simplified Chinese copy, and verified Tauri Rust build |

---

## Duplex Architecture & UX Track Breakdown

### Duplex Voice Architecture (`docs/spec/duplex-voice-architecture.md`)

| Stage | Content | Depends On | Status |
|---|---|---|---|
| **S1** | `turn.trace` per-turn timing ledger; tool latency analyzer; Ack Gate D6 | — | ✅ Ack Gate default switched to `live`; `ToolLatencyAnalyzer` wired into `TaskExecutor` |
| **S2** | Ticker silence budget & ETA; Progress Narrator replacing static filler | S1 | ✅ `Ticker` + `ProgressNarrator` wired into `TaskExecutor` with zero-repetition narration |
| **S3** | Turn Judge D1 (end-of-turn classification) | S1 | ✅ `TurnJudgeD1` rule + Jev `DecisionSpec` implemented & tested |
| **S4** | Overlap Classifier D2 & media-plane volume ducking / pause / resume | S3 | ✅ `OverlapClassifierD2` + `PreSynthQueueProcessor` PCM16 ducking/pause/resume implemented & tested |
| **S5** | Conversation Host vs. Execution Track decoupling & Floor Manager | S2, S4 | ✅ `ConversationHost` (instant busy-task status/ETA/clock replies) + `FloorManager` implemented & wired |
| **S6** | Speculative pre-warming & decision disagreement feedback loop | S3, S5 | ⏳ |

### Desktop & Client UX (`docs/spec/voice-ux-optimization-plan.md`)

| Stage | Content | Status | Notes |
|---|---|---|---|
| **P0** | Voice event forwarding, `useVoiceSession` state machine, remote audio level | ✅ | Voice events + B1 elevation confirmation wired end-to-end |
| **P1** | `VoiceOrb`, `LiveCaption`, `SessionDrawer`, remove Connect button / decorative `EcologyPanel` | ✅ | Primary screen centered on `VoiceOrb` + `LiveCaption`; `EcologyPanel`/`TaskNestPanel`/`HardwareMonitorCard` folded into `SessionDrawer` |
| **P2** | Talk controls, interrupt button, structured error taxonomy, elevation cards, onboarding, audio cues | ✅ | `Space` hold-to-talk, `Esc` + Interrupt button (`{"type":"interrupt"}`), `voice.error` handling, elevation confirmation wired |
| **P3** | Copy dictionary, dark mode, semantic tokens, motion & visual regression | ✅ | Simplified Chinese UI copy (`zh-CN`), `useTheme` light/dark/system toggle over `[data-theme="dark"]` tokens, reduced-motion support |
| **P4** | Client telemetry & latency overlay | ⏳ | Shares `turn.trace` data from S1 |

---

## Active Blockers & Known Gaps

| ID | Issue | Impact | Resolution Path |
|---|---|---|---|
| **B1** | ✅ Resolved (Phase 1): `CapabilityGateway.deny()`, `TaskExecutor` `diplomacy.elevation.response` + spoken `ReflexRouter` resolution, `browser_wire` elevation forwarding, and `ClientControlBridgeProcessor` wired end-to-end | P0 elevation events, P2 elevation cards | Ready for live verification |
| **B2** | Zhipu ASR balance exhausted (`429`) | Default Zhipu STT unavailable without top-up | Bypassed via `model_providers.json` + Rust `model-gateway` priority (`minimax` / `mimo` / `assemblyai`) |
| **B3** | ✅ Resolved (2026-11-12): TypeSafe `451` region block bypassed via router OpenClash rule; `jev-1.14.0` operational | — | Residual risk: switching host off `en0` (192.168.2.x) to `en1` (192.168.1.x) re-triggers 451 |

### Unverified Real-World Gates (Pre-M1)
- Real human microphone/speaker full-duplex conversation check (`scripts/voice-smoke.py` and `scripts/device-smoke.py` use synthetic audio only).
- Real ESP32-S3 (`sisyphus-voice`) formal HCI acceptance log (50 wake-word trials, 10-turn latency log, 2h stability soak, reconnect after backend restart).
- `mail_reply` / `mail_forward` / `mail_trash` post-confirmation live execution (`mail_send` verified).
- Non-mail `DeviceTools` hardware/OS target decision.
