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
    python3 -u "$ROOT_DIR/server/smoke_guard_server.py" --host 0.0.0.0 --port 8094 --seed-demo "$@"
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
