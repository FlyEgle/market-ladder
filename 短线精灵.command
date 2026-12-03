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
if [[ ! -x .venv/bin/python ]]; then
  "$py" -m venv .venv
fi
if [[ ! -e .venv/.market-ladder-ready || requirements.txt -nt .venv/.market-ladder-ready ]]; then
  .venv/bin/python -m pip install -r requirements.txt
  touch .venv/.market-ladder-ready
fi
if [[ ${1:-} == (prepare|replay|cards) ]]; then
  exec caffeinate -i .venv/bin/python sprite.py "$@"
fi
if [[ ${1:-} == run ]]; then
  exec caffeinate -i .venv/bin/python sprite.py "$@"
elif [[ ${1:-} == serve ]]; then
  exec .venv/bin/python sprite.py "$@"
fi
if [[ $# == 0 ]] && health=$(/usr/bin/curl -fsS --max-time 1 http://127.0.0.1:8766/health 2>/dev/null); then
  if [[ $health == '{"version":10}' ]]; then
    exec open http://127.0.0.1:8766/#sprite
  fi
  print '8766 端口仍在运行旧版工作台，请关闭旧版终端后重开。'
  exit 1
fi
exec caffeinate -i .venv/bin/python sprite.py run --open "$@"
