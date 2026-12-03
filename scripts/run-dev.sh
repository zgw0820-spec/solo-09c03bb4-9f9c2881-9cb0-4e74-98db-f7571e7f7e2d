#!/usr/bin/env bash
# 无 Docker 环境下的本地启动辅助脚本：
#   ./scripts/run-dev.sh          # 默认 0.0.0.0:8000
#   PORT=8010 ./scripts/run-dev.sh
# 优先使用系统 python3 创建 .venv；若系统缺少 ensurepip（如 Debian 精简 Python），
# 则用 --without-pip 建 venv 并通过 get-pip 引导，然后安装 requirements.txt。
set -euo pipefail

cd "$(dirname "$0")/.."

PYTHON_BIN="${PYTHON_BIN:-python3}"

if [ ! -d .venv ]; then
  if ! "$PYTHON_BIN" -m venv .venv 2>/dev/null; then
    echo "[run-dev] 标准 venv（含 ensurepip）不可用，改用 --without-pip + get-pip 引导"
    rm -rf .venv
    "$PYTHON_BIN" -m venv --without-pip .venv
    curl -sS https://bootstrap.pypa.io/get-pip.py | .venv/bin/python
  fi
fi

.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements.txt

echo "[run-dev] 启动演练台：http://localhost:${PORT:-8000}"
exec .venv/bin/python -m uvicorn app.main:app \
  --host "${HOST:-0.0.0.0}" --port "${PORT:-8000}"
