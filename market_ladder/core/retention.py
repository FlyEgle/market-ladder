"""After-close retention based on verified exchange sessions."""

import argparse
import datetime as dt
import json
import logging
import sqlite3
import subprocess
import sys
import zlib
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path

from market_ladder.core.db import open_database
from market_ladder.core.fast_json import loads_json
from market_ladder.core.locks import database_lock
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.paths import DATABASE, ROOT

LOG = logging.getLogger("retention")
WINDOWS = {"sprite_ticks": 15, "detail": 30, "intraday_limit_event": 60, "sprite_events": 60}
QUOTE_FIELDS = ("marketQuotes", "observationQuotes")


def closes(db, day):
    return {s: dict(close=c, previous=p, amount=a, turnover=t) for s,c,p,a,t in db.execute(
        "SELECT symbol,close,previous,amount,turnover FROM market_daily_quotes WHERE day=?", (day,))}


def compact(db, day, raw):
    archive = json.loads(raw)
    daily = closes(db, day)
    snapshots = {field: archive[field] for field in QUOTE_FIELDS if field in archive}
    if not daily or not snapshots or not all(isinstance(rows, dict) for rows in snapshots.values()):
        return False
    # Normalized daily bars omit suspended stocks. Preserve their entire snapshot;
    # a missing bar for a traded stock (or unknown turnover) leaves the archive intact.
    extras = {}
    for field, rows in snapshots.items():
        patches = {}
        for symbol, quote in rows.items():
            if not isinstance(quote, dict):
                return False
            base = daily.get(symbol)
            if base is None:
                try:
                    if Decimal(str(quote.get("amount"))) != 0:
                        return False
                except InvalidOperation:
                    return False
                patches[symbol] = [quote, None]
            else:
                patches[symbol] = [{k: v for k, v in quote.items() if k not in base or base[k] != v},
                                   [k for k in base if k not in quote]]
        extras[field] = patches
    packed = zlib.compress(json.dumps(extras, ensure_ascii=False, separators=(",", ":")).encode())
    db.execute("INSERT OR REPLACE INTO archive_quote_extras(day,payload) VALUES(?,?)", (day,packed))
    db.execute("""UPDATE session SET payload=json_set(json_remove(payload,'$.marketQuotes','$.observationQuotes'),
                  '$.quotesCompacted',1) WHERE day=?""", (day,))
    return True


def decode_archive(db, raw):
    archive = loads_json(raw)
    if archive.pop("quotesCompacted", False):
        day = archive["date"]
        daily = closes(db, day)
        packed, = db.execute("SELECT payload FROM archive_quote_extras WHERE day=?", (day,)).fetchone()
        for field, patches in loads_json(zlib.decompress(packed)).items():
            archive[field] = {
                symbol: extra if missing is None else
                {**{k: v for k, v in daily[symbol].items() if k not in missing}, **extra}
                for symbol, (extra, missing) in patches.items()
            }
    return archive


def maintain(db, *, now=None, scheduled_day=None):
    now = (now or dt.datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    today = now.date().isoformat()
    if now.time() < dt.time(15) or (scheduled_day and scheduled_day != today):
        return {"skipped": "仅在北京时间当日收盘后维护"}
    if scheduled_day:
        with db:
            claim = db.execute("INSERT OR IGNORE INTO maintenance_run(day) VALUES(?)", (today,))
        if not claim.rowcount:
            return {"skipped": "当日维护已执行"}
    days = [d for d, in db.execute("""SELECT day FROM sprite_sessions WHERE day<=?
        UNION SELECT day FROM session WHERE day<=? ORDER BY day DESC LIMIT 60""", (today,today))]
    counts = {}
    for table, window in WINDOWS.items():
        if len(days) < window:
            continue
        cutoff = days[window - 1]
        counts[table] = 0
        # Release the writer lock between batches so other workbench jobs can commit.
        while True:
            with db:
                removed = db.execute(f"""DELETE FROM {table} WHERE rowid IN
                    (SELECT rowid FROM {table} WHERE day < ? LIMIT 4000)""", (cutoff,)).rowcount
            counts[table] += removed
            if removed < 4000:
                break
    if len(days) >= 30:
        counts["compacted"] = 0
        older = db.execute("SELECT day FROM session WHERE day<? ORDER BY day", (days[29],)).fetchall()
        for day, in older:
            with db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("""SELECT payload FROM session WHERE day=? AND
                    (json_type(payload,'$.marketQuotes')='object' OR json_type(payload,'$.observationQuotes')='object')""",
                                 (day,)).fetchone()
                if row:
                    counts["compacted"] += compact(db, day, row[0])
    db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
    db.execute("PRAGMA optimize")
    return counts


def schedule(db, path, day):
    now = dt.datetime.now(SHANGHAI)
    if now.date().isoformat() != day or now.time() < dt.time(15):
        return
    try:
        if not db.execute("SELECT 1 FROM maintenance_run WHERE day=?", (day,)).fetchone():
            subprocess.Popen([sys.executable, "-m", "market_ladder", "maintain", "--db", str(path.resolve()),
                              "--scheduled-day", day], cwd=ROOT)
    except (OSError, sqlite3.Error) as error:
        LOG.warning("盘后维护未启动：%s", type(error).__name__)


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--scheduled-day", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if dt.datetime.now(SHANGHAI).time() < dt.time(15):
        print("仅在北京时间收盘后维护")
        return
    try:
        with database_lock(args.db, "maintain"), closing(open_database(args.db)) as db:
            print(json.dumps(maintain(db, scheduled_day=args.scheduled_day), ensure_ascii=False))
    except BlockingIOError:
        LOG.info("已有维护任务运行")
    except (OSError, sqlite3.Error, ValueError) as error:
        LOG.warning("盘后维护失败：%s", type(error).__name__)
        raise SystemExit(1) from None
