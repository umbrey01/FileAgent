#!/usr/bin/env bash
# 一键启动（Linux / macOS）
#
#   ./start.sh                   自动选择本地或容器
#   ./start.sh --docker          强制容器
#   ./start.sh --port 8001       换端口
#
# 首次使用可能需要：chmod +x start.sh

set -euo pipefail
cd "$(dirname "$0")"

if [ -x ".venv/bin/python" ]; then
    exec .venv/bin/python start.py "$@"
elif command -v python3 >/dev/null 2>&1; then
    exec python3 start.py "$@"
else
    echo "找不到 python3，请先安装 Python 3.10+" >&2
    exit 1
fi
