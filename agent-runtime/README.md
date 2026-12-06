# agent-runtime —— Sisyphus 语音智能体的「大脑」

`agent-runtime` 是 Sisyphus 的 TypeScript sidecar 进程（`127.0.0.1:7861/events`）：负责语音指令路由、Jev 类型化决策与应答门、8 个常驻 Pi 角色执行（`@earendil-works/pi-coding-agent@0.86.0`）、多源检索与工具调用、Scribe 会话话题整理、SQLite 持久化以及面向语音的事件旁白。Python 媒体平面（`app/`）刻意不包含任何业务 LLM。

全局四进程拓扑与里程碑进度见 [`../docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md) 与 [`../docs/ROADMAP.md`](../docs/ROADMAP.md)。

## 核心模块与运行链路

```text
agent-runtime/src/
├── config.ts          # 环境变量 -> 不可变 AgentRuntimeConfig（统一配置边界）
├── index.ts           # 组合根：createAgentRuntime()
├── protocol/          # RealtimeEvent 线协议、序号分配与 JsonlDecoder
├── transport/         # RuntimeWebSocketServer（127.0.0.1:7861）+ 有界出站优先队列
├── decision/          # JevClient（TypeSafe）+ DecisionEngine（off/shadow/live）+ TurnDecider
├── routing/           # ReflexRouter / InterruptionRouter / StressJudge（纯同步，p95 < 2ms）
├── roles/             # 8 个常驻角色清单（manifests.ts）、PiRoleSessionManager、PiEventAdapter
├── tasks/             # TaskNest（内存 Map + SQLite）、TaskExecutor 执行闭环、TaskAssimilation
├── voice/             # TrafficCommander（进度节流）、AckGate、VoiceHerald（内容安全关卡）
├── search/            # DeepSeek / Brave / Tavily / GLM MCP 多源搜索路由与融合
├── tools/             # code / web / device / mail 工具面与 CapabilityGateway + DiplomacyOfficer
├── scribe/            # TranscriptBoard + Scribe 定期话题切分整理
├── hub/               # InfoHub（Scribe 与 TaskExecutor 之间的共享状态板）
├── memory/            # MemoryCurator（SQLite FTS5 长期记忆准入）
├── storage/           # worker_threads 中的 better-sqlite3（events/tasks/memories_fts/runtime_metrics）
├── telemetry/         # RuntimeMetrics 与 turn.trace
└── net/               # Keep-alive HTTP 辅助
```

### 常驻角色矩阵（8 个角色，全员 `thinkingLevel: "off"`）

定义见 `src/roles/manifests.ts`，提示词在 `resources/roles/*.md`。默认全部通过 `AGENT_RUNTIME_MODEL_*` 指向 `deepseek:deepseek-flash`：

| 角色 id | 职责 | 核心工具 | modelClass |
|---|---|---|---|
| `general` | 默认对话与通用问答/委派 | `read`, `web_search`, `web_fetch` | `balanced` |
| `web` | 实时公网信息检索与页面抓取 | `web_search`, `web_fetch` | `balanced` |
| `device` | 查看与重启本机 Sisyphus 服务 | `device_status`, `service_action` | `fast` |
| `mail` | 邮箱检索、阅读、发送/回复/转发/归档 | `mail_search`, `mail_read`, `mail_send`, `mail_reply`, `mail_forward`, `mail_trash`, `mail_download` | `balanced` |
| `code` | 代码与终端只读/读写任务（暂无中文口语路由入口） | `read`, `bash`, `edit`, `write`, `grep`, `find`, `ls` | `deep` |
| `inspector` | 只读核验（内部角色） | `read`, `grep`, `find`, `ls` | `balanced` |
| `memory` | 长期记忆准入判定（内部角色） | 无 | `fast` |
| `scribe` | 定期汇总会话话题账本（内部角色） | 无 | `fast` |

## 语音链路与执行闭环

1. `app/` 通过本地 WebSocket 发来 `voice.transcript.final`。
2. `TaskExecutor`（`src/tasks/task-executor.ts`）协调 `TurnDecider`（Jev + `ReflexRouter`）做打断/取消/纠偏/路由与应答门（D6）判断。
3. 创建 `TaskNest` 记录并通过 `PiRoleSessionManager` 调用对应角色的 `createAgentSession()`，默认启用全部工具并通过 `CapabilityGateway` 拦截高危操作。
4. `PiEventAdapter` 将流式 token 聚合成完整句（从不逐 token 跨进程），经 `VoiceHerald` 内容安全过滤后发出 `voice.speech.enqueue`。
5. 任务进入终态后触发 `createTaskAssimilationHook()`：经 `MemoryCurator` 写入 FTS5 长期记忆，记录 `role_fitness` 并在需要时通过可选 `onOutcome` 钩子扩展。

## 与归档「虫群演化」层的边界

第 3 代虫群演化模块（`Queen`、`PopulationRegistry`、`GeneBank`、`PheromoneMap`、`RoleIncubator`、`RoleExperienceTracker`、`ApiBudgetLedger`、`ProviderRouter`、`RpcChamber`、`Inspector`）已完整归档至 [`../archives/swarm-ecology/`](../archives/swarm-ecology/README.md)，不再在 `createAgentRuntime()` 启动时常驻初始化。未来重新接入的扩展点保留在 `TaskAssimilationOptions.onOutcome` 与 SQLite schema 中。

## 构建与测试

```bash
npm run build   # tsc -p tsconfig.json
npm run check   # tsc -p tsconfig.json --noEmit
npm test        # vitest run
```

## 当前已知缺口

- `CapabilityGateway.approve()` 尚未与浏览器/桌面端确认事件接通（`docs/ROADMAP.md` 阻塞项 B1）。
- 多客户端接入（桌面端 + ESP32）尚未按 `session_id` 隔离事件路由（计划 Phase 2）。
- 邮件之外的通用设备控制器（`DeviceStatusProvider` / `ServiceController`）仍面向本机 Sisyphus 服务占位，未扩展到外部系统。
- 双工架构 S2–S5（计时官 Ticker、回合判定 D1、插话分类 D2、对话与执行解耦）待按 [`../docs/spec/duplex-voice-architecture.md`](../docs/spec/duplex-voice-architecture.md) 推进。
