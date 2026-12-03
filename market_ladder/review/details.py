"""End-of-session company data, with per-source coverage and an offline archive."""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import logging
import time
from contextlib import suppress


from market_ladder.feeds.eastmoney import announcements, related_news
from market_ladder.feeds.history import intraday

from market_ladder.feeds.market import SHANGHAI, api_rows, bao_connection, decimal, market_board, number, snapshot_bar, source_code

LOG = logging.getLogger("details")
DETAIL_FEEDS = ("intraday", "announcements", "news")
MA_PERIODS = (5, 10, 20, 30, 60)
CHART_ADJUSTMENT = "2"
BAR_FIELDS = "date,code,open,high,low,close,amount"


def history(bs, symbol, start, end, frequency, fields):
    return api_rows(bs.query_history_k_data_plus(
        source_code(symbol), fields, start_date=start.isoformat(), end_date=end.isoformat(),
        frequency=frequency, adjustflag=CHART_ADJUSTMENT,
    ))


def ohlc(rows, until):
    result = {}
    for row in rows:
        stamp = row.get("date", "")
        prices = [number(row.get(field)) for field in ("open", "high", "low", "close")]
        if not stamp or stamp > until or row.get("tradestatus") == "0":
            continue
        if any(value is None or value <= 0 for value in prices):
            continue
        if prices[1] < max(prices[0], prices[2], prices[3]) or prices[2] > min(prices[0], prices[3]):
            continue
        result[stamp] = [stamp, *prices, number(row.get("amount"))]
    return [result[stamp] for stamp in sorted(result)]


def aggregate(rows, period):
    groups = {}
    for stamp, opened, high, low, closed, amount in rows:
        key = period(stamp)
        if key not in groups:
            groups[key] = [stamp, opened, high, low, closed, amount]
            continue
        item = groups[key]
        item[0] = stamp
        item[2] = max(item[2], high)
        item[3] = min(item[3], low)
        item[4] = closed
        item[5] = item[5] + amount if item[5] is not None and amount is not None else None
    return list(groups.values())


def iso_week(stamp):
    iso = dt.date.fromisoformat(stamp).isocalendar()
    return iso.year, iso.week


def valuation(row, report):
    return {
        "pe": number(row.get("peTTM")), "pb": number(row.get("pbMRQ")),
        "ps": number(row.get("psTTM")), "turnover": number(row.get("turn")),
        "eps": number(report.get("epsTTM")), "roe": number(report.get("roeAvg")),
        "margin": number(report.get("npMargin")), "date": row.get("date"),
        "report": report.get("statDate"),
    }


def moving_averages(rows, visible_count):
    closes = [row[4] for row in rows]
    return {
        str(period): [round(sum(closes[index + 1 - period:index + 1]) / period, 4)
                      if index + 1 >= period else None
                      for index in range(len(closes) - visible_count, len(closes))]
        for period in MA_PERIODS
    }


def financial_data(bs, stock, day, report, close_quote=None):
    symbol = stock["symbol"]
    stamp = day.isoformat()
    daily = history(bs, symbol, day - dt.timedelta(days=480), day, "d",
                    BAR_FIELDS + ",turn,peTTM,pbMRQ,psTTM,tradestatus")
    bar_rows = ohlc(daily, stamp)
    fallback = snapshot_bar(close_quote or {}, day) if not bar_rows or bar_rows[-1][0] < stamp else None
    if fallback and (fallback["isST"] != "0" or bar_rows and
                     abs(decimal(bar_rows[-1][4]) - fallback["previous"]) > decimal(".01")):
        # The raw close is only on the adjusted series' scale when the previous
        # close aligns. Wait for BaoStock on a split or another basis change.
        fallback = None
    if fallback:
        bar_rows.extend(ohlc([fallback], stamp))
    if not bar_rows:
        raise ValueError("无可用日线")
    last_day = next((row for row in reversed(daily) if row["date"] == stamp), fallback or {})
    current_week = iso_week(stamp)
    prior_weeks = history(bs, symbol, day - dt.timedelta(weeks=135), day, "w", BAR_FIELDS)
    week_rows = {iso_week(row[0]): row for row in ohlc(prior_weeks, stamp) if iso_week(row[0]) < current_week}
    for row in aggregate(bar_rows, iso_week):
        week_rows.setdefault(iso_week(row[0]), row)
    annual_months = history(bs, symbol, dt.date(max(1990, day.year - 59), 1, 1), day, "m", BAR_FIELDS)
    # Rebuild the current calendar month from actual daily bars, since an
    # upstream monthly series may not publish an unfinished month.
    completed_months = [row for row in ohlc(annual_months, stamp) if row[0][:7] < stamp[:7]]
    month_bars = aggregate(bar_rows, lambda value: value[:7])
    known = {row[0][:7] for row in completed_months}
    combined_months = sorted(completed_months + [row for row in month_bars if row[0][:7] not in known])
    annual = aggregate(combined_months, lambda value: value[:4])
    series = {"day": bar_rows, "week": [week_rows[key] for key in sorted(week_rows)], "year": annual}
    limits = {"day": 240, "week": 65, "year": 60}
    charts = {period: rows[-limits[period]:] for period, rows in series.items()}
    return {**charts, "adjustment": CHART_ADJUSTMENT, "metrics": valuation(last_day, report),
            "dailySource": "腾讯收盘快照" if fallback else "BaoStock", "movingAverages": {
        period: moving_averages(rows, len(charts[period])) for period, rows in series.items()
    }}


def web_details(stock, day, fields):
    providers = {"intraday": lambda: intraday(stock["symbol"], day),
                 "announcements": lambda: announcements(stock, day),
                 "news": lambda: related_news(stock, day)}
    output = {}
    for name in fields:
        try:
            output[name] = providers[name]()
        except Exception as error:
            LOG.debug("%s %s unavailable: %s", stock["symbol"], name, error)
            output[name] = None
        time.sleep(.08)
    return stock["symbol"], output


def detail_candidates(session):
    listed = {stock["symbol"] for stock in session.get("seatBoard", [])}
    capacity = [stock for stock in session.get("capacity", []) if stock["symbol"] in listed]
    return {stock["symbol"]: stock for stock in
            [*capacity, *(session.get("observation") or {}).get("stocks", []), *session["stocks"]]}


def extend_details(db, session, *, refresh_feeds=False, close_quotes=None):
    day = dt.date.fromisoformat(session["date"])
    stocks = list(detail_candidates(session).values())
    if not stocks:
        return
    close_quotes = close_quotes or {}
    old = {symbol: json.loads(payload) for symbol, payload in db.execute(
        "SELECT symbol,payload FROM detail WHERE day=?", (session["date"],)
    )}
    finance = {symbol: json.loads(payload) for symbol, payload in db.execute(
        "SELECT symbol,payload FROM fundamentals WHERE day=? AND payload IS NOT NULL", (session["date"],)
    )}
    pending_feeds = {
        stock["symbol"]: [key for key in DETAIL_FEEDS if refresh_feeds or old.get(stock["symbol"], {}).get(key) is None]
        for stock in stocks
    }
    bs = None
    updated = {}

    def chart_needed(symbol):
        details = old.get(symbol, {})
        bars = details.get("day") or []
        return (details.get("adjustment") != CHART_ADJUSTMENT or not details.get("movingAverages") or
                (symbol in close_quotes and (not bars or bars[-1][0] != session["date"])) or
                (details.get("dailySource") == "腾讯收盘快照" and not session.get("provisional")))

    def save_detail(symbol):
        with db:
            db.execute("INSERT OR REPLACE INTO detail VALUES(?,?,?)",
                       (session["date"], symbol, json.dumps(updated[symbol], ensure_ascii=False, separators=(",", ":"))))

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as workers:
        futures = [workers.submit(web_details, stock, day, pending_feeds[stock["symbol"]])
                   for stock in stocks if pending_feeds[stock["symbol"]]]
        try:
            if any(chart_needed(stock["symbol"]) for stock in stocks):
                try:
                    bs = bao_connection()
                except Exception as error:
                    LOG.warning("BaoStock 个股详情连接暂缺：%s", type(error).__name__)
            for index, stock in enumerate(stocks, 1):
                symbol = stock["symbol"]
                updated[symbol] = dict(old.get(symbol, {}))
                if bs is not None and chart_needed(symbol):
                    for attempt in range(2):
                        try:
                            chart = financial_data(bs, stock, day, finance.get(symbol, {}), close_quotes.get(symbol))
                        except (RuntimeError, OSError, ValueError, KeyError) as error:
                            LOG.warning("%s K 线暂缺：%s", symbol, type(error).__name__)
                            with suppress(Exception):
                                bs.logout()
                            try:
                                bs = bao_connection()
                            except (RuntimeError, OSError, ValueError):
                                bs = None
                            if bs is None or attempt:
                                break
                        else:
                            updated[symbol].update(chart)
                            save_detail(symbol)
                            break
                if index % 12 == 0:
                    LOG.info("已核对 %s/%s 只个股详情", index, len(stocks))
        finally:
            if bs is not None:
                with suppress(Exception):
                    bs.logout()
        for future in concurrent.futures.as_completed(futures):
            symbol, web = future.result()
            for key, value in web.items():
                if value is not None:
                    updated[symbol][key] = value
                else:
                    updated[symbol].setdefault(key, None)
            save_detail(symbol)
    LOG.info("详情覆盖 %s", ", ".join(f"{key} {sum(value.get(key) is not None for value in updated.values())}/{len(stocks)}"
                                       for key in ("day", "week", "year", "movingAverages", "intraday", "metrics", "announcements", "news")))


def on_demand_detail(symbol, day):
    """Fetch one stock in an isolated worker so BaoStock's global socket is private."""
    stock = {"symbol": symbol, "code": symbol[2:]}
    chart = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as worker:
        web = worker.submit(web_details, stock, day, ("intraday", "announcements"))
        bs = None
        try:
            bs = bao_connection()
            chart = financial_data(bs, stock, day, {})
        except (RuntimeError, OSError, ValueError, KeyError) as error:
            LOG.debug("按需 K 线暂缺：%s", type(error).__name__)
        finally:
            if bs is not None:
                with suppress(Exception):
                    bs.logout()
        _, extras = web.result()
    return {**chart, **{key: value for key, value in extras.items() if value is not None}}


def detail_cli(argv):
    import argparse
    import sys
    from contextlib import redirect_stdout

    parser = argparse.ArgumentParser(prog="market_ladder stock-detail", description="按需获取个股行情和公告")
    parser.add_argument("symbol")
    parser.add_argument("day", type=dt.date.fromisoformat)
    args = parser.parse_args(argv)
    if not market_board(args.symbol):
        parser.error("无效证券代码")
    with redirect_stdout(sys.stderr):
        result = on_demand_detail(args.symbol, min(args.day, dt.datetime.now(SHANGHAI).date()))
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
