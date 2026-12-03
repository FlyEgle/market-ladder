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
refresh_status=0
caffeinate -i .venv/bin/python dashboard.py refresh "$@" || refresh_status=$?
case $refresh_status in
  0) ;;
  75) print '今日数据仍在核验，继续打开工作台查看已归档数据。' ;;
  76) print '今天是非交易日，继续打开工作台查看最近归档。' ;;
  *) exit $refresh_status ;;
esac
if health=$(/usr/bin/curl -fsS --max-time 1 http://127.0.0.1:8766/health 2>/dev/null); then
  if [[ $health == '{"version":10}' ]]; then
    open http://127.0.0.1:8766/
  else
    print '8766 端口仍在运行旧版工作台，请关闭旧版终端后重开。'
  fi
else
  exec caffeinate -i .venv/bin/python sprite.py run --open
fi
