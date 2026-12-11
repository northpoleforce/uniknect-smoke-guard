# 云服务器 HTTPS 部署与运维手册

> **部署边界：**云脚本要求每次显式选择附加 Broker：指定 `host:port` 或用 `none` 关闭；省略会在远程操作前失败。本机 Broker 仍为 `127.0.0.1:1883`（SOS 可通过环境变量修改）。升级前请核对现有服务和设备使用的 Broker，选择 `none` 可能导致仍依赖原附加 Broker 的设备断联；使用公共 Broker 时只能传输无敏感信息的模拟数据。设备固件可能仍有公共 Broker 默认值，需单独检查并修改。HTTP API 没有内建身份认证，HTTPS 和环回后端并不提供访问控制；仅在可信网络或 VPN 中使用，公开访问前须另行配置并验证认证、授权和 MQTT 安全通道。共存代理片段拒绝 Nginx 接收到的明文 HTTP；若 TLS 在上游终止，需自行设计并验证安全的代理配置。部署脚本会修改远端配置、重启服务并重载 Nginx，请先检查现有站点及备份。


> **安全风险：**本项目是消防提示原型，不能替代合规火灾报警系统或报警电话。HTTP API 没有内建身份认证；默认公共 MQTT 使用明文连接，云部署示例还允许匿名接入，录音和告警可能被读取或伪造。请勿公开真实录音；部署前须自行配置访问控制、MQTT 认证、主题权限和加密通道。

在可信网络或 VPN 内，可以部署 `server/` 与 `web/` 并使用模拟录音验证功能；处理真实录音前必须先完成访问控制和通信安全适配。

## 一、云主机前置条件

1. 系统建议 Debian 12/13 或 Ubuntu 22.04/24.04，安装好 `python3`、`nginx`、`mosquitto`、`certbot`。
2. 证书签发需要时开放 TCP `80`；HTTPS 和 MQTT 仅向经过授权的网络开放。
3. 准备一个指向该主机的域名，或者使用免费泛解析域名（例如 `<ip-with-dashes>.sslip.io`）配合 `certbot --nginx` 申请正式 Let's Encrypt TLS 证书。
4. 本地已配置好到云主机的 SSH 免密登录别名（例如 `~/.ssh/config` 中配置 `Host my-vps`）。

## 二、私有 Mosquitto 基础配置

安装并启用 Mosquitto：

```bash
sudo apt update && sudo apt install -y mosquitto mosquitto-clients nginx python3
```

为设备配置独立 MQTT 凭据、主题 ACL 和加密通道，并先验证设备端与服务端均可安全连接。当前示例未提供完整可验证的公网安全配置；完成适配前只在隔离网络中使用模拟数据，不要开启公网匿名监听。

重启并确认状态：

```bash
sudo systemctl enable --now mosquitto
sudo systemctl status mosquitto --no-pager
```

## 三、一键部署脚本（支持与已有站点零冲突共存）

仓库自带参数化部署脚本 `scripts/deploy_smoke_guard_cloud.sh`，会把后端代码与 SQLite 数据同步到远端 `/opt/quectel-smoke-guard`，注册独立 `systemd` 服务（监听 `127.0.0.1:8094`），并写入独立的 Nginx 共存片段 `/etc/nginx/snippets/quectel-coexist-smoke-guard.conf` 挂载到 `/smoke/` 路径。如果 `nginx -t` 校验不通过，脚本会自动回滚。

在本地仓库根目录执行：

```bash
./scripts/deploy_smoke_guard_cloud.sh <ssh-host> <https-domain> <extra-broker>
```

示例：

```bash
./scripts/deploy_smoke_guard_cloud.sh my-vps smoke.example.com none
```

必须显式选择额外 Broker，关闭时第三个参数传 `none`：

```bash
./scripts/deploy_smoke_guard_cloud.sh my-vps smoke.example.com none
```

### Nginx 站点引入共存片段

确保你的 443 `server` 块中放行了上传大小并包含 `snippets` 目录：

```nginx
client_max_body_size 4m;
include /etc/nginx/snippets/quectel-coexist-*.conf;
```

部署完成后，所有前端 API 请求都会自动基于当前页面路径相对解析，无需改动 `web/smoke_guard.html`，直接访问 `https://<https-domain>/smoke/` 即可。

## 四、将开发板指向你的私有云主机

修改设备端 `micropython/smoke_guard/sg_config.py` 中的 `broker`：

```python
"broker": "<你的云主机公网 IP 或域名>",
"mqtt_port": 1883,
"fallback_broker": "",
```

随后增量刷入 `sg_config.py` 并软重启设备：

```bash
./scripts/smoke_guard.sh flash --port /dev/ttyACM0 --only sg_config.py --skip-check
```

## 五、日常运维常用命令

```bash
# 查看后端服务与 Nginx 运行状态
ssh my-vps "systemctl status quectel-smoke-guard mosquitto nginx --no-pager"

# 实时查看后端上报与 WAV 分块重组日志
ssh my-vps "journalctl -u quectel-smoke-guard -n 60 -f"

# 实时订阅观察 4G 开发板发出的原始 MQTT 消息
ssh my-vps "mosquitto_sub -h 127.0.0.1 -t 'uniknect/smoke_guard/#' -v"

# 定期清理过老的现场录音文件（按需保留最近 30 天）
ssh my-vps "find /opt/quectel-smoke-guard/data/evidence -name '*.wav' -not -name '_ref_*' -mtime +30 -delete"
```
