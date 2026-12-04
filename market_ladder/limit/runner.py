"""Independent market-wide collector managed by the live workbench."""
import argparse
import datetime as dt
import json
import logging
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from pathlib import Path

from market_ladder.core.db import open_database
from market_ladder.core.locks import database_lock
from market_ladder.core.settings import read_excluded_codes
from market_ladder.feeds.limit_radar import BATCH, POOLS, EastPools, MarketBooks, ScanRing
from market_ladder.feeds.market import SHANGHAI
from market_ladder.limit.alerts import notices
from market_ladder.limit.engine import Radar
from market_ladder.limit.store import add_close_groups, flush
from market_ladder.limit.store import report, restore
from market_ladder.limit.universe import context
from market_ladder.paths import DATABASE, EXCLUDED_STOCKS, ROOT
from market_ladder.watch.adjustments import read_pool

LOG = logging.getLogger("limit-radar")


def phase(now):
    t = now.time()
    if dt.time(9,25,5)<=t<dt.time(9,29,55):
        return "auction"
    if dt.time(9,29,55)<=t<=dt.time(11,30,5) or dt.time(13)<=t<dt.time(15):
        return "trade"
    if dt.time(15)<=t<dt.time(15,4):
        return "close"
    return "idle"


def watch_set(db,day,excluded):
    pool = read_pool(db,excluded,target=day)
    return {r["symbol"] for r in (pool or {}).get("stocks",())} | {
        s for s, in db.execute("SELECT symbol FROM limit_radar_seat WHERE day=?",(day,))}


def pull_pools(source,day):
    updates = []
    for kind in POOLS:
        try:
            rows = source.fetch(kind,day)
            updates.append((kind,time.time(),rows))
        except (RuntimeError,OSError,ValueError,TypeError,AttributeError) as exc:
            LOG.debug("%s: %s",kind,type(exc).__name__)
            if time.monotonic()<source.until:
                break
    return updates


def run_day(path,db,day,*,parent=None,close_only=False):
    excluded = read_excluded_codes(EXCLUDED_STOCKS)
    data = context(db,path.parent/"provider",day,excluded)
    if data is None:
        return
    names,groups,previous,note,verified = data
    stamp = day.isoformat()
    old = report(db,stamp)
    radar = Radar(stamp,names,groups,previous)
    restore(db,radar)
    source, books = EastPools(),MarketBooks(path.parent/"provider",verify_names=not verified)
    ring = ScanRing(names)
    watched,auction_left = set(),list(sorted(names))
    next_watch = next_pool = next_frame = 0
    pool_job = probe = None
    old_stats = old.get("metrics",{})
    pending_events = [e for e in reversed(old["events"]) if 0<=time.time()-e["stamp"]<=10]
    close_pools = dict(old.get("closePools",{}))
    start = old.get("started") or time.time()
    last_source = None
    with ThreadPoolExecutor(2,thread_name_prefix="radar-io") as executor:
        try:
            while not parent or os.getppid()==parent:
                now = dt.datetime.now(SHANGHAI)
                if now.date()!=day or (not close_only and now.time()>=dt.time(15,4)):
                    break
                mode = "close" if close_only else phase(now)
                if not close_only and books.feed.tdx is None and probe is None and time.monotonic()>=books.reconnect:
                    probe = executor.submit(books.connect)
                if probe is not None and probe.done():
                    probe.result()
                    probe = None
                if mode=="idle":
                    time.sleep(.5)
                    continue
                ts,mono = now.timestamp(),time.monotonic()
                if mono>=next_watch:
                    watched = watch_set(db,stamp,excluded)
                    next_watch = mono+12
                if pool_job is None and mono>=max(next_pool,source.until):
                    pool_job = executor.submit(pull_pools,source,day)
                    next_pool = mono+18
                completed_pull = pool_job is not None and pool_job.done()
                if completed_pull:
                    for kind,end,entries in pool_job.result():
                        at_close = dt.datetime.fromtimestamp(end,SHANGHAI).time()>=dt.time(15)
                        radar.pool(kind,entries,end,closing=at_close,source="盘后补录·东财" if close_only else "东财")
                        if at_close:
                            close_pools[kind]=True
                    pool_job = None
                batch = []
                if not close_only:
                    if mode=="auction":
                        batch,auction_left = auction_left[:BATCH],auction_left[BATCH:]
                    else:
                        batch = ring.batch(mono,radar.hot|watched,books.feed.tdx is not None)
                if batch:
                    for q in books.batch(batch,day):
                        radar.quote(q,time.time(),closing=mode=="close")
                        last_source=q["source"]
                    if mode=="auction":
                        for symbol in batch:
                            ring.due[symbol]=time.monotonic()+(3 if books.feed.tdx else 15)
                wall = time.time()
                if time.monotonic()>=next_frame or (close_only and completed_pull):
                    received=max([*radar.polled.values(),*(q["received"] for q in radar.quotes.values())],default=wall)
                    frame = radar.snapshot(received)
                    frame.update(ready=bool(radar.quotes or radar.polled),started=start,closePools=close_pools,
                                 sources={"universe":note,"books":last_source or "等待盘口"},
                                 status=("盘后补录" if close_only and old.get("status") in (None,"盘后补录") else "收盘核验" if mode=="close" else "盘中采集"),
                                 poolCooldown=max(0,round(source.until-time.monotonic())))
                    if frame["ready"]:
                        if close_only and completed_pull:
                            archive = db.execute("SELECT payload FROM session WHERE day=?", (stamp,)).fetchone()
                            if archive:
                                add_close_groups(frame, json.loads(archive[0]))
                        messages = notices(frame,pending_events+radar.events,old_stats,watched) if mode=="trade" else ()
                        flush(db,radar,frame,messages)
                        old_stats=frame["metrics"]
                        pending_events.clear()
                    next_frame=time.monotonic()+2
                elif radar.events:
                    # Keep the immediate event write cheap. Score sectors once per published frame.
                    pending_events.extend(radar.events)
                    flush(db,radar)
                if close_only and completed_pull:
                    if not radar.polled:
                        raise RuntimeError("当日东财收盘池尚不可用")
                    return
                time.sleep(.035 if batch else .12)
        finally:
            with suppress(Exception):
                if books.feed.tdx:
                    books.feed.tdx.close()
            books.feed.http.close()
            source.http.close()


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",type=Path,default=DATABASE)
    parser.add_argument("--parent",type=int)
    parser.add_argument("--close-snapshot",action="store_true",help="仅采当日收盘池，记录实际取得时间")
    args=parser.parse_args(argv)
    now=dt.datetime.now(SHANGHAI)
    if args.close_snapshot and now.time()<dt.time(15):
        parser.error("15:00 后才能补录收盘池")
    try:
        with database_lock(args.db,"limit-radar"),closing(open_database(args.db)) as db:
            run_day(args.db,db,now.date(),parent=args.parent,close_only=args.close_snapshot)
    except BlockingIOError:
        LOG.info("同一数据库已有雷达运行")


def supervise(path,stop):
    proc = None
    next_start = 0
    try:
        while not stop.is_set():
            now=dt.datetime.now(SHANGHAI)
            window = now.weekday()<5 and dt.time(9,18)<=now.time()<dt.time(15,4)
            if window and (proc is None or proc.poll() is not None) and time.monotonic()>=next_start:
                proc=subprocess.Popen([sys.executable,"-m","market_ladder","limit-radar","--db",str(path.resolve()),
                                       "--parent",str(os.getpid())],cwd=ROOT)
                next_start=time.monotonic()+90
            stop.wait(2)
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
