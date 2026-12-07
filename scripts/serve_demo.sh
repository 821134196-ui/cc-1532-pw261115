#!/usr/bin/env bash
# 启动本地可用性报表服务（含仪表盘与 spool 自动摄入）。
# 启动后：
#   仪表盘      http://127.0.0.1:8765/
#   健康检查    http://127.0.0.1:8765/api/health
#   报表 JSON   http://127.0.0.1:8765/api/reports
#   可比性      http://127.0.0.1:8765/api/comparability
# 把任意 *.jsonl（格式同 scenarios/flap_history.jsonl 的观测行）放进 spool/ 目录，
# 服务会自动摄入、重算并把文件归档到 spool/processed/。
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"
PORT="${PORT:-8765}"
mkdir -p data spool

# 首次演示：把场景放入 spool，后台轮询线程会自动摄入（event_id 幂等，重复放入不重复计数）。
if [ ! -f spool/flap_history.jsonl ]; then
  cp scenarios/flap_history.jsonl spool/flap_history.jsonl
fi

exec "$PY" -m avreport.cli serve \
  --host 127.0.0.1 --port "$PORT" \
  --db data/avreport.db --interval 10 \
  --spool-dir spool
