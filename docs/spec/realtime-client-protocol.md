# Realtime Client Protocol Alignment (WebRTC & `/ws/device`)

本规范定义 `sisyphus` 后端对 **桌面 WebRTC（`/api/offer`）** 与 **硬件终端 WebSocket（`/ws/device`）** 两条入口的统一行为基线。硬件侧传输线格式以 `sisyphus-voice/docs/spec/device-protocol-v1.md`（Protocol v1.1）为准，两条入口在核心语音交互流程上必须保持行为一致。

## 1. 共享核心流水线（单一真相）

两条入口均通过 `app/realtime/media_pipeline.py` 的 `build_transport_media_pipeline()`、`app/api/realtime.py` 的 `_create_session_event_sink()` 与 `_start_sidecar_forwarder()` 驱动：

- **入站转写**：`STT -> VoiceActivity -> SemanticBuffer -> TranscriptEvents -> event_sink -> agent-runtime`。
- **出站播报**：`agent-runtime (voice.speech.enqueue) -> SpeechQueue -> PreSynthQueueProcessor -> StandaloneTTS`。
- **多句流式回答**：流式分句标 `replaceable: false`，`SpeechQueue` 严格 FIFO 保留，不相互覆盖。
- **空闲保活**：WebRTC 与 `/ws/device` 均设置 `cancel_on_idle_timeout=False`，由客户端生命周期显式断开连接。

## 2. 对齐项对照（以硬件 `/ws/device` 流程为基线）

| 能力 | `/ws/device`（硬件终端） | `/api/offer`（桌面 WebRTC） | 备注 |
|---|---|---|---|
| **环境上下文 `[环境]`** | 握手后通过 `build_device_context()` 注入城市/时区/日期 | 连接后后台通过 `build_device_context({"board": "desktop-webrtc"})` 注入同等 `[环境]` 块 | 问天气/时间不再因缺城市反问 |
| **空转写提示 `voice.error(stt_empty)`** | `notify_empty_turn=True`（0.75 s 宽限后未出转写即发 `voice.error`） | `settings.turn_mode == "manual"` 时启用 `notify_empty_turn=True` | `auto` 模式保持关闭避免环境噪声误报 |
| **Sidecar 离线提示 `voice.error(sidecar_unavailable)`** | 下发 `voice.error` | 下发 `voice.error`，桌面前端 `useVoiceSession` 退出 `thinking`/`speaking` 并展示 `lastError` | 与硬件 `device_fsm_on_error` 语义一致 |
| **客户端显式打断 `{"type": "interrupt"}`** | 取消 `SpeechQueue` 当前播报并注入 `InterruptionFrame` | 由共用 `ClientControlBridgeProcessor` 取消 `SpeechQueue` 并注入 `InterruptionFrame` | 桌面 `AgentControlMessage` 已开放 `interrupt` |
| **多端会话隔离 `session_id`** | 仅接收本 `session_id` 的 TTS 与事件 | 仅播放本 `session_id` 的 TTS，同时可旁路观察其他设备任务事件 | 配合 `/api/devices` `serve_mode_recommended` |

## 3. 差异保留（由传输介质决定）

- **采样率与编码**：硬件 `/ws/device` 使用 16 kHz PCM16 LE 裸帧（20 ms / 640 B）；桌面 WebRTC 由浏览器 Opus/WebRTC 协商音频轨。
- **手动闭麦尾音宽限**：硬件端已完成本地录音后闭麦，`mic_close_grace_seconds=0.02`；WebRTC 保留 `0.08` 覆盖浏览器流尾缓冲。
- **本地唤醒与半双工**：硬件端由 ESP32 `device_fsm` 负责本地 MultiNet7 唤醒、声学回声隔离与半双工门控；桌面端由系统回声消除 + 手动/自动麦控处理。
