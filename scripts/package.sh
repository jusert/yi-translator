#!/usr/bin/env bash
set -e
cd "$(dirname "$0")/.."
PY=.venv/bin/python
if [ ! -x "$PY" ]; then
  if command -v python3.12 >/dev/null 2>&1; then
    PY=python3.12
  elif command -v python3 >/dev/null 2>&1; then
    PY=python3
  else
    echo "需要 Python 3.12+（未找到 python3.12 / python3）" >&2
    exit 1
  fi
fi
exec "$PY" packaging/oneclick.py "$@"
