"""Run the local intraday monitor for the exact trading date in the observation pool."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing, suppress
from queue import Empty, Queue
from threading import Event, Thread
from types import SimpleNamespace


from market_ladder.core.locks import database_lock
from market_ladder.watch import holdings
from market_ladder.sprite.preopen import PreopenWarmup
from market_ladder.core.settings import read_excluded_codes
from market_ladder.core.time_utils import segment
from market_ladder.paths import EXCLUDED_STOCKS
from market_ladder.review.close_inputs import preferred_tdx
from market_ladder.sprite.preparation import archive_calendar, archive_tencent, warm_references
from market_ladder.core.models import Snapshot
from market_ladder.sprite.resonance import IndexQuote, IndexTape, RESONANCE, SectorTape, classify_auction
from market_ladder.feeds.market import SHANGHAI, api_rows, bao_connection
from market_ladder.sprite.feishu import configuration, sending_enabled
from market_ladder.watch.adjustments import WATCH_POOL_LIMIT, read_pool
from market_ladder.limit.seats import extend_pool
from market_ladder.sprite.alerts import AlertWorker, auction_card
from market_ladder.feeds.live import QuotesFeed, restore_primary
from market_ladder.sprite.tick_writer import TickWriter
from market_ladder.sprite.engine import Tape
from market_ladder.sprite.store import (
    delivery_status,
    history,
    open_store,
    queue_alerts,
    read_auction,
    recent_events,
    references,
    write_bars,
    write_event,
    index_record,
    tick_record,
    write_frames,
)

LOG = logging.getLogger("sprite")
POOL_CHECK_SECONDS = 6


def poll_interval(engine):
    if engine["active"] == "eltdx" and engine["primaryStocks"] > 0 and not engine["failures"]:
        return 2
    return 3


def load_pool(db, day, *, with_holdings=True):
    excluded = read_excluded_codes(EXCLUDED_STOCKS)
    pool = read_pool(db, excluded, target=day.isoformat())
    if pool and len(pool["stocks"]) > WATCH_POOL_LIMIT:
        raise RuntimeError(f"观察池超过 {WATCH_POOL_LIMIT} 只监控上限，请先移出旧票")
    pool = extend_pool(db,pool,day.isoformat(),excluded)
    if with_holdings:
        pool = holdings.merge(db,pool,day)
    if not pool or not pool["stocks"]:
        raise RuntimeError(f"{day} 没有可监控的观察池")
    if len({row["symbol"] for row in pool["stocks"]}) != len(pool["stocks"]):
        raise RuntimeError("观察池证券代码重复")
    return pool


def pool_revision(pool):
    return hashlib.sha256(json.dumps(pool, ensure_ascii=False, sort_keys=True).encode()).digest() if pool else None


def current_view(db, pool, day, phase):
    if not pool:
        return {"phase": phase, "day": day, "rows": [], "events": [], "sectors": []}
    stocks = {row["symbol"]: row for row in pool["stocks"]}
    ref, coverage = references(db, stocks, day)
    snapshots = {}
    for symbol, stamp, source, price, amount, shares, upper in db.execute(
        "SELECT symbol,stamp,source,price,amount,shares,upper FROM sprite_ticks WHERE day=? ORDER BY stamp", (day,)
    ):
        if symbol in stocks:
            snapshots[symbol] = Snapshot(symbol, stamp, price, amount, shares, upper, source)
    return {"phase": phase, "day": day, "poolSource": pool["sourceDate"], "issues": pool["issues"],
            "sectors": pool["sectors"], "rows": display_rows(stocks, snapshots, ref, coverage),
            "events": display_events(recent_events(db, day), stocks), "auction":read_auction(db,day),
            "delivery": delivery_status(db, day),
            "index": archived_index(db,day)}


def archived_index(db, day):
    tape = IndexTape()
    for stamp, source, price, amount, reference in db.execute(
        "SELECT stamp,source,price,amount,reference FROM sprite_index WHERE day=? ORDER BY stamp", (day,)
    ):
        tape.ingest(IndexQuote(stamp,price,amount,reference,source))
    return tape.state


def display_events(events, stocks):
    return [{**event, "name": stocks[event["symbol"]]["name"]}
            for event in events if event["symbol"] in stocks]


def display_rows(stocks, latest, ref, coverage, tape=None):
    rows = []
    for symbol, stock in stocks.items():
        p = latest.get(symbol)
        rolling, multiple = tape.rolling(p) if tape and p else (None, None)
        anchor = p.reference if p and p.reference else stock["close"]
        rows.append({"code": stock["code"], "name": stock["name"], "symbol": symbol, "tags": stock["tags"],
                     "history": coverage.get(symbol, {}).get("fullDays", 0),
                     "baselineSource": coverage.get(symbol, {}).get("source"), "ready": bool(ref.get(symbol, ({}, {}))[0]),
                     "reference": anchor, "rolling": rolling, "multiple": multiple,
                     "speed": tape.speed(p,30) if tape and p else None, "role":stock.get("primaryRole"),
                     "advance":stock.get("advance"), "swapSurvivor":stock.get("swapSurvivor"), "pinned":stock.get("pinned"),
                     "lhb":stock.get("lhb"), "catalystReason":stock.get("catalystReason"),
                     "quote": ({"time": p.sample_time, "marketTime": p.timestamp, "price": p.price,
                                "vwap": p.vwap, "amount": p.amount,
                                "upper": p.upper, "previous": p.reference, "high": p.day_high, "source": p.source, "change": (p.price / anchor - 1) * 100 if anchor else None}
                               if p else None)})
    return rows


def replace_subscriptions(stocks, latest, pool, feed, tape, sector_tape, worker):
    updated = {row["symbol"]: row for row in pool["stocks"]}
    added = updated.keys() - stocks.keys()
    for symbol in stocks.keys() - updated.keys():
        latest.pop(symbol, None)
        tape.builder.pop(symbol, None)
        tape.ticks.pop(symbol, None)
        tape.clamped_raw.pop(symbol, None)
        tape.minutes.pop(symbol, None)
        tape.holding_peaks.pop(symbol, None)
        tape.holding_above.discard(symbol)
        tape.touched.discard(symbol)
        tape.opened.discard(symbol)
    for symbol in stocks.keys() & updated.keys():
        if stocks[symbol].get("holding") != updated[symbol].get("holding"):
            tape.holding_peaks.pop(symbol,None)
            tape.holding_above.discard(symbol)
    stocks.clear()
    stocks.update(updated)
    feed.replace_stocks(pool["stocks"])
    tape.stocks = updated
    sector_tape.groups = SectorTape.tracked_groups(pool["sectors"])
    for key, hits in tuple(sector_tape.hits.items()):
        if key not in sector_tape.groups:
            del sector_tape.hits[key]
            continue
        group = sector_tape.groups[key]
        sector_tape.hits[key] = {symbol: event for symbol, event in hits.items() if symbol in group["codes"]}
    # Pending cards may still need names from the previous membership.
    worker.stocks = {**worker.stocks, **updated}
    return added


def run(db, args, pool, *, view):
    day = args.day.isoformat()
    now = dt.datetime.now(SHANGHAI)
    if now.date() != args.day or now.time() >= dt.time(15, 5):
        raise RuntimeError("盘中模式使用北京时间当天的池，请在 15:05 前启动")
    def channel():
        return configuration(args.db) if sending_enabled(args.db, default=args.send) else (None, "")

    stocks = {row["symbol"]: row for row in pool["stocks"]}
    if not db.execute("SELECT 1 FROM sprite_sessions WHERE day=?", (day,)).fetchone():
        try:
            bs = bao_connection()
            try:
                archive_calendar(db, bs, (args.day - dt.timedelta(days=165)).isoformat(), day)
            finally:
                with suppress(Exception):
                    bs.logout()
        except (RuntimeError, OSError) as error:
            LOG.warning("本次未能更新交易日历，继续采集行情：%s", type(error).__name__)
    ref, coverage = {}, {}
    events = recent_events(db, day)
    cooldowns = {}
    for symbol, kind, stamp in db.execute("SELECT symbol,kind,MAX(stamp) FROM sprite_events WHERE day=? GROUP BY symbol,kind", (day,)):
        cooldowns[(symbol, kind)] = stamp
    tape = Tape(pool["stocks"], ref, cooldowns.items())
    sector_tape = SectorTape(pool["sectors"])
    for event in reversed(events):
        if event["kind"]==RESONANCE:
            sector_tape.last[event["sector"]] = event["time"]
        elif now.timestamp()-event["time"] <= 180:
            sector_tape.ingest(event)
    index_tape = IndexTape()
    feed = QuotesFeed(pool["stocks"], source=args.source)
    auction = read_auction(db, day)
    auction_samples = {}
    prepared = Queue()
    reference_updates = Queue()
    stop_setup = Event()
    history_task = None
    probe = None
    next_probe = 0
    probe_delay = 30
    afternoon_probe = False
    revision = pool_revision(pool)
    def prepare_history(symbols):
        try:
            try:
                with database_lock(args.db, "minute-history"):
                    if stop_setup.is_set():
                        return
                    warm_references(args, symbols, reference_updates, stop_setup)
            except BlockingIOError:
                # A late pre-open job may still be collecting. Publish existing slots immediately.
                with closing(open_store(args.db)) as local:
                    reference_updates.put(references(local, symbols, day))
                while not stop_setup.wait(.25):
                    try:
                        with database_lock(args.db, "minute-history"):
                            warm_references(args, symbols, reference_updates, stop_setup)
                        break
                    except BlockingIOError:
                        continue
        except (RuntimeError, OSError, ValueError, sqlite3.Error) as error:
            LOG.warning("分钟基准预热暂不可用：%s", type(error).__name__)

    def probe_primary(current=None):
        client = None
        try:
            client = restore_primary(args.db.parent / "provider", preferred_tdx(args.tdx), current,
                                     engine=feed.engine, stop=stop_setup)
        except (OSError, RuntimeError, ValueError) as error:
            LOG.warning("通达信测速失败：%s", type(error).__name__)
        finally:
            if stop_setup.is_set() and client:
                with suppress(Exception):
                    client.close()
            else:
                prepared.put(client)

    LOG.info("%s 观察池 %s 只；%s；%s", day, len(stocks), feed.engine if feed.engine != "off" else "腾讯",
             "发送飞书" if channel()[0] else "仅生成飞书预览")
    latest = {}
    max_wait = time.monotonic() + args.seconds if args.seconds else float("inf")
    next_log = 0
    next_pool_check = time.monotonic() + POOL_CHECK_SECONDS
    pending_history = set(stocks)
    stats = {"polls": 0, "ticks": 0, "maxCoverage": 0, "fullPolls": 0, "emptyPolls": 0, "sources": {}}
    status = {"day": day, "poolSource": pool["sourceDate"], "issues": pool["issues"], "sectors": pool["sectors"]}
    worker = AlertWorker(args.db, day, pool["stocks"], channel=channel)
    tick_writer = None
    try:
        filename = db.execute("PRAGMA database_list").fetchone()[2]
        if filename:  # A private :memory: database cannot be shared by a writer connection.
            tick_writer = TickWriter(filename)
        while time.monotonic() < max_wait:
            started = time.monotonic()
            if not args.seconds and started >= next_pool_check:
                try:
                    current_pool = load_pool(db, args.day)
                except RuntimeError:
                    current_pool = None
                new_revision = pool_revision(current_pool)
                if new_revision != revision:
                    if current_pool is None:
                        return False
                    pool, revision = current_pool, new_revision
                    LOG.info("检测到观察池更新，热更新 %s 只订阅", len(pool["stocks"]))
                    pending_history.update(replace_subscriptions(stocks, latest, pool, feed, tape, sector_tape, worker))
                    pending_history.intersection_update(stocks)
                    auction_samples = {symbol: row for symbol, row in auction_samples.items() if symbol in stocks}
                    status.update(poolSource=pool["sourceDate"], issues=pool["issues"], sectors=pool["sectors"])
                next_pool_check = started + POOL_CHECK_SECONDS
            while not reference_updates.empty():
                new_ref, new_coverage = reference_updates.get_nowait()
                ref, coverage = {**ref, **new_ref}, {**coverage, **new_coverage}
                tape.references = ref
            now = dt.datetime.now(SHANGHAI)
            if now.date() != args.day:
                # After overnight sleep, let the supervisor load the new day's pool.
                return False
            wall = now.time()
            if wall >= dt.time(15, 5):
                if not args.seconds:
                    archive_tencent(db, stocks, closed_through=day)
                break
            try:
                client = prepared.get_nowait()
            except Empty:
                pass
            else:
                probe = None
                if client is not None:
                    feed.tdx = client
                    feed.tdx_errors = 0
                    probe_delay = 30
                else:
                    next_probe = started + probe_delay
                    probe_delay = min(300, probe_delay * 2)
            before_open = dt.time(9, 20) <= wall < dt.time(9, 30)
            before_afternoon = dt.time(12, 58) <= wall < dt.time(13)
            if before_afternoon and not afternoon_probe and probe is None and feed.engine != "off":
                afternoon_probe = True
                current, feed.tdx = feed.tdx, None
                probe = Thread(target=probe_primary, args=(current,), daemon=True, name="午盘通达信探活")
                probe.start()
            can_warm = wall < dt.time(9, 23) or wall >= dt.time(9, 30)
            if (feed.engine != "off" and feed.tdx is None and probe is None and started >= next_probe
                    and (before_open or before_afternoon or segment(now.timestamp()))
                    and (feed.engine == "eltdx" or before_afternoon or history_task is None or not history_task.is_alive())):
                probe = Thread(target=probe_primary, daemon=True, name="通达信测速")
                probe.start()
            if pending_history and can_warm and (history_task is None or not history_task.is_alive()):
                history_task = Thread(target=prepare_history, args=(tuple(sorted(pending_history)),),
                                      daemon=True, name="分钟基准预热")
                pending_history.clear()
                history_task.start()
            if auction is None and dt.time(9,25,10)<=wall<dt.time(9,30):
                auction_stocks = [r for r in stocks.values() if not r.get("holdingOnly")]
                captured = classify_auction(auction_stocks,feed.auction(),args.day.strftime("%Y%m%d")) if auction_stocks else []
                auction_samples.update((row["symbol"],row) for row in captured)
                if auction_stocks and (len(auction_samples)==len(auction_stocks) or (wall>=dt.time(9,25,25) and auction_samples) or wall>=dt.time(9,29,48)):
                    auction={"day":day,"captured":now.isoformat(timespec="seconds"),"expected":len(auction_stocks),
                             "rows":sorted(auction_samples.values(),key=lambda row:(row["label"]=="观察",-abs(row["gap"]),row["code"]))}
                    with db:
                        saved = db.execute("INSERT OR IGNORE INTO sprite_auction VALUES(?,?)",
                                           (day, json.dumps(auction, ensure_ascii=False)))
                        if saved.rowcount:
                            queue_alerts(db, day, [{"id": "auction:" + day, "card": auction_card(auction)}])
                    worker.wake.set()
            had_primary = feed.tdx is not None
            points = feed.poll() if segment(now.timestamp()) else []
            if had_primary and feed.tdx is None:
                next_probe = time.monotonic() + 30
                probe_delay = 60
            new = []
            if segment(now.timestamp()):
                stats["polls"] += 1
                stats["maxCoverage"] = max(stats["maxCoverage"], len(points))
                stats["fullPolls"] += len(points) == len(stocks)
                stats["emptyPolls"] += not points
            ticks, bars, signals = [], [], []
            index_row = None
            if segment(now.timestamp()) and feed.index:
                index_row = index_record(day, feed.index)
                index_tape.ingest(feed.index)
            for point in points:
                prior = latest.get(point.symbol)
                if prior and point.sample_time <= prior.sample_time:
                    continue
                latest[point.symbol] = point
                if row := tick_record(day, point, previous=prior):
                    ticks.append(row)
                stats["ticks"] += 1
                stats["sources"][point.source] = stats["sources"].get(point.source, 0) + 1
                bar, candidates = tape.ingest(point)
                if bar:
                    bars.append((point.symbol, bar))
                signals.extend(candidates)

            if tick_writer and not (bars or signals):
                tick_writer.submit(ticks, index_row)
            elif ticks or index_row or bars or signals:
                # Finish older ordinary frames BEFORE taking the SQLite write lock.
                # The signal, its tick, minute close and alert outbox commit together.
                if tick_writer:
                    tick_writer.flush()
                with db:
                    write_frames(db, [(ticks, index_row)])
                    for symbol, bar in bars:
                        write_bars(db, symbol, 1, [(day, bar)])
                    for event in signals:
                        index = index_tape.state
                        if not event.get("holdingRisk") and event["kind"] != "回封跌停警示" and index.get("resonant") and abs(index["time"]-event["time"])<=12:
                            event["indexResonance"]=True
                        if write_event(db, day, event):
                            new.append(event)
                            if event.get("holdingRisk") or stocks[event["symbol"]].get("radarFloor"):
                                continue
                            for pulse in sector_tape.ingest(event):
                                if write_event(db,day,pulse):
                                    new.append(pulse)
                    if new:
                        queue_alerts(db, day, new)
            if new:
                events = (list(reversed(new)) + events)[:100]
                worker.wake.set()
            if segment(now.timestamp()):
                phase = "监控中" if points else "行情暂不可用"
            else:
                phase = "等待 09:25 竞价" if wall < dt.time(9, 30) else "休市等待"
            engine = feed.engine_status(next_probe - started, probe is not None)
            minutes = tape.open_minutes()
            if tick_writer:
                tick_writer.overlay(minutes)
            view[0] = {**status, "phase":phase,
                       "updated": now.timestamp(), "latency": feed.round_trip, "fresh": len(points),
                       "priority": "通达信" if feed.tdx else "腾讯",
                       "quoteEngine": engine,
                       "rows": display_rows(stocks, latest, ref, coverage, tape),
                       "events": display_events(events, stocks), "index":index_tape.state, "auction":auction,
                       "delivery": delivery_status(db, day), "_liveMinutes": minutes}
            if notify := getattr(view, "notify", None):
                notify()
            if time.monotonic() >= next_log and stats["polls"]:
                LOG.info("快照 %s/%s，轮询 %s ms，累计新快照 %s", len(points), len(stocks), feed.round_trip, stats["ticks"])
                next_log = time.monotonic() + 60
            interval = poll_interval(engine) if points else 3
            next_poll = min(started + interval, max_wait)
            if auction is None and wall<dt.time(9,25,10):
                deadline=dt.datetime.combine(args.day,dt.time(9,25,10),SHANGHAI).timestamp()
                next_poll=min(next_poll,time.monotonic()+max(0,deadline-time.time()))
            time.sleep(max(0,next_poll-time.monotonic()))
    finally:
        stop_setup.set()
        try:
            for task in (history_task, probe):
                if task is not None and task.is_alive():
                    task.join(timeout=5)
            feed.close()
            with suppress(Exception):
                prepared.get_nowait().close()
        finally:
            try:
                if tick_writer:
                    tick_writer.close()
            finally:
                worker.close()
    LOG.info("盘中实测汇总 %s", json.dumps(stats, ensure_ascii=False))
    if args.output:
        args.output.write_text(json.dumps({"stats": stats, "state": {key: value for key, value in view[0].items() if key != "_liveMinutes"}}, ensure_ascii=False, indent=2), encoding="utf-8")


def start_monitor(db, args, pool, view):
    binary = shutil.which("caffeinate")
    awake = subprocess.Popen([binary, "-i"]) if binary else None
    try:
        return run(db, args, pool, view=view)
    finally:
        if awake is not None:
            if awake.poll() is None:
                awake.terminate()
            awake.wait()


def supervise(db, args, view, pinned_day):
    preopen = PreopenWarmup()
    finished = None
    idle_sender = None
    snapshot_key = None
    retry_day = None
    retry_at = 0
    retry_delay = 5
    try:
        while True:
            now = dt.datetime.now(SHANGHAI)
            active_day = pinned_day or now.date()
            if retry_day != active_day:
                retry_day, retry_at, retry_delay = active_day, 0, 5
            if time.monotonic() < retry_at:
                time.sleep(3)
                continue
            try:
                try:
                    pool = load_pool(db, active_day)
                except RuntimeError:
                    pool = None
                radar_only = (args.command=="run" and not pool and active_day==now.date()
                              and dt.time(9,25)<=now.time()<dt.time(15,5))
                if radar_only and idle_sender is None:
                    def destination():
                        return configuration(args.db) if sending_enabled(args.db,default=args.send) else (None,"")
                    idle_sender = AlertWorker(args.db,active_day.isoformat(),[],channel=destination)
                elif not radar_only and idle_sender is not None:
                    idle_sender.close()
                    idle_sender = None
                key = (active_day, pool_revision(pool))
                warmed = preopen.poll(args, now, pool)
                if warmed or snapshot_key != key:
                    phase = "等待监控时段" if pool else "等待今日观察池"
                    if args.command == "serve" or active_day != now.date():
                        phase = "离线回看" if pool else phase
                    elif now.time() >= dt.time(15, 5):
                        phase = "收盘回看"
                    view[0] = current_view(db, pool, active_day.isoformat(), phase)
                    if notify := getattr(view, "notify", None):
                        notify()
                    snapshot_key = key
                if (args.command == "run" and pool and active_day == now.date() and finished != active_day
                        and dt.time(9,20) <= now.time() < dt.time(15,5)):
                    if start_monitor(db, SimpleNamespace(**{**vars(args), "day": active_day}), pool, view) is False:
                        snapshot_key = None
                        continue
                    view[0] = {**view[0], "phase": "已结束监控", "fresh": 0}
                    if notify := getattr(view, "notify", None):
                        notify()
                    finished = active_day
            except (RuntimeError, OSError, ValueError, sqlite3.Error) as error:
                retry_at = time.monotonic() + retry_delay
                LOG.warning("监控暂不可用，%s 秒后重试：%s", retry_delay, type(error).__name__)
                view[0] = {**view[0], "phase": "监控等待重试", "fresh": 0}
                if notify := getattr(view, "notify", None):
                    notify()
                retry_delay = min(60, retry_delay * 2)
            time.sleep(3)
    finally:
        if idle_sender is not None:
            idle_sender.close()
