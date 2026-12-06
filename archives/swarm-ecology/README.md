# Swarm Ecology Archive（虫群演化模块归档）

本目录保留 `agent-runtime` 第三代“去中心化虫群演化（Swarm Evolution）”核心实验资产及其完整单元测试，作为未来重要演进方向的独立源码归档。

## 归档模块清单

- **`src/ecology/` & `test/ecology/`**
  - `queen.ts`：虫群资源倾斜、唤醒/合并（merge/wake）协调核心
  - `population.ts`：种群登记与隔离上限（`isolationCap`）管理
  - `gene-bank.ts`：角色基因组（`RoleGenome`）与生命周期状态校验
  - `pheromone-map.ts`：按 `(taskFeature, roleId, deviceId, networkId)` 路径强化的信息素权重图
  - `role-incubator.ts`：基于新颖度/需求孵化试用角色的孵化器
  - `role-experience.ts`：角色跨任务经验累计与晋升/休眠生命周期评估
  - `prosperity.ts`：种群繁荣度指标聚合
- **`src/economy/` & `test/economy/`**
  - `api-budget.ts`：日额度账本与语音安全预留（`voiceReserveUsd`）
  - `subscription-quota.ts`：订阅周期配额窗口追踪
  - `provider-router.ts`：按预算与健康度选择模型供应商
- **`src/isolation/` & `test/isolation/`**
  - `rpc-chamber.ts`：面向试用/隔离角色的 `pi --mode rpc` 沙箱子进程容器（通用流式协议工具 `jsonl-decoder.ts` 已提取至 `agent-runtime/src/protocol/jsonl-decoder.ts` 持续使用）
- **`src/inspection/` & `test/inspection/`**
  - `inspector.ts`：独立结果核查与证据验证器

## 为什么在 v2.0 阶段从主运行路径解耦？

在 `refactor/v2-marcus-core` 阶段，为了集中精力打通 **双工 Voice Harness（S1–S5）** 与 **ESP32-S3 实体硬件（`sisyphus-voice`）** 的真实闭环并收集真实 HCI 数据，我们在主进程启动根中解除了对上述空转模块的初始化依赖，消除闲置开销与心智负担，同时保留完整代码与测试以便后续按真实数据重新激活。

## 未来重新接入的接口缝（Re-integration Seams）

1. **任务同化扩展点**：`agent-runtime/src/tasks/task-assimilation.ts` 中的 `TaskAssimilationOptions.onOutcome(task)` 钩子保留了 `{ roleStatus, pheromone }` 返回结构，可直接将 `GeneBank`、`RoleExperienceTracker` 与 `PheromoneMap` 重新注入 `task.assimilate` 持久化流程（SQLite schema 与 `db-worker` 已原生保留 `roles`、`role_fitness`、`pheromones` 表）。
2. **运行时组合根**：在 `agent-runtime/src/index.ts` 的 `createAgentRuntime()` 中按需恢复挂载 `Queen`、`PopulationRegistry`、`ApiBudgetLedger` 与 `RpcChamber` 即可（注意接入时需将 `RpcChamber` 的 `jsonl-decoder.js` 引用更新为 `protocol/jsonl-decoder.js` 并同步接入 `resolveRoleModel()`）。
