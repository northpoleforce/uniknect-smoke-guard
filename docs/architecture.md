# 系统架构、硬件接口与通信协议

本文档面向需要维护、二次开发或对接自有物联网平台的开发者，说明软硬件分层、引脚定义、状态机流转、MQTT 主题结构以及云端 HTTP API。

## 一、系统总体分层

系统分为三层，设备端与云端只依赖 4G Cat.1 蜂窝网络，不依赖家庭 Wi-Fi 或固定宽带：

```mermaid
flowchart LR
    subgraph Device["床头守夜设备 (STM32F413 + EC200U)"]
        MIC["MIC1 8kHz 录音\nsg_listen.wav"]
        DSP["Goertzel + T-3 解析\nsg_dsp.py"]
        SENS["AHT20 / GL5528 / LIS2DH12\nsg_sensors.py"]
        FSM["主控状态机\nsg_app.py"]
        AUD["520Hz 方波 + 中文 TTS\n8欧喇叭 / LED / PE13 / PC3"]
        COM["4G MQTT / WAV 分块 / VoLTE\nsg_comms.py"]
        STO["SD/UFS + Flash 离线队列\nsg_storage.py"]
        MIC --> DSP --> FSM
        SENS --> FSM
        FSM --> AUD
        FSM --> COM
        FSM --> STO
    end

    subgraph Cloud["云端后端 (Python 标准库 + SQLite WAL)"]
        MQ["MQTT Broker (1883)\n支持双 Broker 冗余"]
        ENG["smoke_guard_engine.py\nWAV 重组 / 20频点复核 / 幂等去重"]
        HTTP["smoke_guard_server.py\nREST API / Range 音频流 / 导演台"]
        MQ <--> HTTP
        HTTP <--> ENG
    end

    subgraph Client["家属与照护端"]
        WEB["Web 守护台\nweb/smoke_guard.html"]
        PHONE["家属手机\nVoLTE 紧急来电 / 回拨免提"]
    end

    COM <-->|"4G MQTT"| MQ
    COM -.->|"USIM VoLTE / SMS"| PHONE
    HTTP <-->|"HTTPS"| WEB
```

## 二、硬件引脚与存储边界

### 关键引脚映射

| 器件/信号 | 接口或位置 | STM32 原生引脚/总线 | 备注 |
| :--- | :--- | :--- | :--- |
| EC200U 模组主串口 | Arduino `D0 / D1` | `USART6 (PG9 / PG14)` | 由固件底层绑定，不要在业务代码中重复占用 |
| ST-LINK REPL 串口 | `CN1` USB | `USART3 (PD8 / PD9)` | 严禁使用 `Pin('D8')`，会直接打死调试串口 |
| AHT20-F 温湿度 | I2C1 `0x38` | `PB8 (SCL) / PB9 (SDA)` | 需确认载板 `S502` 拨在 `MCU` 侧 |
| LIS2DH12TR 三轴 | I2C1 `0x19` | `PB8 (SCL) / PB9 (SDA)` | SA0 上拉至 3.3V，地址固定 `0x19` |
| GL5528 光敏电阻 | Arduino `A5` | `PC5 (ADC1_IN15)` | 下臂分压结构，光照越强 ADC 电压越低 |
| 板载蓝色按键与三色灯 | NUCLEO 板载 | `SW (PC13)` / `LED_GREEN` / `LED_BLUE` / `LED_RED` | 按键 60 ms 消抖，开机按住进安全模式 |
| 外接枕下震动/强光爆闪 | Arduino `D3` | `PE13` | 推挽输出，经 MOSFET 驱动外接负载 |
| 外接夜间应急逃生灯 | Arduino `A2` | `PC3` | 推挽输出，告警态常亮 |

### 存储介质分工

- STM32 内部 `/flash`（总计 227,840 字节）：存放 10 个压缩后的 `.py` 模块（约 98.6 KB）、配置覆盖文件 `sg_cfg.json`、事件自增序号 `sg_seq.txt` 与断网补传队列 `sg_queue.jsonl`（内存缓存长度，空闲期零磁盘轮询）。
- EC200U 模组侧 `SD:` 或 `UFS`：存放 `sg_520hz.wav`（固定 64,044 字节，持久化复用）和单文件循环覆写的监听录音 `sg_listen.wav`（约 44.8 KB）。

## 三、设备端 6 态状态机

```mermaid
stateDiagram-v2
    [*] --> MONITOR: 启动自检 + 生成/复用 520Hz WAV + 连网
    MONITOR --> VERIFY: 单窗捕捉疑似 3.1kHz 脉冲
    VERIFY --> MONITOR: 复核窗未再次命中
    VERIFY --> ALARM_TRANSLATE: 复核再次命中或叠加温升/火光
    MONITOR --> ALARM_TRANSLATE: 直接命中 T-3 或融合置信度 >= 68
    MONITOR --> SELF_TEST: 短按 SW 键或远程试播 520Hz
    SELF_TEST --> MONITOR: 示范音与状态播报结束
    ALARM_TRANSLATE --> IN_CALL: 4G 顺位外呼接通或家属回拨 2 声自动免提
    IN_CALL --> MONITOR: 通话挂断
    ALARM_TRANSLATE --> ACK_MUTED: 老人按 SW 键或家属远程确认安全
    ACK_MUTED --> MONITOR: 30 秒静音保护期满恢复监听
```

## 四、MQTT 通信契约

默认主题前缀为 `uniknect/smoke_guard`（可在 `sg_config.py` 中修改），所有载荷均为 UTF-8 JSON：

| 方向 | 主题 | 用途与关键字段 |
| :--- | :--- | :--- |
| 设备上行 | `<prefix>/<device_id>/heartbeat` | 周期心跳：状态、温湿度、温差、光敏电压与 Vpp、倾角、RSRP/SINR、空闲内存、存储余量、最近一次声学结果 |
| 设备上行 | `<prefix>/<device_id>/alarm` | 确认报警：`event_id`、`severity`、`confidence`、`reasons`、`acoustic`（60 点包络与 6 频段）、`env`、`sms_records` |
| 设备上行 | `<prefix>/<device_id>/acoustic` | 非告警采样：远程听音（`remote_listen`）、复核（`verify_suspicious`）、宽带噪声拦截（`noise_rejected`） |
| 设备上行 | `<prefix>/<device_id>/audio_chunk` | 960 字节分块 WAV 上传：`event_id`、`seq`（0 起）、`total`、`size`、`b64`、`meta`（首包含元数据） |
| 设备上行 | `<prefix>/<device_id>/state` | 状态机迁移记录：`from_state`、`to_state`、`reason` |
| 设备上行 | `<prefix>/<device_id>/ack` | 确认安全与消音：`event_id`、`by`（`elder_button` / `family_web`）、`note` |
| 设备上行 | `<prefix>/<device_id>/call_log` | 4G 外呼、回拨自动接听（`callback_answered`）与挂断日志 |
| 设备上行 | `<prefix>/<device_id>/alert` | 设备移位跌落防呆告警（`device_displaced`） |
| 云端下行 | `<prefix>/<device_id>/cmd` | 远程控制指令：`ping`、`test_520hz`、`test_tts`、`listen_now`、`trigger_drill`、`ack_alarm`、`recalibrate`、`update_config` |

### WAV 分块重组机制

每块原始 PCM/WAV 数据默认 `960` 字节，Base64 编码后 `1,280` 字节，连同 JSON 包装不超过单 TCP MTU（1,460 字节），大幅降低 4G 弱网拆包重传率。云端 `SmokeGuardStore.ingest_audio_chunk()` 按 `(device_id, event_id)` 暂存分块，超过 180 秒的残缺半包自动清理；收齐 `0 .. total-1` 后合并写盘，并运行与板端同源的 `sg_dsp.analyze_wav_bytes()` 叠加 20 频点细致频谱分析。

## 五、云端 HTTP REST API

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /` | 返回温暖浅色微软 Fluent 2 风格单文件看板 `web/smoke_guard.html` |
| `GET /api/health` | 返回服务健康状态、双 Broker MQTT 连接状态、在线设备数与证据总数 |
| `GET /api/snapshot?device_id=<id>` | 返回全量快照：设备清单、当前设备详情、告警列表、通话流水、证据录音列表、环境趋势与 NFPA 72 数据 |
| `GET /api/evidence/<event_id>.wav` | 返回已上传现场录音，支持 HTTP `Range`（`206 Partial Content`）供浏览器拖动进度播放 |
| `GET /api/reference/<name>.wav` | 返回参考对比音频：`520hz`、`3100hz`、`kitchen` |
| `POST /api/evidence/upload` | 接收原始 `audio/wav` 二进制体（查询参数 `device_id`、`event_id`、`sample_type`），落盘并返回 20 频点复核结果 |
| `POST /api/devices/<id>/<action>` | 下发 MQTT 指令，`<action>` 支持 `ping`、`test_520hz`、`test_tts`、`listen_now`、`drill`、`ack`、`recalibrate`、`config` |
| `POST /api/demo/scenario` | 7 场景演练导演台，JSON 传入 `device_id` 与 `scenario` |
