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
from market_ladder.sprite.engine import MIN_SAMPLES
from market_ladder.sprite.store import LIVE_SLOTS, dates_before, open_store, references, write_bars

LOG = logging.getLogger("sprite")
WARM_BATCH_SIZE = 32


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


def prepare(db, args, symbols, *, report=True, stopped=None, on_fallback=None):
    start = (args.day - dt.timedelta(days=165)).isoformat()
    last = (args.day - dt.timedelta(days=1)).isoformat()
    written = 0
    if args.source != "tencent":
        try:
            client = connect_best(args.db.parent / "provider", preferred_tdx(args.tdx), history=True, stop=stopped)
        except (OSError, RuntimeError, ValueError) as error:
            LOG.warning("通达信分钟历史不可用（%s）", type(error).__name__)
            client = None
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
    if stopped and stopped.is_set():
        return written
    written += archive_tencent(db, symbols, closed_through=last, stopped=stopped)
    if stopped and stopped.is_set():
        return written
    try:
        written += archive_bao(db, args, symbols, start, last, stopped=stopped, on_fallback=on_fallback)
    except (RuntimeError, OSError) as error:
        LOG.warning("BaoStock 暂不可达，已保留采集结果：%s", error)
    if report:
        _, coverage = references(db, symbols, args.day.isoformat())
        LOG.info("可用分钟基准 %s/%s，只使用此前 20 个交易日；含 5 分钟折算 %s 只",
                 sum(bool(row["source"]) for row in coverage.values()), len(symbols),
                 sum(row["source"] == "5分钟折算基准" for row in coverage.values()))
    return written


def needs_history(ref, coverage, symbol):
    minutes = ref.get(symbol, ({}, {}))[0]
    return not minutes or (coverage[symbol]["fullDays"] < MIN_SAMPLES and not LIVE_SLOTS <= minutes.keys())


def prepare_missing(db, args, symbols, *, source_day=None):
    day = args.day.isoformat()
    if source_day and source_day not in dates_before(db, day):
        bs = bao_connection()
        try:
            archive_calendar(db, bs, (args.day - dt.timedelta(days=165)).isoformat(), day)
        finally:
            with suppress(Exception):
                bs.logout()
        if source_day not in dates_before(db, day):
            raise RuntimeError("观察池对应的前一交易日尚未进入分钟基准日历")
    refs, coverage = references(db, symbols, day)
    missing = [s for s in symbols if needs_history(refs, coverage, s)]
    if missing:
        prepare(db, args, missing, report=False)
        refs, coverage = references(db, missing, day)
    remaining = sum(needs_history(refs, coverage, s) for s in missing)
    LOG.info("盘前分钟基准 %s/%s；本次检查待补标的 %s 只", len(symbols)-remaining, len(symbols), len(missing))
    return remaining == 0


def warm_references(args, symbols, updates, stopped):
    """Publish computed references only from this worker's own minute writes."""
    with closing(open_store(args.db)) as local_db:
        day = args.day.isoformat()
        ref, coverage = references(local_db, symbols, day)
        updates.put((ref, coverage))
        attempted = {row[0] for row in local_db.execute(
            "SELECT symbol FROM sprite_warm_attempt WHERE day=?", (day,)).fetchall()}
        pending = [symbol for symbol in dict.fromkeys(symbols) if symbol not in attempted and
                   needs_history(ref, coverage, symbol)]
        if pending and not stopped.is_set():
            LOG.info("自动预热 %s 只观察股", len(pending))
        for offset in range(0, len(pending), WARM_BATCH_SIZE):
            if stopped.is_set():
                break
            batch = pending[offset:offset + WARM_BATCH_SIZE]
            published = set()
            def publish(symbol):
                updates.put(references(local_db, [symbol], day))
                published.add(symbol)
            changed = prepare(local_db, args, batch, report=False, stopped=stopped, on_fallback=publish)
            if stopped.is_set():
                break
            with local_db:
                local_db.executemany("INSERT OR IGNORE INTO sprite_warm_attempt VALUES(?,?)",
                                     ((day, symbol) for symbol in batch))
            remaining = [symbol for symbol in batch if symbol not in published]
            if changed and remaining:
                ref, coverage = references(local_db, remaining, day)
                updates.put((ref, coverage))


def archive_bao(db, args, symbols, start, last, *, stopped=None, on_fallback=None):
    bs = bao_connection()
    try:
        try:
            archive_calendar(db, bs, start, args.day.isoformat())
        except (RuntimeError, OSError):
            if len(dates_before(db, args.day.isoformat())) < MIN_SAMPLES:
                raise
            LOG.warning("交易日历更新暂不可用，使用本地已核验交易日")
        trade_days = dates_before(db, args.day.isoformat())[-(80 if args.five else 20):]
        if not trade_days:
            return 0
        pending = []
        for symbol in symbols:
            if not args.five:
                complete_minutes = db.execute("""SELECT day FROM sprite_bars WHERE symbol=? AND width=1
                    AND day BETWEEN ? AND ? AND (slot BETWEEN 571 AND 690 OR slot BETWEEN 781 AND 895)
                    GROUP BY day HAVING COUNT(*)=? AND MAX(amount)>0""",
                    (symbol, trade_days[0], trade_days[-1], len(LIVE_SLOTS)))
                if len(set(trade_days).intersection(day for day, in complete_minutes)) >= MIN_SAMPLES:
                    continue
            complete = {day for (day,) in db.execute("""SELECT day FROM sprite_bars
                WHERE symbol=? AND width=5 AND day BETWEEN ? AND ?
                AND slot % 5 = 0 AND (slot BETWEEN 575 AND 690 OR slot BETWEEN 785 AND 895)
                GROUP BY day HAVING COUNT(*) = 47""",
                (symbol, start, last))}
            for offset in range(0, len(trade_days), 20):
                missing = [day for day in trade_days[offset:offset + 20] if day not in complete]
                if missing:
                    pending.append((symbol, missing[0], missing[-1]))
        written = 0
        for i, (symbol, query_start, query_end) in enumerate(pending, 1):
            if stopped and stopped.is_set():
                break
            for attempt in range(2):
                try:
                    rows = list(bao_history(bs, symbol, query_start, query_end))
                    with db:
                        changed = write_bars(db, symbol, 5, rows)
                    written += changed
                    if changed and on_fallback:
                        on_fallback(symbol)
                    break
                except (RuntimeError, OSError, ValueError) as error:
                    LOG.warning("%s 5 分钟历史暂缺（%s）", symbol, type(error).__name__)
                    if attempt == 0:
                        with suppress(Exception):
                            bs.logout()
                        time.sleep(2)
                        bs = bao_connection()
            LOG.info("%s 已检查待补 5 分钟区间 %s/%s", symbol, i, len(pending))
        return written
    finally:
        with suppress(Exception):
            bs.logout()
