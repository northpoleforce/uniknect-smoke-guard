# 云服务器 HTTPS 部署与运维手册

如果你希望异地子女通过手机浏览器随时打开加密 HTTPS 链接查看守夜状态、回听卧室上传的真实录音，可以把 `server/` 与 `web/` 部署到一台公网 Linux 主机（1 核 1 GB 内存即可流畅运行）。

## 一、云主机前置条件

1. 系统建议 Debian 12/13 或 Ubuntu 22.04/24.04，安装好 `python3`、`nginx`、`mosquitto`、`certbot`。
2. 防火墙与安全组放行 TCP `80`（Let's Encrypt 证书续签与跳转）、`443`（HTTPS 网页看板）与 `1883`（开发板 4G MQTT 上报）。
3. 准备一个指向该主机的域名，或者使用免费泛解析域名（例如 `<ip-with-dashes>.sslip.io`）配合 `certbot --nginx` 申请正式 Let's Encrypt TLS 证书。
4. 本地已配置好到云主机的 SSH 免密登录别名（例如 `~/.ssh/config` 中配置 `Host my-vps`）。

## 二、私有 Mosquitto 基础配置

安装并启用 Mosquitto：

```bash
sudo apt update && sudo apt install -y mosquitto mosquitto-clients nginx python3
```

在 `/etc/mosquitto/conf.d/smoke_guard.conf` 中监听公网 1883（生产环境建议开启账号密码，测试环境先放开匿名）：

```text
listener 1883 0.0.0.0
allow_anonymous true
```

重启并确认状态：

```bash
sudo systemctl enable --now mosquitto
sudo systemctl status mosquitto --no-pager
```

## 三、一键部署脚本（支持与已有站点零冲突共存）

仓库自带参数化部署脚本 `scripts/deploy_smoke_guard_cloud.sh`，会把后端代码与 SQLite 数据同步到远端 `/opt/quectel-smoke-guard`，注册独立 `systemd` 服务（监听 `127.0.0.1:8094`），并写入独立的 Nginx 共存片段 `/etc/nginx/snippets/quectel-coexist-smoke-guard.conf` 挂载到 `/smoke/` 路径。如果 `nginx -t` 校验不通过，脚本会自动回滚。

在本地仓库根目录执行：

```bash
./scripts/deploy_smoke_guard_cloud.sh <ssh-host> <https-domain> [extra-broker]
```

示例：

```bash
./scripts/deploy_smoke_guard_cloud.sh my-vps smoke.example.com broker.emqx.io:1883
```

如果不需要额外桥接公共 EMQX，只连本机私有 Mosquitto，第三个参数传 `none` 即可：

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
"fallback_broker": "broker.emqx.io",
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
