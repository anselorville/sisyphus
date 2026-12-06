# Sisyphus Voice Agent（Marcus / 马库斯）

通用个人语音助手 **Marcus（马库斯）** 的主控软件与后端平台，结合了低延迟 Rust 语音模型网关、Python/Pipecat 媒体平面、TypeScript `agent-runtime` 大脑与桌面客户端，并支持通过 `/ws/device` 接入轻量级 ESP32 语音硬件终端（[`sisyphus-voice`](../sisyphus-voice)）。

当前运行系统由四个进程组成（端口由 [`scripts/ports.env`](scripts/ports.env) 统一锁定）：

- **Python 媒体平面**（`app/`，端口 `7860`，基于 [Pipecat](https://github.com/pipecat-ai/pipecat)）：承载浏览器 WebRTC（`/api/offer`）与 ESP32 硬件 WebSocket（`/ws/device`）、Silero VAD、按键/自动门控、语义缓冲与 `/debug` 观测面板。刻意**不**包含任何业务 LLM（见 `tests/realtime/test_media_pipeline.py`），即使 sidecar 断连也能维持 STT/TTS。
- **TypeScript `agent-runtime` sidecar**（`agent-runtime/`，端口 `7861`）：系统「大脑」，负责 Jev 类型化决策与规则兜底、路由（`ReflexRouter`）、8 个常驻 Pi 角色（`@earendil-works/pi-coding-agent@0.86.0`）、多源 `web_search`、邮件与本机服务工具、Scribe 话题账本与 SQLite（`worker_threads` + FTS5）。
- **Rust `model-gateway`**（`model-gateway/`，端口 `7862`）：高并发低延迟云端 ASR/TTS 网关，负责 HTTP/2 与 MiniMax WebSocket 连接池预热、中文适配度 + EWMA 效率评分排序与 hedged 故障转移。
- **桌面与语音客户端**（`client/` + `client/src-tauri/`，开发端口 `1420`）：面向独立软件形态的 React/Vite + Tauri 壳，承担独立语音交互/调试、Serve 状态管理、供应商配置与硬件终端状态展示。

权威架构与路线图入口：
- 全局架构与边界：[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- 里程碑路线与阻塞项：[`docs/ROADMAP.md`](docs/ROADMAP.md)
- 端口表与进程治理：[`docs/ports.md`](docs/ports.md)

## 当前技术栈

- **LLM**：DeepSeek `deepseek-flash`（全角色默认 `thinkingLevel: "off"`，保证语音响应速度）。
- **固定模式决策**：TypeSafe `jev-latest`（`TYPESAFE_API_KEY`）+ 本地确定性规则兜底（见 [`docs/jev-decision-layer.md`](docs/jev-decision-layer.md)）。
- **云端 ASR / TTS 池**（配置于 `model_providers.json`，优先走 Rust `model-gateway`）：MiniMax（`asr-1.0` / `speech-2.8-hd`）、小米 MiMo、智谱 GLM ASR、AssemblyAI、Cartesia、OpenRouter、局域网 VoxCPM2-CUDA。
- **本地 / 离线引擎**：`ENGINE=offline` 使用 `faster-whisper` + `Piper`；`ENGINE=omlx` 使用 Apple Silicon 本地 oMLX（`http://127.0.0.1:6789/v1`）。
- **硬件协议**：ESP32-S3（`sisyphus-voice`）连接 `ws://<宿主机IP>:7860/ws/device`，传输 `16 kHz PCM16` 单声道二进制帧（`640 B / 20 ms`）与 JSON 控制/字幕事件。

## 安装与配置

需要 Python 3.11+ 与 [uv](https://docs.astral.sh/uv/)、Node.js `>=22.19.0`，以及 Rust 工具链（`cargo`）。

```bash
uv sync
cp .env.example .env
```

按实际启用的供应商填写 `.env`（如 `DEEPSEEK_API_KEY`、`MINIMAX_API_KEY`、`MIMO_API_KEY`、`ZHIPU_API_KEY`、`TYPESAFE_API_KEY`、`BRAVE_SEARCH_API_KEY` 等）。若仅使用 `ENGINE=omlx` 或 `ENGINE=offline`，无需填写云端语音 Key。

## 运行与验证

`scripts/start.sh` 会先清理本仓库旧进程，再依次启动 `sidecar` → `gateway` → `backend` → `frontend`，并在源码变更时自动构建 `agent-runtime/dist/` 与 `model-gateway`：

```bash
scripts/start.sh                 # 一键启动四进程
scripts/start.sh status          # 检查端口归属与源码是否过期 (STALE)
scripts/stop.sh                  # 停止全部四进程
scripts/restart-backend.sh       # 仅重启后端（加 --hard 可强制断开硬件重连）
```

链路自检与冒烟测试：

```bash
uv run python scripts/doctor.py --live       # 检查密钥、端口与供应商连通性
uv run python scripts/voice-smoke.py --suite # WebRTC 全链路语音冒烟测试
uv run python scripts/device-smoke.py        # /ws/device 硬件协议全链路冒烟测试
scripts/query-hci-events.sh --latency        # 基于 SQLite events 表统计每轮延迟
```

全仓库单元测试：

```bash
(cd model-gateway && cargo test)
(cd agent-runtime && npm run build && npm test)
(cd client && npm test -- --run && npm run build)
uv run pytest -q --ignore=tests/performance --ignore=tests/validate
```

## 目录结构

- `app/` — Python/Pipecat 媒体平面（`server.py`、`realtime/`、`providers/`、`provider_pool.py`、`gateway_client.py`、`device_context.py`、`debug_hub.py`、`model_providers.py`、`model_adapters/`）。
- `agent-runtime/` — TypeScript 大脑 sidecar（`src/index.ts`、`decision/`、`roles/`、`tasks/`、`routing/`、`voice/`、`search/`、`tools/`、`scribe/`、`storage/`、`telemetry/`）。
- `model-gateway/` — Rust/Axum 低延迟云端 ASR/TTS 网关（`pool.rs`、`hedge.rs`、`routes.rs`、`providers/`）。
- `client/` — React/Vite 前端与 `src-tauri/` 桌面应用壳。
- `scripts/` — 四进程启停脚本、端口真源（`ports.env`）、冒烟脚本与 HCI 分析脚本。
- `docs/` — 唯一架构文档、路线图看板、双工设计规范、UX 优化方案与性能基线。
- `archives/` — 独立归档目录：Gen-3 虫群演化资产（`archives/swarm-ecology/`）、已退役树莓派脚本（`archives/raspberry-pi/`）与历史文档快照（`archives/docs/`）。

## 当前已知缺口

- 多端会话广播尚未按 `session_id` 隔离（浏览器端与 ESP32 同时在线会收到同一份下行语音/字幕，计划在 Phase 2 解决）。
- `CapabilityGateway.approve()` 前端授权弹窗闭环尚未接线（`docs/ROADMAP.md` 阻塞项 B1）。
- `model-gateway/` 中 `hedge.rs`、`routes.rs`、`config.rs` 与 `providers/` 尚缺完整的单测与集成测试（计划在 Phase 1 补齐）。
- 真人麦克风全双工对话与 ESP32 实体硬件长期稳定性的正式 HCI 验收记录尚待补充至 `docs/hci-observations.md`。
