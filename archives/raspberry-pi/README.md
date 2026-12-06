# Raspberry Pi Kiosk Archive

此目录保留早期树莓派 4B + 3.5 寸竖屏 Kiosk 部署脚本（`install-kiosk.sh`）。

在 v2.0 里程碑切割中，树莓派硬件路线已正式退役：
- **桌面/软件端**收敛为独立的 Sisyphus 桌面客户端（基于 `client/` + `client/src-tauri/`），负责 Serve 控制、配置管理、独立语音交互与调试。
- **物理硬件端**收敛为基于 ESP32 等轻量 MCU 的薄封装终端（见独立仓库 `sisyphus-voice`）。
