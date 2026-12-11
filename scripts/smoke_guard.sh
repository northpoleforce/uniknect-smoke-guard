#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CMD="${1:-help}"
shift || true

case "$CMD" in
  verify)
    python3 "$ROOT_DIR/tools/verify_smoke_guard.py" "$@"
    ;;
  flash)
    python3 "$ROOT_DIR/tools/deploy_smoke_guard.py" "$@"
    ;;
  start)
    SMOKE_HOST="${SMOKE_HOST:-127.0.0.1}"
    echo "监听地址: ${SMOKE_HOST}:8094（控制台没有内建认证；非回环监听前请设置访问控制）"
    python3 -u "$ROOT_DIR/server/smoke_guard_server.py" --host "${SMOKE_HOST}" --port 8094 --seed-demo "$@"
    ;;
  sim)
    python3 -u "$ROOT_DIR/server/simulate_smoke_guard.py" "$@"
    ;;
  deploy-cloud)
    bash "$ROOT_DIR/scripts/deploy_smoke_guard_cloud.sh" "$@"
    ;;
  *)
    echo "用法: $0 {verify|flash|start|sim|deploy-cloud}"
    exit 1
    ;;
esac
