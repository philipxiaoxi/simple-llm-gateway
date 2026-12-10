#!/usr/bin/env bash
# 一键启动开发三件套：网关后端(8000) + vite 前端(5173) + dev-proxy(8002/8010)。
# 幂等：已在跑的不会重复启动。服务器重启后执行一次即可。
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
NODE="/home/coder/.nvm/versions/node/v22.23.4/bin/node"
LOG_DIR="/tmp/opencode"
mkdir -p "$LOG_DIR"

listen() { curl -sS --max-time 3 -o /dev/null "http://127.0.0.1:$1$2" 2>/dev/null; }

start_backend() {
  if listen 8000 /health; then echo "backend 8000: already running"; return; fi
  (cd "$ROOT" && nohup "$ROOT/.venv/bin/uvicorn" app.main:app \
     --app-dir backend --host 127.0.0.1 --port 8000 \
     > "$LOG_DIR/gateway-backend.log" 2>&1 & echo $! > "$LOG_DIR/gateway-backend.pid")
  echo "backend 8000: starting (pid $(cat "$LOG_DIR/gateway-backend.pid"))"
}

start_frontend() {
  if listen 5173 /; then echo "vite 5173: already running"; return; fi
  (cd "$ROOT/frontend" && nohup "$NODE" node_modules/.bin/vite \
     --host 127.0.0.1 --port 5173 --strictPort \
     > "$LOG_DIR/gateway-frontend.log" 2>&1 & echo $! > "$LOG_DIR/gateway-frontend.pid")
  echo "vite 5173: starting (pid $(cat "$LOG_DIR/gateway-frontend.pid"))"
}

start_proxy() {
  if listen 8010 /proxy/8010/; then echo "dev-proxy: already running"; return; fi
  "$HOME/projects/dev-proxy/start.sh" start > /dev/null 2>&1 || true
  if listen 8010 /proxy/8010/; then echo "dev-proxy: started"; else echo "dev-proxy: check $HOME/projects/dev-proxy/start.sh status"; fi
}

case "${1:-start}" in
  stop)
    for f in "$LOG_DIR/gateway-backend.pid" "$LOG_DIR/gateway-frontend.pid"; do
      [[ -f $f ]] && kill "$(cat "$f")" 2>/dev/null && rm -f "$f"
    done
    echo "stopped"
    ;;
  *)
    start_backend
    start_frontend
    start_proxy
    ;;
esac

# 就绪探测
for _ in 1 2 3 4 5 6 7 8; do
  sleep 2
  ok=1
  listen 8000 /health || ok=0
  listen 5173 / || ok=0
  [[ $ok == 1 ]] && break
done
listen 8000 /health && echo "backend: ready" || echo "backend: NOT ready, see $LOG_DIR/gateway-backend.log"
listen 5173 / && echo "vite: ready" || echo "vite: NOT ready, see $LOG_DIR/gateway-frontend.log"
listen 8010 /proxy/8010/ && echo "proxy 8010: ready" || echo "proxy 8010: NOT ready"
