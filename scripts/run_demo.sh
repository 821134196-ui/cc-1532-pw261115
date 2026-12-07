#!/usr/bin/env bash
# 一键回放演示：生成内置场景（两代并行 + 反复升降级 + 历史补报）并回放。
# 回放命令会执行 32 项不变量自检，全部通过时退出码为 0。
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"

echo "== 1/2 生成场景文件 =="
"$PY" -m avreport.cli gen-scenario scenarios/flap_history.jsonl

echo
echo "== 2/2 回放并输出每窗口版本/覆盖/可比性 =="
"$PY" -m avreport.cli replay scenarios/flap_history.jsonl
