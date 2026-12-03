"""Run the local intraday monitor for the exact trading date in the observation pool."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import logging
import shutil
import sqlite3
import subprocess
import time
import webbrowser
from contextlib import closing, suppress
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from types import SimpleNamespace

import requests

from dashboard import EXCLUDED_STOCKS, preferred_tdx, read_excluded_codes
from dragon import IndexQuote, IndexTape, RESONANCE, SectorTape, classify_auction
from market_data import SHANGHAI, api_rows, bao_connection
from notify import configuration, sending_enabled
from observation import WATCH_POOL_LIMIT, read_pool
from sprite_alerts import AlertWorker, auction_card
from sprite_feeds import QuotesFeed, bao_history, connect_best, restore_primary, tdx_history, tencent_history
from sprite_signals import Snapshot, Tape, bar_segment, baseline, segment, signal, slow_signal
from sprite_store import (LIVE_SLOTS, dates_before, delivery_status, history, open_store, queue_alerts,
                          read_auction, recent_events, references, write_bars, write_event, write_index, write_tick)
from workbench import make_server

HERE = Path(__file__).resolve().parent
LOG = logging.getLogger("sprite")


def load_pool(db, day):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='observation_pool'").fetchone():
        raise RuntimeError("请先生成当天的观察池")
    pool = read_pool(db, read_excluded_codes(EXCLUDED_STOCKS), target=day.isoformat())
    if not pool or not pool["stocks"]:
        raise RuntimeError(f"{day} 没有可监控的观察池")
    if len(pool["stocks"]) > WATCH_POOL_LIMIT or len({row["symbol"] for row in pool["stocks"]}) != len(pool["stocks"]):
        raise RuntimeError(f"观察池证券代码重复或超过 {WATCH_POOL_LIMIT} 只")
    return pool


def pool_revision(pool):
    return hashlib.sha256(json.dumps(pool, ensure_ascii=False, sort_keys=True).encode()).digest() if pool else None


def archive_tencent(db, symbols, *, closed_through, stopped=None):
    written = 0
    with requests.Session() as http:
        http.headers.update({"Referer": "https://gu.qq.com/", "User-Agent": "Mozilla/5.0"})
        for symbol in symbols:
            if stopped and stopped.is_set():
                break
            try:
                rows = [(day, bar) for day, bar in tencent_history(http, symbol) if day <= closed_through]
                with db:
                    written += write_bars(db, symbol, 1, rows)
            except requests.HTTPError as error:
                code = error.response.status_code if error.response is not None else None
                LOG.warning("%s 腾讯分钟请求失败（%s）", symbol, code)
                if code in (403, 429):
                    break
            except (requests.RequestException, ValueError, KeyError, TypeError) as error:
                LOG.warning("%s 腾讯分钟数据无效（%s）", symbol, type(error).__name__)
            time.sleep(.25)
    return written


def archive_calendar(db, bs, start, end):
    dates = [row["calendar_date"] for row in api_rows(bs.query_trade_dates(start_date=start, end_date=end))
             if row["is_trading_day"] == "1"]
    with db:
        db.executemany("INSERT OR IGNORE INTO sprite_sessions VALUES(?)", ((day,) for day in dates))


def prepare(db, args, symbols, *, report=True, stopped=None):
    start = (args.day - dt.timedelta(days=165)).isoformat()
    last = (args.day - dt.timedelta(days=1)).isoformat()
    written = 0
    if args.source != "tencent":
        client = connect_best(args.db.parent / "provider", preferred_tdx(args.tdx), history=True)
        if client:
            try:
                for symbol in symbols:
                    if stopped and stopped.is_set():
                        return written
                    try:
                        rows = [(day, bar) for day, bar in tdx_history(client, symbol, 16 if args.replay_history else 6)
                                if day <= last]
                        with db:
                            written += write_bars(db, symbol, 1, rows)
                    except Exception as error:
                        LOG.warning("%s 通达信分钟历史暂缺（%s）", symbol, type(error).__name__)
            finally:
                with suppress(Exception):
                    client.close()
        else:
            LOG.warning("通达信未通过分钟数据校验")
    written += archive_tencent(db, symbols, closed_through=last, stopped=stopped)
    if stopped and stopped.is_set():
        return written
    try:
        archive_bao(db, args, symbols, start, last)
    except (RuntimeError, OSError) as error:
        LOG.warning("BaoStock 暂不可达，已保留采集结果：%s", error)
    if report:
        _, coverage = references(db, symbols, args.day.isoformat())
        LOG.info("最近 20 个交易日内完整分钟覆盖 %s/%s 只，范围 %s–%s 日",
                 sum(count == 20 for count in coverage.values()), len(symbols), min(coverage.values(), default=0),
                 max(coverage.values(), default=0))
    return written


def warm_references(args, symbols, updates, stopped):
    """Publish computed references only from this worker's own minute writes."""
    with closing(open_store(args.db)) as local_db:
        day = args.day.isoformat()
        ref, coverage = references(local_db, symbols, day)
        updates.put((ref, coverage))
        pending = [symbol for symbol in symbols if not ref.get(symbol, ({}, {}))[0]]
        if pending and not stopped.is_set():
            LOG.info("自动预热 %s 只观察股", len(pending))
            if prepare(local_db, args, pending, report=False, stopped=stopped) and not stopped.is_set():
                ref, coverage = references(local_db, pending, day)
                updates.put((ref, coverage))


def archive_bao(db, args, symbols, start, last):
    bs = bao_connection()
    try:
        archive_calendar(db, bs, start, args.day.isoformat())
        if not args.five:
            return
        trade_days = dates_before(db, args.day.isoformat())[-80:]
        pending = []
        for symbol in symbols:
            complete = {day for (day,) in db.execute("""SELECT day FROM sprite_bars
                WHERE symbol=? AND width=5 AND day BETWEEN ? AND ?
                AND slot % 5 = 0 AND (slot BETWEEN 575 AND 690 OR slot BETWEEN 785 AND 895)
                GROUP BY day HAVING COUNT(*) = 47""",
                (symbol, start, last))}
            for offset in range(0, len(trade_days), 20):
                missing = [day for day in trade_days[offset:offset + 20] if day not in complete]
                if missing:
                    pending.append((symbol, missing[0], missing[-1]))
        for i, (symbol, query_start, query_end) in enumerate(pending, 1):
            for attempt in range(2):
                try:
                    rows = list(bao_history(bs, symbol, query_start, query_end))
                    with db:
                        write_bars(db, symbol, 5, rows)
                    break
                except (RuntimeError, OSError, ValueError) as error:
                    LOG.warning("%s 5 分钟历史暂缺（%s）", symbol, type(error).__name__)
                    if attempt == 0:
                        with suppress(Exception):
                            bs.logout()
                        time.sleep(2)
                        bs = bao_connection()
            LOG.info("%s 已检查待补 5 分钟区间 %s/%s", symbol, i, len(pending))
    finally:
        with suppress(Exception):
            bs.logout()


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
                     "history": coverage.get(symbol, 0), "ready": bool(ref.get(symbol, ({}, {}))[0]),
                     "reference": anchor, "rolling": rolling, "multiple": multiple,
                     "speed": tape.speed(p,30) if tape and p else None, "role":stock.get("primaryRole"),
                     "advance":stock.get("advance"), "swapSurvivor":stock.get("swapSurvivor"), "pinned":stock.get("pinned"),
                     "lhb":stock.get("lhb"),
                     "quote": ({"time": p.sample_time, "marketTime": p.timestamp, "price": p.price,
                                "vwap": p.vwap, "amount": p.amount,
                                "upper": p.upper, "source": p.source, "change": (p.price / anchor - 1) * 100}
                               if p else None)})
    return rows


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
    feed = QuotesFeed(pool["stocks"])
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
    def prepare_history():
        try:
            warm_references(args, stocks, reference_updates, stop_setup)
        except (RuntimeError, OSError, ValueError, sqlite3.Error) as error:
            LOG.warning("分钟基准预热暂不可用：%s", type(error).__name__)

    def probe_primary(current=None):
        client = None
        try:
            client = restore_primary(args.db.parent / "provider", preferred_tdx(args.tdx), current)
        except (OSError, RuntimeError, ValueError) as error:
            LOG.warning("通达信测速失败：%s", type(error).__name__)
        finally:
            if stop_setup.is_set() and client:
                with suppress(Exception):
                    client.close()
            else:
                prepared.put(client)

    LOG.info("%s 观察池 %s 只；%s；%s", day, len(stocks), "通达信优先" if args.source!="tencent" else "腾讯",
             "发送飞书" if channel()[0] else "仅生成飞书预览")
    latest = {}
    max_wait = time.monotonic() + args.seconds if args.seconds else float("inf")
    next_log = 0
    next_pool_check = time.monotonic() + 15
    stats = {"polls": 0, "ticks": 0, "maxCoverage": 0, "fullPolls": 0, "emptyPolls": 0, "sources": {}}
    status = {"day": day, "poolSource": pool["sourceDate"], "issues": pool["issues"], "sectors": pool["sectors"]}
    worker = AlertWorker(args.db, day, pool["stocks"], channel=channel)
    try:
        while time.monotonic() < max_wait:
            started = time.monotonic()
            if not args.seconds and started >= next_pool_check:
                try:
                    current_pool = load_pool(db, args.day)
                except RuntimeError:
                    current_pool = None
                if pool_revision(current_pool) != revision:
                    LOG.info("检测到观察池更新，重新订阅")
                    return False
                next_pool_check = started + 15
            while not reference_updates.empty():
                new_ref, new_coverage = reference_updates.get_nowait()
                ref, coverage = {**ref, **new_ref}, {**coverage, **new_coverage}
                tape.references = ref
            now = dt.datetime.now(SHANGHAI)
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
                next_probe = started + probe_delay
                probe_delay = min(300, probe_delay * 2)
            before_open = dt.time(9, 20) <= wall < dt.time(9, 30)
            before_afternoon = dt.time(12, 58) <= wall < dt.time(13)
            if before_afternoon and not afternoon_probe and probe is None and args.source != "tencent":
                afternoon_probe = True
                current, feed.tdx = feed.tdx, None
                probe = Thread(target=probe_primary, args=(current,), daemon=True, name="午盘通达信探活")
                probe.start()
            can_warm = wall < dt.time(9, 23) or wall >= dt.time(9, 30)
            if (args.source != "tencent" and feed.tdx is None and probe is None and started >= next_probe
                    and (before_open or before_afternoon or segment(now.timestamp()))
                    and (before_afternoon or history_task is None or not history_task.is_alive())):
                probe = Thread(target=probe_primary, daemon=True, name="通达信测速")
                probe.start()
            if history_task is None and can_warm:
                history_task = Thread(target=prepare_history, daemon=True, name="分钟基准预热")
                history_task.start()
            if auction is None and dt.time(9,25,10)<=wall<dt.time(9,30):
                captured = classify_auction(pool["stocks"],feed.auction(),args.day.strftime("%Y%m%d"))
                auction_samples.update((row["symbol"],row) for row in captured)
                if len(auction_samples)==len(stocks) or (wall>=dt.time(9,25,25) and auction_samples) or wall>=dt.time(9,29,48):
                    auction={"day":day,"captured":now.isoformat(timespec="seconds"),"expected":len(stocks),
                             "rows":sorted(auction_samples.values(),key=lambda row:(row["label"]=="观察",-abs(row["gap"]),row["code"]))}
                    with db:
                        saved = db.execute("INSERT OR IGNORE INTO sprite_auction VALUES(?,?)",
                                           (day, json.dumps(auction, ensure_ascii=False)))
                        if saved.rowcount:
                            queue_alerts(db, day, [{"id": "auction:" + day, "card": auction_card(auction)}])
                    worker.wake.set()
            points = feed.poll() if segment(now.timestamp()) else []
            new = []
            if segment(now.timestamp()):
                stats["polls"] += 1
                stats["maxCoverage"] = max(stats["maxCoverage"], len(points))
                stats["fullPolls"] += len(points) == len(stocks)
                stats["emptyPolls"] += not points
            with db:
                if segment(now.timestamp()) and feed.index:
                    write_index(db,day,feed.index)
                    index_tape.ingest(feed.index)
                for point in points:
                    prior = latest.get(point.symbol)
                    if prior and point.sample_time <= prior.sample_time:
                        continue
                    latest[point.symbol] = point
                    write_tick(db, day, point)
                    stats["ticks"] += 1
                    stats["sources"][point.source] = stats["sources"].get(point.source, 0) + 1
                    bar, candidates = tape.ingest(point)
                    if bar:
                        write_bars(db, point.symbol, 1, [(day, bar)])
                    for event in candidates:
                        index = index_tape.state
                        if index.get("resonant") and abs(index["time"]-event["time"])<=12:
                            event["indexResonance"]=True
                        if write_event(db, day, event):
                            new.append(event)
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
            view[0] = {**status, "phase":phase,
                       "updated": now.timestamp(), "latency": feed.round_trip, "fresh": len(points),
                       "priority": "通达信" if feed.tdx else "腾讯",
                       "rows": display_rows(stocks, latest, ref, coverage, tape),
                       "events": display_events(events, stocks), "index":index_tape.state, "auction":auction,
                       "delivery": delivery_status(db, day)}
            if time.monotonic() >= next_log and stats["polls"]:
                LOG.info("快照 %s/%s，轮询 %s ms，累计新快照 %s", len(points), len(stocks), feed.round_trip, stats["ticks"])
                next_log = time.monotonic() + 60
            next_poll=min(started+3,max_wait)
            if auction is None and wall<dt.time(9,25,10):
                deadline=dt.datetime.combine(args.day,dt.time(9,25,10),SHANGHAI).timestamp()
                next_poll=min(next_poll,time.monotonic()+max(0,deadline-time.time()))
            time.sleep(max(0,next_poll-time.monotonic()))
    finally:
        stop_setup.set()
        feed.close()
        with suppress(Exception):
            prepared.get_nowait().close()
        worker.close()
    LOG.info("盘中实测汇总 %s", json.dumps(stats, ensure_ascii=False))
    if args.output:
        args.output.write_text(json.dumps({"stats": stats, "state": view[0]}, ensure_ascii=False, indent=2), encoding="utf-8")


def replay(db, args, pool):
    dates = dates_before(db, args.day.isoformat())
    report = {"targetDate": args.day.isoformat(), "poolSourceDate": pool["sourceDate"], "poolSize": len(pool["stocks"])}
    for width, count in ((1, 30), (5, 60)):
        required = LIVE_SLOTS if width == 1 else {slot for slot in LIVE_SLOTS if slot % 5 == 0}
        evaluation = dates[-count:]
        previous = dates[-(count + 20):]
        hits, stock_days, sources = [], set(), set()
        for stock in pool["stocks"]:
            symbol = stock["symbol"]
            if not previous:
                continue
            logs = history(db, symbol, width, previous[0], previous[-1])
            for day in evaluation:
                if not required <= logs.get(day, {}).keys():
                    continue
                per_min, per_window = baseline(logs, [date for date in previous if date < day], width=width)
                if not per_min:
                    continue
                stock_days.add((symbol, day))
                total_cash = total_shares = 0
                recent = []
                last_signal = {}
                date = dt.date.fromisoformat(day)
                for slot, bar in logs[day].items():
                    sources.add(bar.source)
                    total_cash += bar.amount
                    total_shares += bar.shares or 0
                    recent = (recent + [bar])[-5:]
                    if not bar_segment(slot) or not total_shares or slot <= 575:
                        continue
                    stamp = dt.datetime.combine(date, dt.time(slot // 60, slot % 60), SHANGHAI).timestamp()
                    # Use an observed close for the minute replay. Only the
                    # archived tick stream has true 60-second peak/anchor data.
                    point = Snapshot(symbol, stamp, bar.close, total_cash, total_shares, float("inf"), bar.source)
                    candidate = None
                    if width == 1:
                        candidate = slow_signal(point, recent, per_min, per_window)
                    elif ((expected := per_min.get(slot, 0)) > 0 and bar.amount >= max(10_000_000, 2 * expected)
                          and bar.close / bar.open - 1 >= .015 and bar.close >= (bar.low + bar.high) / 2
                          and bar.close >= point.vwap):
                        candidate = signal("5分钟回放近似", point, bar.amount, expected, bar.close / bar.open - 1)
                    if candidate and stamp - last_signal.get(candidate["kind"], 0) >= 300:
                        hits.append(candidate)
                        last_signal[candidate["kind"]] = stamp
        report[f"{width}m"] = {"requestedDays": count, "sampleDays": len({day for _, day in stock_days}),
                               "stockDays": len(stock_days), "coveredStocks": len({symbol for symbol, _ in stock_days}),
                               "events": hits, "sources": sorted(sources)}

    ref, _ = references(db, [row["symbol"] for row in pool["stocks"]], args.day.isoformat())
    tape = Tape(pool["stocks"], ref)
    ticks = db.execute("""SELECT symbol,stamp,price,amount,shares,upper,source FROM sprite_ticks
                         WHERE day=? ORDER BY stamp,symbol""", (args.day.isoformat(),))
    index_tape = IndexTape()
    sector_tape = SectorTape(pool["sectors"])
    index_rows = db.execute("SELECT stamp,price,amount,reference,source FROM sprite_index WHERE day=? ORDER BY stamp",
                            (args.day.isoformat(),)).fetchall()
    index_ticks = iter(index_rows)
    index_row = next(index_ticks, None)
    count = 0
    hits = []
    for row in ticks:
        if row[0] not in tape.stocks:
            continue
        while index_row is not None and index_row[0] <= row[1]:
            index_tape.ingest(IndexQuote(*index_row))
            index_row = next(index_ticks, None)
        count += 1
        _, events = tape.ingest(Snapshot(*row))
        for event in events:
            current_index = index_tape.state
            if current_index.get("resonant") and event["time"] - current_index["time"] <= 12:
                event["indexResonance"] = True
            hits.append(event)
            hits.extend(sector_tape.ingest(event))
    report["snapshot"] = {"ticks": count, "indexTicks":len(index_rows), "events": hits,
                          "withMinuteBaseline": sum(bool(item[0]) for item in ref.values())}
    report["auction"] = read_auction(db, args.day.isoformat())
    report["limitations"] = ["历史回放使用当前观察池成分，存在选样偏差",
                             "样本覆盖率以行情完整的个股交易日统计",
                             "1 分钟回放验证慢轨，腾讯分时的区间高低价由相邻采样近似",
                             "5 分钟回放用固定 5 分钟 K 线，无法验证至少 3 根 1 分钟线达标",
                             "60 秒快轨以真实高频快照回放，历史没有快照的日期无法复原"]
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    LOG.info("回放 1 分钟覆盖 %s 天，5 分钟覆盖 %s 天（%s 个股日，%s 命中），快照 %s 条",
             report["1m"]["sampleDays"], report["5m"]["sampleDays"], report["5m"]["stockDays"],
             len(report["5m"]["events"]), count)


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
    finished = None
    snapshot_key = None
    retry_day = None
    retry_at = 0
    retry_delay = 5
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
            key = (active_day, pool_revision(pool))
            if snapshot_key != key:
                phase = "等待监控时段" if pool else "等待今日观察池"
                if args.command == "serve" or active_day != now.date() or now.time() >= dt.time(15, 5):
                    phase = "离线回看" if pool else phase
                view[0] = current_view(db, pool, active_day.isoformat(), phase)
                snapshot_key = key
            if (args.command == "run" and pool and active_day == now.date() and finished != active_day
                    and dt.time(9,20) <= now.time() < dt.time(15,5)):
                if start_monitor(db, SimpleNamespace(**{**vars(args), "day": active_day}), pool, view) is False:
                    snapshot_key = None
                    continue
                view[0] = {**view[0], "phase": "已结束监控", "fresh": 0}
                finished = active_day
        except (RuntimeError, OSError, ValueError, sqlite3.Error) as error:
            retry_at = time.monotonic() + retry_delay
            LOG.warning("监控暂不可用，%s 秒后重试：%s", retry_delay, type(error).__name__)
            view[0] = {**view[0], "phase": "监控等待重试", "fresh": 0}
            retry_delay = min(60, retry_delay * 2)
        time.sleep(3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "run", "serve", "replay", "cards"))
    parser.add_argument("--db", type=Path, default=HERE / "data" / "market.sqlite3")
    parser.add_argument("--day", type=dt.date.fromisoformat)
    parser.add_argument("--tdx", help="优先测速的通达信 IP:7709")
    parser.add_argument("--source", default="auto", choices=("auto", "tencent"))
    parser.add_argument("--five", action="store_true", help="同时采集回放用的 BaoStock 5 分钟 K 线")
    parser.add_argument("--replay-history", action="store_true", help="扩大通达信翻页范围以覆盖 1 分钟回放")
    parser.add_argument("--seconds", type=int, help="分钟行情联调的运行时长（秒）")
    parser.add_argument("--port", default=8766, type=int, help="本机监控页端口，0 表示禁用")
    parser.add_argument("--open", action="store_true", help="启动后打开工作台")
    parser.add_argument("--send", action="store_true", help="读取本地配置并实际发送飞书卡片")
    parser.add_argument("--catalyst-shadow", action="store_true", help="serve 模式仅运行盘前影子池和本地页面")
    parser.add_argument("--output", type=Path, help="保存实测、回放或卡片结果")
    args = parser.parse_args()
    pinned_day = args.day
    args.day = pinned_day or dt.datetime.now(SHANGHAI).date()
    if args.catalyst_shadow and (args.command != "serve" or not args.port or pinned_day is not None or args.seconds):
        parser.error("--catalyst-shadow 需要未固定日期的 serve 模式及本地端口")
    if args.send and args.command != "run":
        parser.error("--send 只用于 run")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    with closing(open_store(args.db)) as db:
        pool = None
        if args.command in ("run", "serve") and args.port and not args.seconds:
            try:
                pool = load_pool(db, args.day)
            except RuntimeError:
                pass
        else:
            pool = load_pool(db, args.day)
        if args.command == "prepare":
            prepare(db, args, [row["symbol"] for row in pool["stocks"]])
        elif args.command == "replay":
            replay(db, args, pool)
        elif args.command == "cards":
            result = [{"state": state, "card": json.loads(raw)} for state, raw in db.execute(
                "SELECT state,payload FROM sprite_cards WHERE day=? ORDER BY stamp", (args.day.isoformat(),))]
            data = json.dumps(result, ensure_ascii=False, indent=2)
            if args.output:
                args.output.write_text(data, encoding="utf-8")
            else:
                print(data)
        else:
            launch_lock = ".catalyst-view.lock" if args.catalyst_shadow else ".sprite.lock"
            with args.db.with_suffix(launch_lock).open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("短线精灵已在运行") from None
                today = dt.datetime.now(SHANGHAI)
                can_run = (args.command == "run" and pool is not None and today.date() == args.day
                           and today.time() < dt.time(15, 5))
                phase = "正在准备行情" if can_run else "离线回看" if pool else "等待今日观察池"
                view = [current_view(db, pool, args.day.isoformat(), phase)]
                server = make_server(args.port, view, args.db, auto_refresh=args.command == "run",
                                     auto_catalyst=(args.command == "run" and pinned_day is None) or args.catalyst_shadow) if args.port else None
                if server:
                    url = f"http://127.0.0.1:{args.port}/"
                    LOG.info("统一工作台 %s", url)
                    if args.open:
                        webbrowser.open(url + ("#sprite" if can_run else ""))
                try:
                    if server and not args.seconds:
                        supervise(db, args, view, pinned_day)
                    elif can_run:
                        start_monitor(db, args, pool, view)
                    elif args.command == "run":
                        raise RuntimeError("盘中模式使用北京时间当天的池，请在 15:05 前启动")
                except KeyboardInterrupt:
                    LOG.info("工作台已停止")
                finally:
                    if server:
                        server.stop_schedule.set()
                        server.shutdown()
                        server.server_close()
                        if hasattr(server, "catalyst_scheduler"):
                            server.catalyst_scheduler.join(timeout=3)
                        server.chart_executor.shutdown(wait=False, cancel_futures=True)
                        server.details_executor.shutdown(wait=False, cancel_futures=True)
                        server.demand_executor.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError) as error:
        raise SystemExit(str(error)) from None
