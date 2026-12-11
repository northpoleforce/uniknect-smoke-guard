# 更新日志

本文件按时间倒序记录 UniKnect SmokeGuard 的功能演进与实机修复。格式参考 Keep a Changelog，版本号遵循语义化版本规范。

## [1.1.0] - 2026-12-11

### 安全与部署加固

- `server/smoke_guard_server.py` 补齐安全响应头、`OPTIONS` 405、`Content-Type: application/json`、请求体大小上限与 `Content-Length` 异常处理；`scripts/smoke_guard.sh` 默认监听改为 `127.0.0.1`。
- `web/smoke_guard.html` 修正请求头合并顺序并对事件展示字段统一转义。
- `scripts/deploy_smoke_guard_cloud.sh` 改为强制显式指定 `extra-broker`（`host:port` 或 `none`），共存代理片段拒绝非 HTTPS 请求；文档同步补充安全风险边界。
- 新增 `tests/test_cloud_deploy_safety.py` 与 `tests/test_http_security.py`，并全量接入 `tools/verify_smoke_guard.py` 与 CI。

## [1.0.0] - 2026-12-11

### 新增

- 设备端 10 模块 MicroPython 固件（`micropython/smoke_guard/`）：支持板载 MIC1 8 kHz 周期录音、STM32 流式 6 频点 Goertzel 与 ISO 8201 T-3 脉冲识别、AHT20 温升基线、GL5528 火光闪烁采样与 LIS2DH12 倾角防呆。
- NFPA 72 520.000 Hz 低频方波 T-3 音频流式生成器（`sg_520hz.wav`，64,044 字节）与 EC200U 单工音频互斥调度器，报警时在 520 Hz 低频方波和适老化慢速中文逃生指引（36 字 / 110 字节自动分句）之间交替循环。
- 脱离断电宽带的 4G 蜂窝告警通道：双 Broker MQTT、960 字节分块流式 WAV 录音证据上传、VoLTE 顺位呼出、家属回拨响铃 2 声自动接通免提对讲，以及 `SMS` 模块动态探测与云端镜像。
- 零第三方依赖 Python 标准库后端（`server/`）：SQLite WAL 幂等去重、MQTT 音频分块重组、服务端 20 频点高分辨率复核、HTTP Range 206 音频流、三段参考音频生成与 7 场景交互演练导演台。
- 微软 Fluent 2 温暖明亮浅色风格单文件 Web 看板（`web/smoke_guard.html`）：含 3.1 kHz 到 520 Hz 降频通道可视化、老年性耳聋听阈衰减曲线、桌面 Web Audio 3.1 kHz 触发发声器与现场录音回听。
- 宿主机工具链与测试套件（`tools/`、`scripts/`、`tests/`）：Raw-Paste 压缩烧录与增量更新、SHA-256 校验、真机自检、8 项自动化测试、参数化 Linux VPS HTTPS 部署脚本与 GitHub Actions CI。

### 修复（来自真机实测）

- 将演练测试音频合成从整段 44.8 KB 内存分配改为 400 字节分块流式写盘（`generate_synthetic_wav_file()`），消除 STM32F413 堆碎片导致的 `MemoryError`。
- 无 TF 卡插入时自动从 `SD:` 降级到 EC200U 内部 `UFS`，避免 `Audio.record_start("SD:...")` 返回 `-3`。
- Goertzel 帧窗由 128 点调整为 80 点并采用相邻目标频点融合，填平 3,050 Hz 与 3,150 Hz 处的中点衰减盲区。
- 在 `stop_all_audio()` 忙态打断后增加 150 ms 释放间隔，防止 `tts_stop()` 后紧接 `record_start()` 触发底层冲突。
- 适配实机固件 `net.get_signal()` 信号读取接口；服务端 `last_seen` 改用收到报文的本机时钟，避免设备 RTC 偏差导致误显示离线。
