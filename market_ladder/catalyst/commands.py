"""Execute one scheduled catalyst job."""

import argparse
import datetime as dt
import logging
from contextlib import ExitStack, closing
from pathlib import Path

from market_ladder.catalyst.pipeline import SCAN_ERRORS, scan
from market_ladder.catalyst.results import settle
from market_ladder.catalyst.session import CUTOFF, auction, monitor_risks
from market_ladder.catalyst.store import PHASES, write_scan
from market_ladder.core.db import open_database
from market_ladder.core.locks import database_lock
from market_ladder.core.settings import read_excluded_codes
from market_ladder.feeds.disclosures import clock
from market_ladder.paths import EXCLUDED_STOCKS

LOG = logging.getLogger("catalyst")


def main(argv):
    parser = argparse.ArgumentParser(prog="market_ladder catalyst", description=__doc__)
    parser.add_argument("job", choices=("scan", "auction", "risk", "settle"))
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--day", required=True, type=dt.date.fromisoformat)
    parser.add_argument("--phase", required=True, choices=(*PHASES, "auction", "risk1000", "risk1100", "risk1305",
                        "risk1400", "risk1450", "settle1520", "settle1745", "settle2030"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    now = clock()
    if args.day != now.date() or (args.job == "scan" and
            (args.phase == "evening" and now.time() < dt.time(21,30) or args.phase != "evening" and now.time() >= CUTOFF)):
        return
    with ExitStack() as stack:
        try:
            stack.enter_context(database_lock(args.db, f"catalyst-{args.job}"))
        except BlockingIOError:
            return
        db = stack.enter_context(closing(open_database(args.db)))
        try:
            if args.job == "scan":
                scan(db, args.day, args.phase, read_excluded_codes(EXCLUDED_STOCKS))
            elif args.job == "auction":
                auction(db, args.day)
            elif args.job == "risk":
                monitor_risks(db, args.day, args.phase)
            else:
                settle(db, args.day, args.phase)
        except SCAN_ERRORS as error:
            LOG.warning("盘前催化 %s 暂未完成：%s", args.phase, type(error).__name__)
            with db:
                write_scan(db, args.day.isoformat(), args.phase, "system", {"state": "error"}, clock())
            raise SystemExit(75) from None
