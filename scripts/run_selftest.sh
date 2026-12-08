#!/usr/bin/env bash
# 交付前自测编排：单元/API 测试 -> 任意字节切分一致性 -> 起本地 uvicorn -> 跑 demo.sh。
# 用法：bash scripts/run_selftest.sh [PORT]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${1:-8000}"
BASE="http://127.0.0.1:${PORT}"
LOG="${TMPDIR:-/tmp}/page-ocr-uvicorn-${PORT}.log"

cd "$ROOT"

echo "########## 1/3 pytest（引擎 + FastAPI TestClient） ##########"
python3 -m pytest tests/ -q

echo "########## 2/3 任意字节切分一致性（纯引擎，全切点 + 随机多分片） ##########"
python3 scripts/check_splits.py

echo "########## 3/3 启动 uvicorn 并执行 API 演示 ##########"
# 若端口已被占用则直接复用
if curl -fsS --max-time 2 "$BASE/health" >/dev/null 2>&1; then
  echo "检测到 $BASE 已有服务，直接复用"
  SERVER_PID=""
else
  PAGE_SPOOL_DIR="${TMPDIR:-/tmp}/page-ocr-selftest-spool" \
    python3 -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" >"$LOG" 2>&1 &
  SERVER_PID=$!
  trap 'if [ -n "${SERVER_PID:-}" ]; then kill "$SERVER_PID" 2>/dev/null || true; fi' EXIT
  for _ in $(seq 1 40); do
    if curl -fsS --max-time 1 "$BASE/health" >/dev/null 2>&1; then break; fi
    sleep 0.5
  done
fi

bash scripts/demo.sh "$BASE"
echo
echo "########## 自测全部完成 ##########"
