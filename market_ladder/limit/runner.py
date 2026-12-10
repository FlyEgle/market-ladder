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

from market_ladder.core.retention import decode_archive
from market_ladder.core.db import open_database
from market_ladder.core.locks import database_lock
from market_ladder.core.settings import read_excluded_codes
from market_ladder.feeds.limit_radar import BATCH, POOLS, EastPools, MarketBooks, ScanRing
from market_ladder.feeds.market import SHANGHAI
from market_ladder.limit.alerts import notices
from market_ladder.limit.engine import Radar
from market_ladder.limit.store import add_close_groups, flush
from market_ladder.limit.store import report, restore
from market_ladder.limit.universe import context, formal_floor_risks
from market_ladder.paths import DATABASE, EXCLUDED_STOCKS, ROOT
from market_ladder.review.attention import sample_close_heat
from market_ladder.watch.adjustments import read_pool

LOG = logging.getLogger("limit-radar")
CLOSE_END = dt.time(15, 5, 1)  # Include the entire 15:05:00 exchange second.


def phase(now):
    t = now.time()
    if dt.time(9,25,5)<=t<dt.time(9,29,55):
        return "auction"
    if dt.time(9,29,55)<=t<=dt.time(11,30) or dt.time(13)<=t<dt.time(14,57):
        return "trade"
    if dt.time(14,57)<=t<dt.time(15):
        return "closing_auction"
    if dt.time(15)<=t<CLOSE_END:
        return "close"
    return "idle"


def watch_set(db,day,excluded):
    pool = read_pool(db,excluded,target=day)
    return {r["symbol"] for r in (pool or {}).get("stocks",())}


def pull_pools(source,day):
    updates = []
    for kind in POOLS:
        try:
            started = time.time()
            rows = source.fetch(kind,day)
            updates.append((kind,started,time.time(),rows))
        except (RuntimeError,OSError,ValueError,TypeError,AttributeError) as exc:
            LOG.debug("%s: %s",kind,type(exc).__name__)
            if time.monotonic()<source.until:
                break
    return updates


def run_day(path,db,day,*,parent=None,close_only=False):
    excluded = read_excluded_codes(EXCLUDED_STOCKS)
    data = context(db,path.parent/"provider",day,excluded)
    if data is None:
        return 76
    names,groups,previous,note,verified,floor_meta,*rotation = data
    stamp = day.isoformat()
    old = report(db,stamp)
    radar = Radar(stamp,names,groups,previous,floor_meta)
    if rotation:
        radar.baskets, radar.market_medians = rotation
    restore(db,radar)
    source, books = EastPools(),MarketBooks(path.parent/"provider",verify_names=not verified)
    ring = ScanRing(names)
    watched,auction_left = set(),list(sorted(names))
    next_risk = next_watch = next_pool = next_frame = 0
    pool_job = probe = None
    old_stats = old.get("metrics",{})
    pending_events = [e for e in reversed(old["events"]) if 0<=time.time()-e["stamp"]<=10]
    close_pools = dict(old.get("closePools",{}))
    start = old.get("started") or time.time()
    last_source = None
    heat_sampled = False

    def publish(mode, completed_pull=False):
        nonlocal old_stats
        if not (radar.quotes or radar.polled):
            return
        received = max([*radar.polled.values(), *(q["received"] for q in radar.quotes.values())])
        frame = radar.snapshot(received)
        frame.update(ready=True, started=start, closePools=close_pools,
                     sources={"universe":note,"books":last_source or (old.get("sources",{}).get("books") if close_only else None) or "等待盘口"},
                     quoteEngine=old.get("quoteEngine") if close_only else books.status(),
                     status=("盘后补录" if close_only and old.get("status") in (None,"盘后补录") else "收盘核验" if mode=="close" else "盘中采集"),
                     poolCooldown=max(0,round(source.until-time.monotonic())))
        if close_only and completed_pull:
            archive = db.execute("SELECT payload FROM session WHERE day=?", (stamp,)).fetchone()
            if archive:
                add_close_groups(frame, decode_archive(db, archive[0]))
        messages = notices(frame, pending_events+radar.events, old_stats, watched) if mode=="trade" else ()
        flush(db,radar,frame,messages)
        old_stats = frame["metrics"]
        pending_events.clear()

    with ThreadPoolExecutor(2,thread_name_prefix="radar-io") as executor:
        try:
            while not parent or os.getppid()==parent:
                now = dt.datetime.now(SHANGHAI)
                if now.date()!=day or (not close_only and now.time()>=CLOSE_END):
                    break
                mode = phase(now)
                if mode == "close" and not heat_sampled:
                    heat_sampled = True
                    try:
                        sample_close_heat(db, stamp)
                    except Exception as exc:
                        LOG.warning("同花顺日榜采样失败（%s），继续收盘核验", type(exc).__name__)
                if close_only:
                    mode = "close"
                if not close_only and books.feed.tdx is None and probe is None and time.monotonic()>=books.reconnect:
                    probe = executor.submit(books.connect)
                if probe is not None and probe.done():
                    probe.result()
                    probe = None
                if mode in ("idle","closing_auction"):
                    # Flush the last continuous-session frame before lunch or the closing auction.
                    if pending_events and (radar.quotes or radar.polled):
                        publish("trade")
                    time.sleep(.5)
                    continue
                ts,mono = now.timestamp(),time.monotonic()
                if mono>=next_watch:
                    regular = watch_set(db,stamp,excluded)
                    watched = regular | {s for s, in db.execute("SELECT symbol FROM limit_radar_seat WHERE day=?", (stamp,))}
                    risks = radar.floor_risks
                    if mono >= next_risk:
                        risks = formal_floor_risks(db, now)
                        next_risk = mono + 60
                    radar.update_floor_identity(regular, risks)
                    next_watch = mono+12
                if pool_job is None and mono>=max(next_pool,source.until):
                    pool_job = executor.submit(pull_pools,source,day)
                    next_pool = mono+18
                completed_pull = pool_job is not None and pool_job.done()
                if completed_pull:
                    for kind,started,end,entries in pool_job.result():
                        ended = dt.datetime.fromtimestamp(end,SHANGHAI)
                        if mode == "trade" and phase(ended) != "trade":
                            continue
                        at_close = ended.time() >= dt.time(15)
                        if (mode == "close" or at_close) and dt.datetime.fromtimestamp(started,SHANGHAI).time() < dt.time(15):
                            continue
                        radar.pool(kind,entries,end,closing=at_close,source="盘后补录·东财" if close_only else "东财")
                        if at_close:
                            close_pools[kind]=True
                    pool_job = None
                batch = []
                if not close_only:
                    if mode=="auction":
                        width = 2 * BATCH if books.parallel else BATCH
                        batch,auction_left = auction_left[:width],auction_left[width:]
                    else:
                        core = watched | radar.rows.keys() | radar.floor_rows.keys() | radar.provider_down | radar.down
                        batch = ring.batch(mono, radar.hot, books.feed.tdx is not None, core)
                        if len(batch) == BATCH and books.parallel:
                            # Ask the same ring for already-due work. Never advance its clock.
                            batch += ring.batch(mono, radar.hot, True, core)
                if batch:
                    for q in books.batch(batch,day):
                        received = time.time()
                        if mode == "trade" and phase(dt.datetime.fromtimestamp(received,SHANGHAI)) != "trade":
                            continue
                        radar.quote(q,received,closing=mode=="close")
                        last_source=q["source"]
                    for symbol in batch:
                        # The paced Tencent request may start later than ring selection.
                        # Preserve its actual per-symbol deadline to avoid skipping every other poll.
                        deadline = books.tencent_next.get(symbol, 0) if books.feed.tdx is None else 0
                        if mode == "auction":
                            ring.due[symbol] = time.monotonic() + (3 if books.feed.tdx else 15)
                        ring.due[symbol] = max(ring.due.get(symbol, 0), deadline)
                if time.monotonic()>=next_frame or (close_only and completed_pull):
                    publish(mode, completed_pull)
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
            books.stop.set()
            executor.shutdown(wait=True, cancel_futures=True)
            books.close()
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
            result = run_day(args.db,db,now.date(),parent=args.parent,close_only=args.close_snapshot)
            if result:
                raise SystemExit(result)
    except BlockingIOError:
        LOG.info("同一数据库已有雷达运行")


def supervise(path,stop):
    proc = None
    next_start = 0
    launched_day = skipped_day = None
    try:
        while not stop.is_set():
            now=dt.datetime.now(SHANGHAI)
            window = now.weekday()<5 and dt.time(9,18)<=now.time()<CLOSE_END
            if proc is not None:
                status = proc.poll()
                if status is not None:
                    if status == 76:
                        skipped_day = launched_day
                    proc = None
            if window and now.date() != skipped_day and proc is None and time.monotonic()>=next_start:
                launched_day = now.date()
                proc=subprocess.Popen([sys.executable,"-m","market_ladder","limit-radar","--db",str(path.resolve()),
                                       "--parent",str(os.getpid())],cwd=ROOT)
                next_start=time.monotonic()+90
            stop.wait(2)
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
