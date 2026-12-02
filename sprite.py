"""Run the local intraday monitor for the exact trading date in the observation pool."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import logging
import shutil
import subprocess
import time
import webbrowser
from contextlib import closing, suppress
from pathlib import Path
from types import SimpleNamespace

import requests

from dashboard import EXCLUDED_STOCKS, preferred_tdx, read_excluded_codes
from market_data import SHANGHAI, api_rows, bao_connection
from notify import configuration, sending_enabled
from observation import read_pool
from sprite_alerts import AlertWorker
from sprite_feeds import QuotesFeed, bao_history, connect_best, tdx_history, tencent_history
from sprite_signals import Snapshot, Tape, bar_segment, baseline, segment, signal, slow_signal
from sprite_store import LIVE_SLOTS, dates_before, history, open_store, recent_events, references, write_bars, write_event, write_tick
from workbench import make_server

HERE = Path(__file__).resolve().parent
LOG = logging.getLogger("sprite")


def load_pool(db, day):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='observation_pool'").fetchone():
        raise RuntimeError("请先生成当天的观察池")
    pool = read_pool(db, read_excluded_codes(EXCLUDED_STOCKS), target=day.isoformat())
    if not pool or not pool["stocks"]:
        raise RuntimeError(f"{day} 没有可监控的观察池")
    if len(pool["stocks"]) > 40 or len({row["symbol"] for row in pool["stocks"]}) != len(pool["stocks"]):
        raise RuntimeError("观察池证券代码重复或超过 40 只")
    return pool


def archive_tencent(db, symbols, *, closed_through):
    with requests.Session() as http:
        http.headers.update({"Referer": "https://gu.qq.com/", "User-Agent": "Mozilla/5.0"})
        for symbol in symbols:
            try:
                rows = [(day, bar) for day, bar in tencent_history(http, symbol) if day <= closed_through]
                with db:
                    write_bars(db, symbol, 1, rows)
            except requests.HTTPError as error:
                code = error.response.status_code if error.response is not None else None
                LOG.warning("%s 腾讯分钟请求失败（%s）", symbol, code)
                if code in (403, 429):
                    break
            except (requests.RequestException, ValueError, KeyError, TypeError) as error:
                LOG.warning("%s 腾讯分钟数据无效（%s）", symbol, type(error).__name__)
            time.sleep(.25)


def archive_calendar(db, bs, start, end):
    dates = [row["calendar_date"] for row in api_rows(bs.query_trade_dates(start_date=start, end_date=end))
             if row["is_trading_day"] == "1"]
    with db:
        db.executemany("INSERT OR IGNORE INTO sprite_sessions VALUES(?)", ((day,) for day in dates))


def prepare(db, args, symbols):
    start = (args.day - dt.timedelta(days=165)).isoformat()
    last = (args.day - dt.timedelta(days=1)).isoformat()
    if args.source != "tencent":
        client = connect_best(args.db.parent / "provider", preferred_tdx(args.tdx), history=True)
        if client:
            try:
                for symbol in symbols:
                    try:
                        rows = [(day, bar) for day, bar in tdx_history(client, symbol, 16 if args.replay_history else 6)
                                if day <= last]
                        with db:
                            write_bars(db, symbol, 1, rows)
                    except Exception as error:
                        LOG.warning("%s 通达信分钟历史暂缺（%s）", symbol, type(error).__name__)
            finally:
                with suppress(Exception):
                    client.close()
        else:
            LOG.warning("通达信未通过分钟数据校验")
    archive_tencent(db, symbols, closed_through=last)
    try:
        archive_bao(db, args, symbols, start, last)
    except (RuntimeError, OSError) as error:
        LOG.warning("BaoStock 暂不可达，已保留采集结果：%s", error)
    _, coverage = references(db, symbols, args.day.isoformat())
    LOG.info("最近 20 个交易日内完整分钟覆盖 %s/%s 只，范围 %s–%s 日",
             sum(count == 20 for count in coverage.values()), len(symbols), min(coverage.values(), default=0),
             max(coverage.values(), default=0))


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
            "events": display_events(recent_events(db, day), stocks)}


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
                     "quote": ({"time": p.timestamp, "price": p.price, "vwap": p.vwap, "amount": p.amount,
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
    ref, coverage = references(db, stocks, day)
    events = recent_events(db, day)
    cooldowns = {}
    for symbol, kind, stamp in db.execute("SELECT symbol,kind,MAX(stamp) FROM sprite_events WHERE day=? GROUP BY symbol,kind", (day,)):
        cooldowns[(symbol, kind)] = stamp
    tape = Tape(pool["stocks"], ref, cooldowns.items())
    client = None if args.source == "tencent" else connect_best(args.db.parent / "provider", preferred_tdx(args.tdx))
    feed = QuotesFeed(pool["stocks"], client)
    LOG.info("%s 观察池 %s 只；优先数据源 %s；%s", day, len(stocks), "通达信" if client else "腾讯",
             "发送飞书" if channel()[0] else "仅生成飞书预览")
    latest = {}
    max_wait = time.monotonic() + args.seconds if args.seconds else float("inf")
    next_log = 0
    next_reference_check = time.monotonic() + 30
    reference_version = db.execute("PRAGMA data_version").fetchone()[0]
    stats = {"polls": 0, "ticks": 0, "maxCoverage": 0, "fullPolls": 0, "emptyPolls": 0, "sources": {}}
    status = {"day": day, "poolSource": pool["sourceDate"], "issues": pool["issues"], "sectors": pool["sectors"]}
    worker = AlertWorker(args.db, day, pool["stocks"], pool["sectors"], channel=channel)
    try:
        while time.monotonic() < max_wait:
            started = time.monotonic()
            if started >= next_reference_check:
                version = db.execute("PRAGMA data_version").fetchone()[0]
                if version != reference_version:
                    ref, coverage = references(db, stocks, day)
                    tape.references = ref
                    reference_version = version
                next_reference_check = started + 30
            now = dt.datetime.now(SHANGHAI)
            wall = now.time()
            if wall >= dt.time(15, 5):
                if not args.seconds:
                    archive_tencent(db, stocks, closed_through=day)
                break
            points = feed.poll() if segment(now.timestamp()) else []
            new = []
            if segment(now.timestamp()):
                stats["polls"] += 1
                stats["maxCoverage"] = max(stats["maxCoverage"], len(points))
                stats["fullPolls"] += len(points) == len(stocks)
                stats["emptyPolls"] += not points
            with db:
                for point in points:
                    prior = latest.get(point.symbol)
                    if prior and (point.source, point.timestamp) == (prior.source, prior.timestamp):
                        continue
                    latest[point.symbol] = point
                    write_tick(db, day, point)
                    stats["ticks"] += 1
                    stats["sources"][point.source] = stats["sources"].get(point.source, 0) + 1
                    bar, candidates = tape.ingest(point)
                    if bar:
                        write_bars(db, point.symbol, 1, [(day, bar)])
                    for event in candidates:
                        if write_event(db, day, event):
                            new.append(event)
            if new:
                events = (list(reversed(new)) + events)[:100]
                worker.input.put((time.monotonic(), new))
            view[0] = {**status, "phase": "监控中" if segment(now.timestamp()) else "休市等待",
                       "updated": now.timestamp(), "latency": feed.round_trip, "fresh": len(points),
                       "priority": "通达信" if feed.tdx else "腾讯",
                       "rows": display_rows(stocks, latest, ref, coverage, tape),
                       "events": display_events(events, stocks)}
            if time.monotonic() >= next_log and stats["polls"]:
                LOG.info("快照 %s/%s，轮询 %s ms，累计新快照 %s", len(points), len(stocks), feed.round_trip, stats["ticks"])
                next_log = time.monotonic() + 60
            time.sleep(max(0, min(started + 3, max_wait) - time.monotonic()))
    finally:
        feed.close()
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
    count = 0
    hits = []
    for row in ticks:
        if row[0] not in tape.stocks:
            continue
        count += 1
        _, events = tape.ingest(Snapshot(*row))
        hits.extend(events)
    report["snapshot"] = {"ticks": count, "events": hits, "withMinuteBaseline": sum(bool(item[0]) for item in ref.values())}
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
        symbols = [row["symbol"] for row in pool["stocks"]]
        reference, _ = references(db, symbols, args.day.isoformat())
        pending = [symbol for symbol in symbols if not reference.get(symbol, ({}, {}))[0]]
        if pending:
            view[0] = {**view[0], "phase": "正在预热分钟历史"}
            LOG.info("自动预热 %s 只观察股", len(pending))
            prepare(db, args, pending)
        run(db, args, pool, view=view)
    finally:
        if awake is not None:
            if awake.poll() is None:
                awake.terminate()
            awake.wait()


def supervise(db, args, view, pinned_day):
    finished = None
    snapshot_key = None
    while True:
        now = dt.datetime.now(SHANGHAI)
        active_day = pinned_day or now.date()
        try:
            pool = load_pool(db, active_day)
        except RuntimeError:
            pool = None
        key = (active_day, pool["sourceDate"] if pool else None)
        if snapshot_key != key:
            phase = "等待监控时段" if pool else "等待今日观察池"
            if args.command == "serve":
                phase = "离线回看" if pool else phase
            view[0] = current_view(db, pool, active_day.isoformat(), phase)
            snapshot_key = key
        if (args.command == "run" and pool and active_day == now.date() and finished != active_day
                and dt.time(9,20) <= now.time() < dt.time(15,5)):
            try:
                start_monitor(db, SimpleNamespace(**{**vars(args), "day": active_day}), pool, view)
                view[0] = {**view[0], "phase": "已结束监控", "fresh": 0}
            except (RuntimeError, OSError, ValueError) as error:
                view[0] = {**view[0], "phase": "监控启动失败", "fresh": 0}
                LOG.warning("工作台保持可用，监控暂未启动：%s", type(error).__name__)
            finished = active_day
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
    parser.add_argument("--output", type=Path, help="保存实测、回放或卡片结果")
    args = parser.parse_args()
    pinned_day = args.day
    args.day = pinned_day or dt.datetime.now(SHANGHAI).date()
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
            with args.db.with_suffix(".sprite.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("短线精灵已在运行") from None
                today = dt.datetime.now(SHANGHAI)
                can_run = (args.command == "run" and pool is not None and today.date() == args.day
                           and today.time() < dt.time(15, 5))
                phase = "正在准备行情" if can_run else "离线回看" if pool else "等待今日观察池"
                view = [current_view(db, pool, args.day.isoformat(), phase)]
                server = make_server(args.port, view, args.db) if args.port else None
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
                        server.shutdown()
                        server.server_close()
                        server.chart_executor.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError) as error:
        raise SystemExit(str(error)) from None
