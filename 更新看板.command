#!/bin/zsh
set -eu
cd -- "${0:A:h}"
if [[ -n ${MARKET_LADDER_PYTHON:-} ]]; then
  py=$MARKET_LADDER_PYTHON
elif command -v python3.12 >/dev/null; then
  py=$(command -v python3.12)
else
  py=$(command -v python3.11 || true)
fi
if [[ -z $py ]]; then
  print '请安装 Python 3.11 或 3.12，再运行此文件。'
  exit 1
fi
lock='.refresh-lock'
if ! mkdir "$lock" 2>/dev/null; then
  print '已有刷新进程在运行。'
  exit 1
fi
trap 'rmdir "$lock"' EXIT
if [[ ! -x .venv/bin/python ]]; then
  "$py" -m venv .venv
fi
if [[ ! -e .venv/.market-ladder-ready || requirements.txt -nt .venv/.market-ladder-ready ]]; then
  .venv/bin/python -m pip install -r requirements.txt
  touch .venv/.market-ladder-ready
fi
caffeinate -i .venv/bin/python dashboard.py refresh "$@"
if /usr/bin/curl -fsS --max-time 1 http://127.0.0.1:8766/health >/dev/null; then
  open http://127.0.0.1:8766/
else
  rmdir "$lock"
  trap - EXIT
  exec .venv/bin/python sprite.py run --open
fi
