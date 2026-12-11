# 老年听损友好 4G 非侵入烟感降频守夜人（UniKnect SmokeGuard）

> **安全风险：**本项目是消防提示原型，不能替代合规火灾报警系统或报警电话。HTTP API 没有内建身份认证；默认公共 MQTT 使用明文连接，云部署示例还允许匿名接入，录音和告警可能被读取或伪造。请勿公开真实录音；部署前须自行配置访问控制、MQTT 认证、主题权限和加密通道。

很多老旧小区独居老人家里只装着一枚独立的吸顶烟感报警器。传统烟感按 ISO 8201 Temporal-3 节拍发出 3.1 kHz 左右的高频尖锐蜂鸣，而 65 岁以上老人往往最先丧失高频听力，夜里睡沉又摘下了助听器，高频声音穿墙衰减也快。根据 NFPA 72（第 18.4.6 节）以及消防研究基金会（FPRF）委托 Dorothy Bruck 与 Ian Thomas 做的睡眠唤醒实验，在 75 dBA 枕边声压下，传统 3,100 Hz 纯音在 30 秒内只能叫醒 56% 的轻中度听损成人；换成基频 520 Hz 的低频方波 T-3 信号后，30 秒唤醒率升到 92%，180 秒达到 100%，唤醒有效率高出 4 到 12 倍。

本项目基于移远 UniKnect Gen1 Pro 开发套件（STM32 NUCLEO-F413ZH + QADP-EC200UCNAA-Arduino）做成一台床头守夜终端，不用拆改既有消防烟感，也不用依赖火灾跳闸后会断电的家庭宽带。设备通过板载麦克风 MIC1 周期采集 8 kHz 音频，在 STM32 上运行轻量多频点 Goertzel 算法识别 3.0 到 3.2 kHz T-3 脉冲，叠加 AHT20 温升和 GL5528 火光闪烁防误报；一旦确认火情，本地立刻用 8 欧扬声器播放 520 Hz 低频方波唤醒音并交替播报慢速中文逃生指引，同时经 4G 蜂窝网络顺位拨打家属电话、支持家属回拨 2 声自动免提听现场，并把录下的 2.8 秒现场 WAV 证据分块传到云端供网页回听。

> 免责声明：本仓库全部硬件脚本与软件服务均为概念验证原型（PoC），未经过消防产品认证或医疗器械认证，不能替代合标火灾自动报警系统及 119 报警电话。

## 主要功能

设备端采用 10 个 MicroPython 模块协同工作，后端完全使用 Python 3 标准库加 SQLite WAL，前端为无外部依赖的单文件 HTML 看板。

1. 非侵入 3.1 kHz T-3 声学检测：EC200U 以 8,000 Hz / 16-bit 录制单声道 PCM WAV（奈奎斯特上限 4,000 Hz），STM32 按 50 ms 帧、80 采样窗流式计算 6 个频点（520、1000、2000、3000、3100、3200 Hz）的 Goertzel 能量。相邻目标频点融合后在 2,950 到 3,250 Hz 内没有检测盲区，同时按窄带集中度与带外信噪比滤掉厨房炒菜、电视人声和自身 520 Hz 放音。
2. 多传感器融合防误报：AHT20-F 持续维护 60 秒室温滚动基线，识别异常温升（默认相对基线升高 2.0 °C）或高温（46 °C）；GL5528 光敏电阻以突发采样捕捉暗室火光闪烁（Vpp >= 0.22 V）；LIS2DH12TR 监测设备是否滑落床底或偏离安装姿态。单次疑似脉冲会自动进入二次复核窗，声学与温升或火光并发则立刻提权为极危火情。
3. NFPA 72 520 Hz 低频方波合成与逃生指引：利用 8,000 Hz 下每 200 点等于 13 个 520 Hz 完整周期的整除关系，开机按 400 字节小块写入零相位漂移的 4.0 秒 T-3 方波音频（64,044 字节）至 SD 卡或内部 UFS 持久化复用。触发报警后，状态机在 520 Hz 方波和慢速中文逃生 TTS（按 36 字 / 110 字节自动分句）之间交替循环，同步联动红灯爆闪、外接枕下震动引脚 `PE13` 及夜间应急照明引脚 `PC3`。
4. 脱离断电宽带 4G 直报与录音证据上传：在 4G MQTT 通道上以 960 字节原始分块（Base64 后控制在单 MTU 以内）流式上传现场 2.8 秒 WAV 录音，全程占用 STM32 内存不足 6 KB。云端收齐后字节级还原 `.wav` 文件并做 20 频点独立复核。插上开通语音和短信业务的 USIM 卡（`S501` 拨至 `USIM`）后，支持多联系人顺位 VoLTE 呼出和家属回拨响铃 2 声自动接通免提对讲。
5. 温暖浅色微软 Fluent 2 Web 守护台：单文件前端 `web/smoke_guard.html` 采用暖米白亚麻画布与微软 Fluent 2 左侧 3 px 导航条，包含守夜总览、3.1 kHz 到 520 Hz 实时通道图、老年性耳聋听力衰减曲线、桌面 3.1 kHz Web Audio 触发发声器（不用买实体烟感也能靠近 MIC1 触发真机）、现场 WAV 在线回听和 7 场景演练导演台。

## 三种运行方式

| 运行方式 | 适用情况 | 需要准备 |
| :--- | :--- | :--- |
| 本地零硬件体验 | 第一次拉取代码、体验看板、听 3.1 kHz 与 520 Hz 对比 | 一台装有 Python 3.8+ 的电脑 |
| 本地开发板实机联调 | 刷入真机测试 MIC1 录音、Goertzel、520 Hz 播放与 4G 上云 | UniKnect Gen1 Pro 套件、5V/2A 供电、Micro-USB 线、8 欧喇叭 |
| 自建 Linux 云主机长期守护 | 异地子女手机浏览器 HTTPS 随时查看与回听卧室现场录音 | 一台公网 Linux VPS（开放 80、443、1883 端口） |

## 快速开始

### 1. 零硬件本地启动守护台

后端只依赖 Python 标准库，克隆仓库后可以直接拉起带演示数据和参考音频的看板：

```bash
git clone https://github.com/northpoleforce/uniknect-smoke-guard.git
cd uniknect-smoke-guard
./scripts/smoke_guard.sh start --no-mqtt
```

浏览器打开 `http://127.0.0.1:8094/` 即可查看演示设备 `demo_elder_room_01`，体验 3.1 kHz 与 520 Hz 音频对比、上传本地 `.wav` 跑 Goertzel 复核，以及在「告警与家属来电」页运行 7 个交互演练场景。

如果希望不接物理开发板也走完真实 MQTT 分块上传，先不加 `--no-mqtt` 启动后端（默认连公共测试 Broker `broker.emqx.io`，也可加 `--broker 127.0.0.1` 连本机 Mosquitto），另开终端运行复用真实固件状态机的仿真器：

```bash
./scripts/smoke_guard.sh sim --device-id smoke_guard_sim_01
```

### 2. 烧录到真实开发板

先安装宿主机刷机与单元测试依赖：

```bash
pip install -r requirements.txt
```

刷机前检查载板设置：`S201` 拨到 `DC USB`，`S502` 拨到 `MCU`，`J101` 拧好 4G 天线，`J402` 插好 8 欧扬声器。建议先在 `micropython/smoke_guard/sg_config.py` 中把 `device_id` 改成你自己的编号（默认走公共测试 Broker `broker.emqx.io`，自建服务器则改成你的公网 IP 或域名）。

用 Micro-USB 线连接 NUCLEO 底板 `CN1`，执行一键压缩烧录、SHA-256 校验与真机硬件自检：

```bash
./scripts/smoke_guard.sh flash --port /dev/ttyACM0
```

烧录完成后开发板会自动软重启上线。没有实体烟感器时，可以打开网页的「录音取证与频谱对比」页，把电脑或手机扬声器靠近板载 `MIC1`，点击「桌面循环播放 3.1kHz 触发实机」，观察开发板自动捕获并输出 520 Hz 唤醒音与中文逃生指引。

### 3. 运行本地全量校验

每次改动固件、服务端或前端后，运行一键校验脚本（包含 Python 静态编译、前端 JS `node --check` 与 8 项自动化测试）：

```bash
./scripts/smoke_guard.sh verify
```

## 目录结构

```text
uniknect-smoke-guard/
├── micropython/smoke_guard/        # STM32 + EC200U 设备端固件（10 个模块）
│   ├── boot.py                     # 开机 SW 按键安全模式与底层日志静默
│   ├── main.py                     # 1.5s 调试窗口与主控自启入口
│   ├── sg_config.py                # 声学门限、传感器阈值、520Hz 与联系人配置
│   ├── sg_clock.py                 # STM32 2000 纪元兼容与纯 ASCII HTTP 校时
│   ├── sg_storage.py               # SD / UFS 音频盘自动探测与离线队列计数缓存
│   ├── sg_dsp.py                   # 520Hz 方波流式合成、6 频点 Goertzel 与 T-3 节拍器
│   ├── sg_sensors.py               # AHT20 温升、GL5528 火光、LIS2DH12 防呆与融合判定
│   ├── sg_audio.py                 # EC200U 音频互斥调度、安全分句 TTS 与声光振引脚
│   ├── sg_comms.py                 # 4G MQTT 双 Broker、960B 分块 WAV 上传、VoLTE/SMS
│   └── sg_app.py                   # 6 态守夜状态机与远程指令执行
├── server/                         # 云端与本地后端（零第三方依赖）
│   ├── mqtt_lite.py                # 纯标准库 MQTT 3.1.1 客户端
│   ├── smoke_guard_engine.py       # SQLite WAL、WAV 分块重组、20 频点复核与参考音频
│   ├── smoke_guard_server.py       # REST API、HTTP Range 音频流、双 Broker 桥接与导演台
│   └── simulate_smoke_guard.py     # 直接复用真实固件状态机的无硬件仿真器
├── web/
│   └── smoke_guard.html            # 微软 Fluent 2 温暖浅色 Web 守护台（单文件）
├── tools/
│   ├── deploy_smoke_guard.py       # Raw-Paste 压缩烧录、增量更新、SHA-256 与硬件自检
│   └── verify_smoke_guard.py       # Python/JS 语法检查、pytest 与公网 HTTPS 验活
├── scripts/
│   ├── smoke_guard.sh              # 本地统一命令行入口
│   └── deploy_smoke_guard_cloud.sh # 参数化 Linux VPS HTTPS 一键部署脚本
├── tests/
│   └── test_smoke_guard.py         # 8 项单元测试与 HTTP/WAV 分块集成测试
└── docs/                           # 分主题技术文档
```

## 验收摘要

以下是开发板自检和云端仿真的记录：

- 10 个模块压缩烧录总占 98,641 字节，`/flash` 净余 124,416 字节，运行期空闲 RAM 116,752 字节
- 520 Hz 低频方波 T-3 音频（`sg_520hz.wav`）占 64,044 字节，二次开机校验复用耗时 77 ms，8 欧扬声器发声清晰
- 板载 `MIC1` 实录 1.6 秒得 23,040 字节标准 8 kHz PCM WAV，流式 Goertzel 耗时 3,201 ms；2.8 秒 3.1 kHz T-3 样本实机命中 `3100 Hz` 与 `t3_cadence`，声学分 80/80，带外信噪比 23.0 dB
- 传感器实测：AHT20 23.74 °C / 58.3 %RH，GL5528 1.05 V（抖动 0.008 V），LIS2DH12 倾角 0.1°
- 开发板通过 4G 入网并连接云端 MQTT；另用仿真客户端上传 44,844 字节 WAV，经 47 个分块无损重组，服务端频谱复核及 HTTPS 下载校验通过。开发板现场录音经 4G 上传的完整链路尚待独占串口后验证。

## 文档导航

| 文档 | 内容说明 |
| :--- | :--- |
| [docs/README.md](docs/README.md) | 文档总索引与按读者角色的推荐阅读顺序 |
| [docs/quickstart.md](docs/quickstart.md) | 硬件物料清单、载板拨码核对、三种模式启动与无烟感实机触发步骤 |
| [docs/nfpa72-and-acoustics.md](docs/nfpa72-and-acoustics.md) | NFPA 72 第 18.4.6 节标准依据、老年性耳聋数据与 3.1 kHz / 520 Hz 声学设计细节 |
| [docs/architecture.md](docs/architecture.md) | 系统与硬件架构图、6 态状态机、Goertzel 数学推导、MQTT 主题与 HTTP API 契约 |
| [docs/cloud-deployment.md](docs/cloud-deployment.md) | 自建 Linux VPS 部署 Mosquitto、systemd 与 Nginx HTTPS 的完整步骤 |
| [docs/troubleshooting.md](docs/troubleshooting.md) | 实机踩过的 6 个硬核工程坑（MemoryError、盲区、UFS、音频互斥等）与排障表 |
| [docs/project-story.md](docs/project-story.md) | 按完整项目复盘框架整理的开发全记录 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 代码规范、STM32 MicroPython 编写约束与提交检查清单 |
| [CHANGELOG.md](CHANGELOG.md) | 版本发布记录 |
