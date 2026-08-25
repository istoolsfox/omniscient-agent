#!/usr/bin/env bash
# 个人全知Agent 一键启动（macOS / Linux / WSL）
#
# 用法:
#   ./start.sh              # 默认端口 8000，同时启动主动性关怀守护
#   ./start.sh 9000         # 指定端口
#   NO_PROACTIVE=1 ./start.sh   # 不启动主动性守护，只起 Web 服务
#
# 行为: 自动选择可用的 Python（OpenHarness venv 优先）→ 缺依赖时尝试安装 →
#       打开浏览器 → 前台运行 Web 服务（Ctrl+C 退出，守护随之停止）。
set -e
cd "$(dirname "$0")"

PORT="${1:-8000}"
PY=""

# ---- 1) 选 Python：依赖齐全的解释器优先 ----
for cand in "OpenHarness/.venv/bin/python" ".venv/bin/python" "$(command -v python3 || true)"; do
  [ -n "$cand" ] && [ -x "$cand" ] || continue
  if "$cand" -c "import fastapi, uvicorn" >/dev/null 2>&1; then PY="$cand"; break; fi
done

if [ -z "$PY" ]; then
  echo "[ohmo] 没有现成环境带 fastapi/uvicorn，尝试安装 backend/requirements.txt ..."
  python3 -m pip install -q -r backend/requirements.txt || {
    echo "[ohmo] 安装失败。请手动执行: python3 -m pip install -r backend/requirements.txt"; exit 1; }
  PY=python3
fi
echo "[ohmo] 解释器: $PY"

# ---- 2) 主动性关怀守护（后台，本脚本退出时一并停止）----
PROACTIVE_PID=""
if [ -z "$NO_PROACTIVE" ]; then
  "$PY" backend/proactive.py --daemon &
  PROACTIVE_PID=$!
  trap '[ -n "$PROACTIVE_PID" ] && kill "$PROACTIVE_PID" 2>/dev/null || true' EXIT
  echo "[ohmo] 主动性关怀守护已启动 (pid $PROACTIVE_PID)"
fi

# ---- 3) 打开浏览器 + 前台启动 Web 服务 ----
( sleep 2
  if command -v open >/dev/null 2>&1; then open "http://127.0.0.1:$PORT/"
  elif command -v xdg-open >/dev/null 2>&1; then xdg-open "http://127.0.0.1:$PORT/"
  fi ) &
echo "[ohmo] Web 服务启动中: http://127.0.0.1:$PORT/  （Ctrl+C 退出）"
exec "$PY" backend/server.py --port "$PORT"
