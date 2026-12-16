# sisyphus 本地降噪方案

状态：已实现（主机侧 SpeexDSP 16 kHz / 10 ms，默认打开 `DENOISE_ENABLED=true`）。

日期：2026-12-16

## 1. 要解决什么

`sisyphus` 需要一层本地降噪。不能依赖 Krisp Voice Isolation 这类云端服务：那是按音频时长计费的 SaaS，服务在美国区，音频要离开本机。

硬约束：加上降噪之后，不能让时延明显变大。降噪必须跟得上实时音频，不能为了效果去攒很多帧，也不能把 16 kHz 的音频先升到 48 kHz 再降回来。

本文只定方案和验收标准，不改代码。

## 2. 现状

核对对象：

- `sisyphus`：`/data/git_repository/sisyphus`，分支 `refactor/v2-marcus-core`
- `sisyphus-voice`：`/data/git_repository/sisyphus-voice`，分支 `feat/v1-milestone`

结论：主机侧目前没有降噪，也没有人声分离。

- 浏览器走 `SmallWebRTCTransport`，ESP32 走 `PacedDeviceWebsocketTransport`（`/ws/device`）。两条链路最后都进入 `build_transport_media_pipeline`。
- 输入采样率是 16 kHz、单声道、PCM16。ESP32 每帧 20 ms，也就是 320 个采样、640 字节。
- 自动模式下，音频随后进入 `VADProcessor`（Silero VAD）和 `VadTurnFramesProcessor`。按键说话模式下，进入 `MicGateProcessor`。
- 项目依赖的 Pipecat 1.4.0 自带 `pipecat/audio/filters/rnnoise_filter.py`，但当前虚拟环境没有安装 `pyrnnoise`。传输参数里也没有设置 `audio_in_filter`。
- Pipecat 的输入传输在 `BaseInputTransport` 里支持 `audio_in_filter`：音频帧在进入后续处理器之前，会先经过这个过滤器。这是合适的插入点，浏览器和设备两条链路都能覆盖。
- `sisyphus-voice` 上传的是原始 PCM。`main.c` 在 `voice_vad_process_frame` 之后，把原来的 `pcm_frame` 发出去。`voice_vad.h` 的注释写了 denoised audio，但 `voice_vad.c` 实际做的是 WebRTC VAD 加近场信噪比判断，没有把降噪后的音频写回上传帧。固件不适合承担这次的降噪。

已有时延预算，来自 `docs/performance-baseline.md`：

- VAD 检测到开口，到本地取消 TTS：p95 < 150 ms
- 用户开始说话，到感觉播放停住：p95 < 250 ms
- Python 事件循环延迟：p95 < 20 ms

降噪加进去之后，这两条打断预算仍然必须满足。

## 3. 降噪放在哪里

放在 `sisyphus` 主机的输入侧，而且要在 VAD、麦克风门控和 STT 之前。

原因：

- 主机是 Apple M4，跑一个轻量降噪的计算量很小。
- ESP32-S3 现在上传原始音频，改固件会把同一件事做两遍，也增加端侧负担。
- 放在 VAD 之前，自动模式下的开口判断和打断，看到的是降噪后的音频，环境噪声误触发才有机会下降。

不要放在 STT 之后，也不要只处理浏览器或只处理 ESP32。

插入方式：给两条传输的参数设置同一个 `audio_in_filter`。

- `build_media_pipeline` 里的 `SmallWebRTCTransport`
- `build_device_websocket_pipeline` 里的 `PacedDeviceWebsocketTransport`

过滤器实现项目自己的 `BaseAudioFilter`，不要改 Pipecat 源码。

默认打开（`DENOISE_ENABLED=true`，环境变量未设置或为空时同样开启）。显式设置 `DENOISE_ENABLED=false`（或 `0`/`no`/`off`）时关闭；关闭时必须原样返回输入音频，路径与未启用降噪时完全一样。

## 4. 算法选择

首选：能直接处理 16 kHz、按 10 ms 帧工作的传统降噪，优先 WebRTC Noise Suppression。

备选：SpeexDSP 的预处理器降噪。注意，本机 Homebrew 装的是 Speex 1.2.1 编解码库，不是 SpeexDSP。实现前要确认 SpeexDSP 是否可用，不要把两者当成同一个库。

不作为默认方案：Pipecat 自带的 `RNNoiseFilter`。

原因：

- RNNoise 固定在 48 kHz 工作。当前链路是 16 kHz，这个过滤器会先升采样、处理完再降采样。
- 它内部按 480 个 48 kHz 采样（10 ms）攒帧。攒不够时 `filter()` 返回空字节。这会改变帧的到达节奏。
- `pyrnnoise` 现在没有安装。

如果以后要对比 RNNoise，只能作为离线对照，并且必须单独测量它引入的缓冲，不能直接挂到线上默认路径。

也不要用这些：

- Krisp 云端 API
- 需要向前看很多帧的离线降噪
- DeepFilterNet 这类更大的模型，除非实测证明单帧处理远低于预算，而且没有额外前瞻。第一版不要上。

普通降噪去掉的是风扇、电流声、稳态背景噪声。旁边有人说话时，人声通常还会留下。这一点不要在实现里假装已经解决。人声分离不是本方案的目标。

## 5. 时延约束

新增的算法时延目标是不超过 10 ms，也就是一个 10 ms 帧。上限 20 ms。超过 20 ms 就不能合入。

具体规则：

1. 输入保持 16 kHz。禁止为了降噪做 16 kHz 与 48 kHz 之间的来回重采样。
2. 按 10 ms 处理。16 kHz、PCM16 的 10 ms 是 160 个采样、320 字节。设备送来的 20 ms 帧拆成两个 10 ms 帧处理，处理完再拼回，不要等更多帧。
3. 不允许为了“更干净”增加前瞻帧。
4. 过滤器不得返回空字节来表示“还在缓冲”。如果当前实现必须攒帧，就先把已处理的部分和尚未处理的部分按原顺序输出，保证每个输入帧都有对应输出，长度一致。
5. 单次处理 20 ms 音频的耗时，在这台 M4 上 p95 应小于 2 ms。这是处理耗时，不是算法时延。两者都要测。
6. 降噪失败、库加载失败或单帧超时，直接放行原始音频，并打一条日志。不能卡住音频链路。
7. 每个会话自己的降噪状态，不能跨会话共用一个有状态的处理器。

## 6. 建议实现方案

建议只改 `sisyphus`，不改 `sisyphus-voice` 固件。

建议改动：

1. 新增一个本地降噪过滤器，实现 Pipecat 的 `BaseAudioFilter`。
2. 在浏览器 WebRTC 和 `/ws/device` 两条输入传输上接入它。
3. 增加配置开关 `DENOISE_ENABLED`，默认打开（未设置或为空时生效，显式 `false`/`0`/`no`/`off` 关闭）。
4. 增加测试：
   - 关闭时，输出字节与输入完全一致。
   - 打开时，输出长度与输入一致，采样率仍是 16 kHz。
   - 20 ms 输入不会被吞掉，也不会被拆成空帧。
   - 处理失败时回退为原始音频。
   - 记录每帧处理耗时，并给出打开前后的额外延迟。

实现时先确认所选库能在 16 kHz 下工作。如果 WebRTC Noise Suppression 的可用封装会强制 48 kHz，就不要用那个封装，改用能直接吃 16 kHz 的实现，或者改用 SpeexDSP。不要为了迁就库而加重采样。

## 7. 验收

必须同时满足：

- 默认打开（`DENOISE_ENABLED=true`）；显式关闭时（`DENOISE_ENABLED=false`）行为与未接入降噪时一致。
- 打开后，输入仍是 16 kHz，没有 48 kHz 往返重采样。
- 额外算法时延不超过 10 ms，任何情况下不超过 20 ms。
- 20 ms 音频的处理耗时 p95 小于 2 ms。
- 原有打断预算仍然成立：VAD 开口到本地取消 TTS 的 p95 < 150 ms，用户开口到感觉播放停止的 p95 < 250 ms。
- 用一段带稳态噪声的中文录音，对比打开前后的识别结果。效果变差、或者把人声明显削掉，就不能作为默认打开。
- 文档里写明：这层降噪不负责去掉旁边的人声。

没有测到的数字不要写成已经达到。

## 8. 不做的事

- 不接入 Krisp 或其他云端降噪。
- 不在 ESP32 上做这次的降噪。
- 不把 Pipecat 自带的 RNNoise 过滤器直接设为默认。
- 不在没有时延数据的情况下打开默认开关。
