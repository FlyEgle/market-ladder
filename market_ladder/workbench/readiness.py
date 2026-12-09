"""Small, time-bounded archive probes. The SDKs use process-global network state."""
import datetime as dt
import json
import subprocess
import sys
from contextlib import suppress
from unittest.mock import patch

from market_ladder.feeds.market import bao_connection, day_history, decimal
from market_ladder.feeds.eastmoney import BoundedSource
from market_ladder.paths import ROOT
from market_ladder.review.lhb import daily_seat_reports, eligible_lhb, evaluate_seats
from market_ladder.workbench.operations import public_text


def bao_ready(stamp):
    day = dt.date.fromisoformat(stamp)
    client = bao_connection()
    try:
        row = day_history(client, "sh600000", day, day).get(stamp, {})
        return (decimal(row.get("close")) or 0) > 0
    finally:
        with suppress(OSError, RuntimeError):
            client.logout()


def lhb_ready(stamp, known, excluded, cursor):
    from adata.sentiment import alist

    with patch.object(alist, "requests", BoundedSource()):
        sdk = alist.AList()
        entries = daily_seat_reports(sdk.list_a_list_daily(stamp).to_dict("records"), stamp)
        current = eligible_lhb(entries, excluded)
        if current.keys() - known.keys():
            return True
        # Probe one outstanding seat, rotating between checks to bound upstream traffic.
        missing = sorted(code for code in current if not known[code])
        if missing:
            code = missing[cursor % len(missing)]
            rows = sdk.get_a_list_info(code, stamp).to_dict("records")
            return evaluate_seats(rows, stamp, {})["seatChecked"]
        return False


def probe(source, day, **options):
    # Isolation also bounds SDK login/logout, which otherwise share BaoStock's global socket.
    try:
        child = subprocess.run([sys.executable, "-m", __name__, source, day], cwd=ROOT,
                               input=json.dumps(options), capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=30, check=True)
        return json.loads(child.stdout.splitlines()[-1])
    except subprocess.TimeoutExpired:
        return False, f"{source} 就绪探针超时"
    except subprocess.CalledProcessError as exc:
        reason = (exc.stderr or "").strip().splitlines()
        summary = public_text(reason[-1], (), 240) if reason else "无错误输出"
        raise RuntimeError(f"{source} 探针退出码 {exc.returncode} · {summary}") from exc


if __name__ == "__main__":
    source, day = sys.argv[1:]
    try:
        ready = bao_ready(day) if source == "BaoStock" else lhb_ready(day, **json.load(sys.stdin))
        print(json.dumps([ready, ""] if ready else [False, source + " 尚无新增可核验数据"]))
    except (OSError, RuntimeError, ValueError, AttributeError, TypeError, KeyError) as exc:
        print(json.dumps([False, source + " 暂不可用 · " + public_text(str(exc), (), 240)]))
