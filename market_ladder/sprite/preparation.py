"""Archive historical minutes and publish newly calculated references."""

import datetime as dt
import logging
import time
from contextlib import closing, suppress

import requests

from market_ladder.feeds.market import api_rows, bao_connection
from market_ladder.review.close_inputs import preferred_tdx
from market_ladder.feeds.history import bao_history, tdx_history, tencent_history
from market_ladder.feeds.live import connect_best
from market_ladder.sprite.store import dates_before, open_store, references, write_bars

LOG = logging.getLogger("sprite")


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
