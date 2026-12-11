#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ "$#" -lt 2 ]; then
  echo "用法: $0 <ssh-host> <https-domain> <extra-broker>"
  echo "示例: $0 my-vps smoke.example.com none"
  exit 1
fi
REMOTE_HOST="$1"
HTTPS_DOMAIN="$2"
EXTRA_BROKER="${3:-}"

REMOTE_DIR="/opt/quectel-smoke-guard"
SERVICE_NAME="quectel-smoke-guard"
BIND_HOST="127.0.0.1"
BIND_PORT="8094"
PUBLIC_URL="https://${HTTPS_DOMAIN}/smoke/"

echo "=== 部署烟感降频守夜人 HTTPS 共存服务 -> ${REMOTE_HOST} (${PUBLIC_URL}) ==="

# 每次部署都要求明确选择，避免既有设备因默认值变化而断联。
if [[ "$EXTRA_BROKER" != "none" && ! "$EXTRA_BROKER" =~ ^[a-zA-Z0-9._-]+:[0-9]+$ ]]; then
  echo "[ERROR] 必须显式指定 extra-broker 为 host:port 或 none；先核对既有设备的 Broker" >&2
  exit 1
fi

# 1. 部署前本地静态语法与单元测试校验
python3 "$ROOT_DIR/tools/verify_smoke_guard.py"

CTRL_SOCK="/tmp/ssh-quectel-smoke-deploy-$$.sock"
SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=25 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 -o ControlMaster=auto -o ControlPath=${CTRL_SOCK} -o ControlPersist=60"
cleanup_ssh() {
  ssh -o ControlPath="${CTRL_SOCK}" -O exit "$REMOTE_HOST" >/dev/null 2>&1 || true
  rm -f "$CTRL_SOCK"
}
trap cleanup_ssh EXIT

for attempt in 1 2 3; do
  if ssh $SSH_OPTS "$REMOTE_HOST" "mkdir -p ${REMOTE_DIR}/data/evidence ${REMOTE_DIR}/server ${REMOTE_DIR}/web ${REMOTE_DIR}/micropython/smoke_guard /etc/nginx/snippets"; then
    break
  fi
  if [ "$attempt" -eq 3 ]; then
    echo "[ERROR] SSH 连接 ${REMOTE_HOST} 连续 3 次失败" >&2
    exit 1
  fi
  echo "[WARN] 第 ${attempt} 次 SSH 握手超时，2 秒后重试..." >&2
  sleep 2
done

# 2. 仅同步烟感守夜人文件至独立目录 /opt/quectel-smoke-guard，绝不干扰已有 6 个共存服务
rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/server/smoke_guard_server.py" \
  "$ROOT_DIR/server/smoke_guard_engine.py" \
  "$ROOT_DIR/server/mqtt_lite.py" \
  "${REMOTE_HOST}:${REMOTE_DIR}/server/"

rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/web/smoke_guard.html" \
  "${REMOTE_HOST}:${REMOTE_DIR}/web/"

rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/micropython/smoke_guard/sg_config.py" \
  "$ROOT_DIR/micropython/smoke_guard/sg_clock.py" \
  "$ROOT_DIR/micropython/smoke_guard/sg_dsp.py" \
  "$ROOT_DIR/micropython/smoke_guard/sg_sensors.py" \
  "${REMOTE_HOST}:${REMOTE_DIR}/micropython/smoke_guard/"

# 3. 远端配置 systemd 与独立 Nginx 共存片段（nginx -t 失败自动回滚）
ssh $SSH_OPTS "$REMOTE_HOST" bash -s -- "$REMOTE_DIR" "$SERVICE_NAME" "$BIND_HOST" "$BIND_PORT" "$PUBLIC_URL" "$EXTRA_BROKER" <<'REMOTE_EOF'
set -euo pipefail
REMOTE_DIR="$1"
SERVICE_NAME="$2"
BIND_HOST="$3"
BIND_PORT="$4"
PUBLIC_URL="$5"
EXTRA_BROKER="$6"

if ss -tulpn | grep -q ":${BIND_PORT} " && ! systemctl is-active --quiet "${SERVICE_NAME}.service"; then
  echo "[ERROR] 端口 ${BIND_PORT} 已被其他进程占用，中止部署以防冲突" >&2
  ss -tulpn | grep ":${BIND_PORT} " >&2
  exit 1
fi

EXTRA_ARGS=""
if [ -n "$EXTRA_BROKER" ] && [ "$EXTRA_BROKER" != "none" ]; then
  EXTRA_ARGS="--extra-broker ${EXTRA_BROKER}"
fi

cat >/etc/systemd/system/${SERVICE_NAME}.service <<EOF
[Unit]
Description=UniKnect Elderly-Friendly 4G Smoke Alarm Down-Frequency Nightwatch Server
After=network-online.target mosquitto.service
Wants=network-online.target mosquitto.service

[Service]
Type=simple
WorkingDirectory=${REMOTE_DIR}/server
ExecStart=/usr/bin/python3 -u ${REMOTE_DIR}/server/smoke_guard_server.py --host ${BIND_HOST} --port ${BIND_PORT} --broker 127.0.0.1 --mqtt-port 1883 ${EXTRA_ARGS} --db ${REMOTE_DIR}/data/smoke_guard.db --public-url ${PUBLIC_URL} --seed-demo
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

SNIPPET_FILE="/etc/nginx/snippets/quectel-coexist-smoke-guard.conf"
BACKUP_FILE=""
if [ -f "$SNIPPET_FILE" ]; then
  BACKUP_FILE="${SNIPPET_FILE}.bak.$$"
  cp "$SNIPPET_FILE" "$BACKUP_FILE"
fi

cat >"$SNIPPET_FILE" <<EOF
# UniKnect 老年听损友好 4G 烟感降频守夜人共存路由（托管于 /smoke/，不干扰其他服务）
location = /smoke {
    return 301 https://\$host/smoke/;
}

location ^~ /smoke/ {
    if (\$scheme != https) { return 403; }
    proxy_pass http://${BIND_HOST}:${BIND_PORT}/;
    proxy_http_version 1.1;
    proxy_set_header Host \$host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
    proxy_read_timeout 60s;
}
EOF

if ! nginx -t; then
  echo "[ERROR] nginx -t 校验失败，正在回滚 ${SNIPPET_FILE}" >&2
  if [ -n "$BACKUP_FILE" ] && [ -f "$BACKUP_FILE" ]; then
    mv "$BACKUP_FILE" "$SNIPPET_FILE"
  else
    rm -f "$SNIPPET_FILE"
  fi
  exit 1
fi
[ -n "$BACKUP_FILE" ] && rm -f "$BACKUP_FILE"

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service" >/dev/null 2>&1 || true
systemctl restart "${SERVICE_NAME}.service"
systemctl reload nginx

sleep 2
systemctl is-active --quiet "${SERVICE_NAME}.service"
systemctl is-active --quiet nginx.service
echo "[OK] 远端服务 ${SERVICE_NAME} 与 Nginx 共存路由运行正常"
REMOTE_EOF

# 4. 公网端到端验活
echo "=== 公网 HTTPS 验活 ==="
CURL_OPTS=(-4 --connect-timeout 12 --max-time 25 --retry 4 --retry-delay 2 --retry-all-errors)
curl "${CURL_OPTS[@]}" -fsSI "${PUBLIC_URL}" | head -n 5
echo "--- /smoke/api/health ---"
curl "${CURL_OPTS[@]}" -fsS "${PUBLIC_URL}api/health"
echo ""
code="$(curl "${CURL_OPTS[@]}" -s -o /dev/null -w '%{http_code}' "${PUBLIC_URL}api/health")"
echo "  ${PUBLIC_URL}api/health -> HTTP ${code}"
if [ "$code" != "200" ]; then
  echo "[ERROR] 服务状态异常: HTTP ${code}" >&2
  exit 1
fi
echo "=== 部署与 HTTPS 验活全部完成: ${PUBLIC_URL} ==="
