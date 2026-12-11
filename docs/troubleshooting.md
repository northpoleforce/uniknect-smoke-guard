# 真机排障手册与工程避坑记录

这部分汇总了在 STM32 NUCLEO-F413ZH + QADP-EC200UCNAA-Arduino 实机上亲手踩过、验证并修干净的 6 个典型问题，以及日常刷机和联调的速查表。

## 一、实机开发踩过的 6 个硬核坑

### 1. 合成 2.8 秒 WAV 时在 STM32 上触发 MemoryError

症状：电脑端 8 项单元测试不到 3 秒全绿，刷到真机跑一键演练合成 2.8 秒测试音频时抛出 `MemoryError: memory allocation failed, allocating 44800 bytes`。

原因：STM32F413 虽然还有 85 到 116 KB 空闲堆内存，但经过网络和音频模块初始化后已经碎片化，无法一次性分出 44.8 KB 的连续 `bytearray`。

解决：在 `sg_dsp.py` 中新增 400 字节分块流式写盘函数 `generate_synthetic_wav_file()`，写完后交由 `analyze_wav_stream()` 逐帧读取分析，峰值内存压到 6 KB 以内。

### 2. 未插 TF 卡时写 `SD:` 直接报 EIO 或 `-3`

症状：调用 `File.statvfs("SD")` 抛 `[Errno 5] EIO`，调用 `Audio.record_start("SD:sg_listen.wav")` 抛 `Record start failed: -3`。

原因：载板 `SD1` 卡槽未插 MicroSD 卡。而 EC200U 模组内部 `UFS` 出厂有约 570 KB 可用空间。

解决：`sg_storage.py` 开机自动先测 `SD`，不可用或空间不足 180 KB 时自动切换到无前缀的 `UFS`，并且循环录音原地覆写同一个文件名 `sg_listen.wav`。

### 3. Goertzel 128 点窗在 3,050 Hz 中点存在检测盲区

症状：实测偏频到 3,050 Hz 或 3,150 Hz 的蜂鸣器时，3,000 / 3,100 / 3,200 Hz 三个频点读数同时掉得很低。

原因：8 kHz 采样下 128 点窗的频点间隔是 62.5 Hz，中点偏移 50 Hz 相当于 0.8 bin，矩形窗 `sinc(0.8)^2` 衰减到 5.5%。

解决：改为 80 采样窗（频点间隔 100 Hz）并计算相邻两目标频点能量之和 `max(r3000 + r3100, r3100 + r3200)`，中点处双侧能量之和达 81%，2,950 到 3,250 Hz 全频段无盲区。

### 4. TTS 打断后立刻 `record_start()` 返回 `-3`

症状：设备正在播报开机或安抚语音时，云端下发 `listen_now`，调用 `tts_stop()` 后紧接着调 `record_start()` 偶发报错 `-3`。

原因：EC200U 音频协处理器停止播音并释放编解码通道需要约 100 到 150 ms，立即抢占录音会冲突。

解决：在 `sg_audio.py` 的 `stop_all_audio()` 中判断此前若处于忙态，统一等待 150 ms 再切回 `MODE_IDLE`。

### 5. `net.get_signal()` 接口名差异与 `quectel.SMS` 缺失

症状：板载 `1.27.0-preview` 固件上 `rsrp` 和 `sinr` 显示为空，导入 `from quectel import SMS` 失败。

原因：该版本固件提供的信号查询接口是 `net.get_signal()`（返回 `(rsrp, sinr_raw)`），且未编译 `SMS` 模块。

解决：`sg_comms.py` 优先调用 `net.get_signal()` 并做 SINR 换算，动态探测 `quectel.SMS`，缺失时无缝切换为 MQTT 短信镜像上报，升级新版固件并插 USIM 卡后无需改代码即可自动启用真短信。

### 6. 服务端用设备时间戳当 `last_seen` 导致误显示离线

症状：真机刚连上 4G 上报完心跳，网页上却显示「设备离线」。

原因：STM32 刚上电时 RTC 尚未校时或与服务端存在时钟偏差，后端直接拿载荷里的 `ts` 写入 `last_seen`，导致 `time.time() - last_seen > 120s`。

解决：`smoke_guard_engine.py` 统一改用服务端收到报文的本机时间 `time.time()` 记录 `last_seen`。

## 二、常见故障快速排查表

| 现象 | 常见原因 | 排查与处理办法 |
| :--- | :--- | :--- |
| 刷机提示串口被占用或读写中断 | Linux `ModemManager` 探测端口，或本机另有串口工具打开 `/dev/ttyACM0` | 运行 `fuser -v /dev/ttyACM0` 检查占用进程，关掉冲突工具后重试 |
| 刷完修改的模块，未重启跑自检报 `AttributeError` | 同一次 REPL 会话里 `sys.modules` 缓存了旧模块 | 使用 `tools/deploy_smoke_guard.py`（已自动清理 `sg_*` 缓存）或发 `Ctrl-D` 软重启 |
| `I2C` 扫描不到 `0x19` 或 `0x38` | 扩展板拨码 `S502` 拨在了 `MODEM` 侧 | 断电把 `S502` 拨回 `MCU`（ARDU）侧 |
| 4G 发射或大音量放音时开发板突然重启 | ST-LINK USB 供电被 `U4` 限流在 500 mA | 经扩展板 `J201` 或 `J403` 接入 5V/2A 独立电源，确认 `S201` 在 `DC USB` 侧 |
| 拨打紧急电话或发短信返回失败 | `S501` 仍在 `ESIM`（纯数据物联网卡）或手机卡未开 VoLTE | 断电插开通语音短信的 Nano SIM，把 `S501` 拨到 `USIM` 后重新上电 |
| 电脑播 3.1 kHz 测试音时板子没触发 | 扬声器音量偏小、距离过远或正好错开周期监听窗 | 将扬声器放到离 `MIC1` 15 到 30 厘米内、适当调大音量，或在网页把 `min_rms` 调低到 150 |
| 误按配置或脚本卡死无法进 REPL | 业务主循环占用串口 | 按住底板蓝色用户键 `SW (PC13)` 再按黑色复位键 `RESET`，`boot.py` 会自动进入 `SAFE_MODE` 跳过 `main.py` |
