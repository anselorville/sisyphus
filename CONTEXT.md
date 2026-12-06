# Context — Sisyphus 语音 Agent（v2.0）

## 产品愿景

**Marcus（马库斯）**：通用个人语音助手——覆盖日常交流、多源 `web_search`、邮件与本机服务控制，以及技术课题的 deep research，**不再是翻译机，也不是 coding-agent**。

**产品形态边界**：
- **Sisyphus 主软件（重资产）**：逐步演进为独立的桌面客户端（`client/` + `client/src-tauri/`），提供独立语音交互/调试能力、Serve 控制与供应商/设备管理。重度多模型对比调优留在外部兄弟仓库 `voice-agent-lab`。
- **Sisyphus-Voice 硬件封装（薄终端）**：物理硬件聚焦 ESP32 等轻量 MCU（不再推进树莓派路线）。无外接硬件时 `sisyphus` 可完全独立对话与调试；接入硬件后默认桌面端作 Serve/监控端使用。

## 四进程架构分层

1. **媒体平面（Python / Pipecat，`app/`，`:7860`）**：负责 WebRTC（`/api/offer`）、硬件 WebSocket（`/ws/device`）、Silero VAD、音频门控（`MicGateProcessor` / `TTSOutputGateProcessor`）、语义缓冲与打断控制；刻意不含业务 LLM，sidecar 失联时仍保持音频链路完整。
2. **云端语音模型网关（Rust / Axum，`model-gateway/`，`:7862`）**：高并发低延迟云端 ASR/TTS 路由中心，负责 HTTP/2 与 MiniMax WebSocket 连接池预热、中文适配度 + 效率评分排序及 hedged failover；目标作为唯一云端路由真源供跨项目复用。
3. **大脑 sidecar（TypeScript，`agent-runtime/`，`:7861`）**：基于 `@earendil-works/pi-coding-agent@0.86.0` 的 `createAgentSession()` 建立 8 个常驻 Pi Session（`general`、`code`、`web`、`device`、`mail`、`inspector`、`memory`、`scribe`）。全员默认 `deepseek:deepseek-flash` + `thinkingLevel: "off"`；固定模式判断与应答门（D6）走 Jev（`jev-latest`）+ 规则兜底；`web_search` 走 DeepSeek / Brave / Tavily / GLM MCP 多源路由。
4. **客户端（`client/` + `client/src-tauri/`，`:1420`）**：语音交互、话题账本与系统设置前端，以及未来的 Tauri 原生桌面壳。

## 归档与未来演化边界

- **虫群演化（`archives/swarm-ecology/`）**：第 3 代去中心化虫群治理模块（`Queen`、`PopulationRegistry`、`GeneBank`、`PheromoneMap`、`RoleIncubator`、`RoleExperienceTracker`、`ApiBudgetLedger`、`ProviderRouter`、`RpcChamber`、`Inspector`）与完整单元测试独立归档于此，已从 `agent-runtime` 启动根解耦。`TaskAssimilationOptions.onOutcome` 保留了后续按需重新接入的接口缝。
- **树莓派 Kiosk（`archives/raspberry-pi/`）**：已退役，不再作为硬件目标。
- **双工演进与 UX 路线**：统一由 [`docs/ROADMAP.md`](docs/ROADMAP.md) 与 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) 追踪；所有交互事件与工具调用持续落盘 SQLite `events` 表，供 `scripts/query-hci-events.sh` 与后续双工阶段消费。
