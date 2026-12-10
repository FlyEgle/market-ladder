#!/bin/sh
# Optional post-close entry point for the adjacent, isolated B-point research package.
set -eu
project=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
research_dir=${BPOINT_RESEARCH_DIR:-"$project/../../work/bpoint-backtest"}
python=${BPOINT_PYTHON:-"$research_dir/../ladder-venv/bin/python"}
cd "$research_dir"
exec "$python" - <<'PY'
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from archive import archive

day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
with archive() as db:
    ready = db.execute("SELECT 1 FROM session WHERE day=? AND json_extract(payload,'$.publishComplete')=1",
                       (day,)).fetchone()
if ready:
    os.execv(sys.executable, [sys.executable, str(Path("collector.py").resolve()), "--day", day])
print(f"{day} 尚无已发布的收盘归档，本次跳过")
PY
