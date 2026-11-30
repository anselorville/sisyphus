# 端口表

唯一来源是 `scripts/ports.env`。Python 读它的是 `scripts/ports.py`，shell 读它的是 `scripts/ports.sh`。`tests/test_ports.py` 检查两边解析出的端口一致，也检查各运行时里写死的默认值没有和它脱节。

## sisyphus 的端口

| 服务 | 端口 | 绑定 | 谁连它 | 说明 |
|---|---|---|---|---|
| 后端 backend（HTTP、媒体、`/ws/device`） | **7860** | 所有地址 | 浏览器；sisyphus-voice 硬件（`ws://<宿主机局域网 IP>:7860/ws/device`） | 固件和配网页都按这个端口写的，不要改 |
| sidecar（agent-runtime，Node） | **7861** | 127.0.0.1 | 后端（`AGENT_RUNTIME_URL`） | 原默认 8765 被 second-brain 的 graph viewer 占用，所以挪到这里 |
| 模型网关 model-gateway（Rust） | **7862** | 127.0.0.1 | 后端（`MODEL_GATEWAY_URL`） | 原默认 7870 |
| 前端 frontend（Vite） | **1420** | 本机回环（Vite 只绑 `::1`） | 浏览器（`http://localhost:1420`） | 固定：`client/vite.config.ts` 的 `strictPort` 和 Tauri 的 `devUrl` 都写死了它 |

树莓派 kiosk 不连这台 Mac 的 1420：`scripts/raspberry-pi/install-kiosk.sh` 在 Pi 自己的 `127.0.0.1:1420` 上提供 `client/dist`。

## 不属于 sisyphus 的端口

| 端口 | 归属 | 说明 |
|---|---|---|
| 8765（本机，绑 Tailscale 地址） | second-brain 的 graph viewer：`python -m http.server 8765 --bind 100.64.104.90 --directory ~/.sb-graph-viewer/www`，LaunchAgent `local.sb-graph-viewer`（`KeepAlive`，被杀后会自动拉起） | sisyphus 不用 8765。不要去停它或抢它 |
| 192.168.2.128:8765 | 局域网里另一台机器上的 VoxCPM2-CUDA 服务（`VOXCPM2_CUDA_BASE_URL`） | 远端地址，和本机的 8765 无关 |

## 怎么覆盖

- 优先级：环境变量 > `.env` > `scripts/ports.env`。
- 只有 `WEBRTC_PORT`、`AGENT_RUNTIME_PORT`、`MODEL_GATEWAY_PORT` 能覆盖。`FRONTEND_PORT` 固定为 1420，覆盖它会被忽略。
- 覆盖的是服务自己监听的端口。客户端的地址要一起改：`AGENT_RUNTIME_URL`、`MODEL_GATEWAY_URL` 不会跟着端口走。
- 改默认值时要一起改下面这些地方。`tests/test_ports.py` 会检查它们：
  - `scripts/ports.env`（唯一来源）
  - `agent-runtime/src/config.ts`、`agent-runtime/src/index.ts`、`agent-runtime/src/tools/device-system.ts`
  - `app/config.py`
  - `model-gateway/src/main.rs`
  - `client/src/settings/serverAddress.ts`、`client/vite.config.ts`、`client/src-tauri/tauri.conf.json`
  - `scripts/raspberry-pi/install-kiosk.sh`、`.env.example`

## 谁能被停掉

每个服务的进程身份，由 `scripts/ports.env` 里的 `MARK_*` 加上本仓库路径（末尾带 `/`）共同确定：命令行里必须同时出现这两者。所以 `sisyphus-voice` 不会被当成 `sisyphus`，graph viewer 也永远不会匹配。

- `start.sh`、`stop.sh`、`restart-backend.sh` 只停按这个规则确定的本仓库进程：端口上的监听者，以及同样身份但没绑上端口的残留进程（比如启动到一半卡住的）。
- 端口上的其他进程只报告，不动。
- 例外：前端端口 1420 固定，`start.sh` 会回收任何 vite 进程（历史行为，见 `scripts/start.sh` 头部注释）。

## 命令

```bash
scripts/start.sh             # 先停本仓库的旧进程，再按顺序启动 sidecar → 网关 → 后端 → 前端
scripts/start.sh stop        # 只停，不启动（scripts/stop.sh 做的是同一件事）
scripts/restart-backend.sh   # 只重启后端（设备管家的 service_action 也调用它）
scripts/start.sh status      # 每个服务的端口、状态、PID、启动时间、连接情况
scripts/start.sh status --json
python3 scripts/ports.py     # 打印当前生效的端口
```

`status` 的状态：

- `running`：本仓库的进程在它的端口上。
- `stopped`：端口上没有进程。
- `FOREIGN`：端口被别的进程占着，没动它。
- `WRONG PORT`：本仓库的进程还在旧端口上（端口迁移之前启动的）。`scripts/start.sh` 重启它就会迁到正确端口。

另外，对 sidecar、网关、后端，如果进程启动之后它跑的源码又改过，会多打一行 `STALE`。旧进程还在响应请求，改动不会生效，需要重启。`STALE` 不是状态，只是一行提示。

`status` 只在四个服务都是 `running` 时退出码为 0。

日志：`/tmp/sisyphus-{sidecar,gateway,backend,frontend}.log`。

## 测试

```bash
uv run pytest -q tests/test_ports.py
```

覆盖：端口数字、覆盖规则、shell 与 Python 的一致性、进程身份、`status` 的状态判定、各运行时默认值、旧端口（7870、回环上的 8765）是否还残留在代码里。
