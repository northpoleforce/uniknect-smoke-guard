# 文档中心

本目录收录 UniKnect SmokeGuard（老年听损友好 4G 非侵入烟感降频守夜人）的全部技术文档，按不同阅读目的拆成六份独立指南，方便上手复现和后续二次开发。

## 按角色推荐阅读顺序

- 第一次上手想先跑起来：先看 [quickstart.md](quickstart.md)，照步骤在电脑上起看板或给开发板刷机。
- 关心声学依据、频点选择和抗误报原理：看 [nfpa72-and-acoustics.md](nfpa72-and-acoustics.md)。
- 准备改代码、对接自有平台或扩展硬件：看 [architecture.md](architecture.md) 了解模块边界、状态机、MQTT 主题和 HTTP 接口契约，动手前再对照根目录的 [CONTRIBUTING.md](../CONTRIBUTING.md)。
- 准备部署到自己的 Linux 公网云服务器给家人远程用：看 [cloud-deployment.md](cloud-deployment.md)。
- 刷机、录音、联网或放音遇到报错：直接查 [troubleshooting.md](troubleshooting.md)。
- 想了解整个原型从选题、踩坑到验收的来龙去脉：看 [project-story.md](project-story.md)。

## 全部文档清单

| 文件 | 主题 | 适合解决的问题 |
| :--- | :--- | :--- |
| [quickstart.md](quickstart.md) | 快速上手与实机联调 | 硬件准备、拨码开关核对、零硬件试跑、串口刷机与无烟感实机触发 |
| [nfpa72-and-acoustics.md](nfpa72-and-acoustics.md) | NFPA 72 与声学算法 | 520 Hz 唤醒科学依据、Goertzel 窗口推算、3.0 至 3.2 kHz 无盲区设计与 T-3 判定 |
| [architecture.md](architecture.md) | 系统架构与通信协议 | 系统框图、硬件引脚表、状态机流转、MQTT JSON 字段与 REST API 清单 |
| [cloud-deployment.md](cloud-deployment.md) | 云服务器 HTTPS 部署 | Mosquitto 配置、systemd 守护、Nginx 反向代理与多服务共存路由 |
| [troubleshooting.md](troubleshooting.md) | 排障手册与真机踩坑 | 实机遇过的 6 个硬核坑位及常见故障症状排查表 |
| [project-story.md](project-story.md) | 完整项目复盘 | 故事背景、软硬件设计思路、关键代码、验收实测数据与改进方向 |
