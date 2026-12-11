# 参与贡献指南

欢迎为 UniKnect SmokeGuard 提 Issue、反馈不同品牌烟感器的实测频点，或者直接提交 Pull Request。动手改代码之前，花两分钟了解下面几条针对 STM32 MicroPython 和本项目的硬约束，能省下不少真机返工时间。

## 开发环境准备

后端和网页端只依赖 Python 3.8+ 标准库。需要跑单测或刷写开发板时安装宿主机依赖：

```bash
pip install -r requirements.txt
```

如果需要校验前端内联 JavaScript 语法，宿主机再装一个 Node.js 18+ 即可。

## 改动设备端固件时必须遵守的约束

STM32 NUCLEO-F413ZH 只有 227,840 字节的 `/flash` 用户区和 320 KB 运行内存（启动完音频和网络后空闲堆约 80 到 116 KB），而且移远定制 MicroPython 固件删掉了一些 CPython 常见方法。提交固件代码前请核对下面六点：

1. 不要分配超过 4 KB 的连续字节缓冲区。录音分析、方波合成、WAV 上传全部走流式分块读写，读写循环中按批调用 `gc.collect()`。
2. 不要调用 STM32 MicroPython 缺失的字符串或标准库方法，比如 `str.isalnum()`、`str.splitlines()`、`os.path`。换行拆分统一写 `text.replace("\r\n", "\n").split("\n")`。
3. 不要写 Arduino 风格引脚字符串 `Pin('D8')` 或 `Pin('D2')`。在 NUCLEO-F413ZH 固件中 `'D8'` 会映射到 ST-LINK 串口 REPL 引脚 `PD8`，拉电平会直接锁死串口。所有外部引脚必须用 STM32 原生引脚名（如 `PE13`、`PC3`、`PC5`、`SW`）。
4. 严格维护 EC200U 单工音频互斥。`record_start`、`play_local`、`tts_play` 任何时候只能跑一个；打断当前音频后至少等待 150 ms 再启动下一项；单次中文 `tts_play` 文本不得超过 36 个字符且不超过 110 UTF-8 字节。
5. 计时器差值必须用 `sg_clock.ticks_diff(now_ms, start_ms)`，不要直接把 `ticks_ms()` 和阈值相加比较，防止运行 12 天后 30-bit 毫秒计数回绕出错。
6. 保持 `micropython/smoke_guard/` 中的核心算法模块（`sg_config.py`、`sg_clock.py`、`sg_dsp.py`、`sg_sensors.py`）同时兼容 MicroPython 与桌面 CPython，这样电脑端 `pytest` 和云端复核可以直接复用同一套算法，不用维护两份逻辑。

## 后端、前端与文档约定

- `server/` 尽量保持零第三方 Python 依赖，这样在一台全新 Linux 主机上不需要装虚拟环境就能起服务。
- `web/smoke_guard.html` 所有 API 请求地址必须用 `new URL(rel, window.location.href)` 相对拼接，保证无论部署在根路径 `/` 还是 Nginx 子路径 `/smoke/` 下都不用改代码。
- 界面保持浅色高对比度（正文对比度 >= 4.5:1），状态指示不能只靠颜色区分，要配文字或图标，不使用 Emoji 充当 UI 图标。
- 不要在代码、脚本或文档中硬编码个人服务器 IP、真实手机号、私钥或家庭录音 `.wav` 文件。

## 提交前的自检步骤

```bash
# 1. 运行静态编译、前端 JS 校验与 8 项自动化测试
./scripts/smoke_guard.sh verify

# 2. 若改动了固件，连接开发板跑一遍实机刷机与自检
./scripts/smoke_guard.sh flash --port /dev/ttyACM0
```

提交信息建议使用简洁的常规前缀（如 `feat:`、`fix:`、`docs:`、`test:`），PR 说明里写清改动动机、验证方式以及是否在真机上测试过。
