#!/usr/bin/env bash
# 一键：生成数据 -> 启动服务（默认 Docker Compose；local 模式用本机 uvicorn）-> 跑演练矩阵。
# 用法：
#   ./scripts/run_drill.sh            # docker compose up --build，然后跑 scripts/drill_matrix.py
#   ./scripts/run_drill.sh local      # 本机 python3 -m uvicorn 启动（需先 pip install -r requirements.txt）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
MODE="${1:-compose}"
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"

echo "==> [1/3] 生成确定性演练数据"
python3 scripts/generate_data.py

wait_health() {
  local url="$1"
  for i in $(seq 1 60); do
    if python3 - "$url/health" <<'PY'
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=2) as r:
        sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
PY
    then
      echo "    服务已就绪: $url"
      return 0
    fi
    sleep 1
  done
  echo "    服务在 60s 内未就绪" >&2
  return 1
}

if [[ "$MODE" == "compose" ]]; then
  if ! command -v docker >/dev/null 2>&1; then
    echo "未找到 docker；请安装 Docker Compose，或改用: ./scripts/run_drill.sh local" >&2
    exit 3
  fi
  echo "==> [2/3] Docker Compose 构建并启动"
  docker compose up --build -d drill-api
  wait_health "$BASE_URL"
  echo "==> [3/3] 运行演练矩阵与故障试跑"
  python3 scripts/drill_matrix.py "$BASE_URL"
  echo "==> [增量] 分段补录 / 换档 / 读失败试跑（宿主机改 ./data，容器即见）"
  python3 scripts/drill_incremental.py "$BASE_URL" --data-dir ./data
  echo
  echo "完成。Swagger 文档: $BASE_URL/docs ；产物: $ROOT/artifacts/"
  echo "查看日志: docker compose logs -f drill-api ；停止: docker compose down"
elif [[ "$MODE" == "local" ]]; then
  echo "==> [2/3] 本机 uvicorn 启动（后台）"
  python3 -c "import fastapi, uvicorn" 2>/dev/null || {
    echo "缺少依赖，请先执行: python3 -m pip install -r requirements.txt" >&2
    exit 3
  }
  python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000 > artifacts/uvicorn.log 2>&1 &
  UVICORN_PID=$!
  trap 'kill "$UVICORN_PID" 2>/dev/null || true' EXIT
  wait_health "$BASE_URL"
  echo "==> [3/3] 运行演练矩阵与故障试跑"
  python3 scripts/drill_matrix.py "$BASE_URL"
  echo "==> [增量] 分段补录 / 换档 / 读失败试跑"
  python3 scripts/drill_incremental.py "$BASE_URL" --data-dir ./data
else
  echo "未知模式: $MODE（支持 compose | local）" >&2
  exit 2
fi
