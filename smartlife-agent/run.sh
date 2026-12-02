#!/usr/bin/env bash
# ForYourTrip 一键启动脚本：启动 FastAPI 后端（身份服务 + LangGraph SSE + 前端静态托管）。
# 如需前端热重载开发，可运行：DEV_FRONTEND=1 ./run.sh
set -euo pipefail

cd "$(dirname "$0")"
source venv312/bin/activate

API_PORT="${AUTH_API_PORT:-8000}"
WEB_PORT="${FRONTEND_PORT:-5173}"
export AUTH_API_URL="${AUTH_API_URL:-http://127.0.0.1:${API_PORT}}"
export AUTH_CORS_ORIGINS="${AUTH_CORS_ORIGINS:-http://localhost:${API_PORT},http://127.0.0.1:${API_PORT},http://localhost:${WEB_PORT},http://127.0.0.1:${WEB_PORT}}"

if [[ "${DEV_FRONTEND:-0}" != "1" ]] && [[ ! -d "frontend/dist" ]]; then
  echo "首次运行：正在构建 ForYourTrip 前端..."
  npm --prefix frontend run build
fi

if [[ "${DEV_FRONTEND:-0}" == "1" ]]; then
  uvicorn app.api.server:create_server --factory \
    --host 127.0.0.1 --port "$API_PORT" --log-level warning &
  API_PID=$!
  cleanup() {
    kill "$API_PID" 2>/dev/null || true
  }
  trap cleanup EXIT INT TERM

  for _ in $(seq 1 50); do
    if curl -fsS "${AUTH_API_URL}/v1/health" >/dev/null 2>&1; then
      break
    fi
    sleep 0.2
  done

  echo "ForYourTrip 开发模式已就绪：http://127.0.0.1:${WEB_PORT}"
  npm --prefix frontend run dev
else
  echo "ForYourTrip 已启动：http://127.0.0.1:${API_PORT}"
  exec uvicorn app.api.server:create_server --factory \
    --host 127.0.0.1 --port "$API_PORT" --log-level info
fi
