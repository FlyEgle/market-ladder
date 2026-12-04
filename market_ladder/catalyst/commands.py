"""Execute one catalyst job."""

import argparse
import datetime as dt
import json
import logging
import os
from contextlib import ExitStack, closing
from pathlib import Path

from market_ladder.catalyst.pipeline import SCAN_ERRORS, scan
from market_ladder.catalyst.results import settle
from market_ladder.catalyst.scheduler import EVENING_SCAN
from market_ladder.catalyst.session import CUTOFF, auction, monitor_risks
from market_ladder.catalyst.store import MANUAL_RESULT, PHASES, write_scan
from market_ladder.core.db import open_database
from market_ladder.core.keychain import KeychainError, ifind_keychain
from market_ladder.core.locks import database_lock
from market_ladder.core.settings import read_excluded_codes
from market_ladder.feeds.disclosures import clock
from market_ladder.feeds.ifind import TOKEN_ENV
from market_ladder.paths import EXCLUDED_STOCKS

LOG = logging.getLogger("catalyst")


def scan_token():
    if token := (os.getenv(TOKEN_ENV) or "").strip():
        return token
    store = ifind_keychain()
    try:
        return store.load() if store else None
    except KeychainError:
        LOG.warning("iFinD 钥匙串无法读取，请在本机工作台检查授权")
        return None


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
    manual = args.job == "scan" and args.phase == "manual"
    if not manual and (args.day != now.date() or (args.job == "scan" and
            (args.phase == "evening" and now.time() < EVENING_SCAN or args.phase != "evening" and now.time() >= CUTOFF))):
        return
    with ExitStack() as stack:
        try:
            stack.enter_context(database_lock(args.db, f"catalyst-{args.job}"))
        except BlockingIOError:
            if manual:
                print(MANUAL_RESULT + json.dumps({"state": "busy", "message": "已有催化采集正在运行，请稍后更新视图"}, ensure_ascii=False))
            return
        db = stack.enter_context(closing(open_database(args.db)))
        try:
            if args.job == "scan":
                result = scan(db, now.date() if manual else args.day, args.phase, read_excluded_codes(EXCLUDED_STOCKS),
                              ifind_token=scan_token())
                if manual:
                    print(MANUAL_RESULT + json.dumps(result, ensure_ascii=False))
            elif args.job == "auction":
                auction(db, args.day)
            elif args.job == "risk":
                monitor_risks(db, args.day, args.phase)
            else:
                settle(db, args.day, args.phase)
        except SCAN_ERRORS as error:
            LOG.warning("盘前催化 %s 暂未完成：%s", args.phase, type(error).__name__)
            if not manual:
                with db:
                    write_scan(db, args.day.isoformat(), args.phase, "system", {"state": "error"}, clock())
            raise SystemExit(75) from None
