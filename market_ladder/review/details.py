"""End-of-session company data, with per-source coverage and an offline archive."""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import logging
import time
from contextlib import closing, nullcontext, suppress
from pathlib import Path


from market_ladder.core.retention import decode_archive
from market_ladder.core.db import connect_sqlite
from market_ladder.feeds.eastmoney import announcements, related_news
from market_ladder.feeds.history import intraday
from market_ladder.feeds.http import http_json

from market_ladder.feeds.market import SHANGHAI, api_rows, bao_connection, decimal, market_board, number, snapshot_bar, source_code

LOG = logging.getLogger("details")
DETAIL_FEEDS = ("intraday", "announcements", "news")
MA_PERIODS = (5, 10, 20, 30, 60)
CHART_ADJUSTMENT = "2"
BAR_FIELDS = "date,code,open,high,low,close,amount"
TENCENT_QFQ = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"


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


def adjusted_series(bar_rows, week_rows, month_rows, stamp, *, source, metrics):
    # Build the unfinished week and month solely from day bars known by the requested close.
    current_week = iso_week(stamp)
    weeks = {iso_week(row[0]): row for row in week_rows if iso_week(row[0]) < current_week}
    for row in aggregate(bar_rows, iso_week):
        weeks.setdefault(iso_week(row[0]), row)
    completed_months = [row for row in month_rows if row[0][:7] < stamp[:7]]
    known_months = {row[0][:7] for row in completed_months}
    monthly = aggregate(bar_rows, lambda value: value[:7])
    combined = sorted(completed_months + [row for row in monthly if row[0][:7] not in known_months])
    series = {"day": bar_rows, "week": [weeks[key] for key in sorted(weeks)],
              "year": aggregate(combined, lambda value: value[:4])}
    limits = {"day": 240, "week": 65, "year": 60}
    charts = {period: rows[-limits[period]:] for period, rows in series.items()}
    return {**charts, "adjustment": CHART_ADJUSTMENT, "metrics": metrics,
            "dailySource": source, "movingAverages": {
        period: moving_averages(rows, len(charts[period])) for period, rows in series.items()
    }}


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
    prior_weeks = history(bs, symbol, day - dt.timedelta(weeks=135), day, "w", BAR_FIELDS)
    annual_months = history(bs, symbol, dt.date(max(1990, day.year - 59), 1, 1), day, "m", BAR_FIELDS)
    return adjusted_series(bar_rows, ohlc(prior_weeks, stamp), ohlc(annual_months, stamp), stamp,
                           source="腾讯收盘快照" if fallback else "BaoStock", metrics=valuation(last_day, report))


def tencent_adjusted(symbol, period, start, end):
    response = http_json(TENCENT_QFQ, {"param": f"{symbol},{period},{start},{end},420,qfq"}, "https://gu.qq.com/")
    data = response.get("data") if isinstance(response, dict) else None
    payload = data.get(symbol) if isinstance(data, dict) else None
    rows = payload.get("qfq" + period) if isinstance(payload, dict) else None
    # The optional trailing field is volume in Tencent's unit, never turnover in yuan.
    return ohlc([dict(zip(("date", "open", "close", "high", "low"), row[:5]))
                 for row in (rows if isinstance(rows, list) else ())
                 if isinstance(row, list) and len(row) >= 5 and isinstance(row[0], str)], end)


def fast_adjusted(stock, day, report, close_quote):
    stamp = day.isoformat()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
        pending_months = workers.submit(tencent_adjusted, stock["symbol"], "month", "1990-01-01", stamp)
        bars = tencent_adjusted(stock["symbol"], "day", (day-dt.timedelta(days=650)).isoformat(), stamp)
        months = pending_months.result()
    if not bars or not months:
        return {}
    close = snapshot_bar(close_quote or {}, day)
    if close and bars[-1][0] == stamp:
        bars[-1][5] = number(close.get("amount"))
    return adjusted_series(bars, (), months, stamp, source="腾讯前复权", metrics=valuation(close or {}, report))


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
        if name in ("news", "announcements"):
            valid = isinstance(output[name], list)
            output.setdefault("sourceStatus", {})[name] = "ok" if valid else "unavailable"
            if not valid:
                output[name] = []
        time.sleep(.08)
    return stock["symbol"], output


def archived_detail(db, day, symbol):
    row = db.execute("SELECT payload FROM detail WHERE day=? AND symbol=?", (day, symbol)).fetchone()
    return json.loads(row[0]) if row else {}


def archived_quote(session, symbol):
    market = (session.get("marketQuotes") or {}).get(symbol, {})
    observation = (session.get("observationQuotes") or {}).get(symbol, {})
    return {**market, **{key: value for key, value in observation.items()
                         if value is not None and value != ""}}


def chart_missing(detail, expected_day=None):
    bars = detail.get("day") or []
    return (detail.get("adjustment") != CHART_ADJUSTMENT or not bars
            or not all(detail.get(key) for key in ("week", "year", "movingAverages"))
            or bool(expected_day and bars[-1][0] != expected_day))


def save_stock_detail(db, day, symbol, patch):
    values = {field: value for field, value in patch.items() if value is not None}
    if not values:
        return archived_detail(db, day, symbol)
    with db:
        db.execute("BEGIN IMMEDIATE")
        existing = archived_detail(db, day, symbol)
        if values.get("day") and existing.get("day") and existing.get("adjustment") == CHART_ADJUSTMENT:
            if existing["day"][-1][0] > values["day"][-1][0]:
                values = {key: value for key, value in values.items() if key in DETAIL_FEEDS}
        if "metrics" in values:
            current = existing.get("metrics") or {}
            values["metrics"] = {**current,
                **{key: value for key, value in values["metrics"].items()
                   if value is not None or key not in current}}
        if "sourceStatus" in values:
            values["sourceStatus"] = {**existing.get("sourceStatus", {}), **values["sourceStatus"]}
        existing.update({key: value for key, value in values.items() if value or not existing.get(key)})
        db.execute("INSERT OR REPLACE INTO detail VALUES(?,?,?)",
                   (day, symbol, json.dumps(existing, ensure_ascii=False, separators=(",", ":"))))
    return existing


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
        stock["symbol"]: [key for key in DETAIL_FEEDS if refresh_feeds or old.get(stock["symbol"], {}).get(key) is None
                          or old.get(stock["symbol"], {}).get("sourceStatus", {}).get(key) == "unavailable"]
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

    def save_detail(symbol, patch):
        updated[symbol] = save_stock_detail(db, session["date"], symbol, patch)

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
                            save_detail(symbol, chart)
                            break
                if index % 12 == 0:
                    LOG.info("已核对 %s/%s 只个股详情", index, len(stocks))
        finally:
            if bs is not None:
                with suppress(Exception):
                    bs.logout()
        for future in concurrent.futures.as_completed(futures):
            symbol, web = future.result()
            save_detail(symbol, web)
    LOG.info("详情覆盖 %s", ", ".join(f"{key} {sum(value.get(key) is not None for value in updated.values())}/{len(stocks)}"
                                       for key in ("day", "week", "year", "movingAverages", "intraday", "metrics", "announcements", "news")))


def on_demand_detail(symbol, day, *, name=None, close_quote=None, report=None, existing=None, save=None, quick=False):
    """Fetch only missing fields in an isolated process and publish the chart as soon as it is ready."""
    stock = {"symbol": symbol, "code": symbol[2:], "name": name or symbol[2:]}
    existing = existing or {}
    fields = tuple(field for field in DETAIL_FEEDS if existing.get(field) is None
                   or existing.get("sourceStatus", {}).get(field) == "unavailable")
    chart = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as worker:
        web = worker.submit(web_details, stock, day, fields) if fields else None
        missing = chart_missing(existing, day.isoformat() if close_quote else None)
        if quick and missing:
            try:
                chart = fast_adjusted(stock, day, report or {}, close_quote)
                if chart and save:
                    save(chart)
            except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
                LOG.debug("腾讯前复权暂缺：%s", type(error).__name__)
        if missing or existing.get("dailySource") == "腾讯前复权":
            bs = None
            try:
                bs = bao_connection()
                chart = financial_data(bs, stock, day, report or {}, close_quote)
            except (RuntimeError, OSError, ValueError, KeyError) as error:
                LOG.debug("按需 K 线暂缺：%s", type(error).__name__)
            finally:
                if bs is not None:
                    with suppress(Exception):
                        bs.logout()
            if chart and save:
                save(chart)
        _, extras = web.result() if web else (symbol, {})
    extras = {key: value for key, value in extras.items() if value is not None}
    if extras and save:
        save(extras)
    result = {**existing, **chart, **extras}
    if "sourceStatus" in extras:
        result["sourceStatus"] = {**existing.get("sourceStatus", {}), **extras["sourceStatus"]}
        for key in ("news", "announcements"):
            if existing.get(key) and not result.get(key):
                result[key] = existing[key]
    return result


def detail_cli(argv):
    import argparse
    import sys
    from contextlib import redirect_stdout

    parser = argparse.ArgumentParser(prog="market_ladder stock-detail", description="按需获取个股行情、公告和新闻")
    parser.add_argument("symbol")
    parser.add_argument("day", type=dt.date.fromisoformat)
    parser.add_argument("--db", type=Path)
    args = parser.parse_args(argv)
    if not market_board(args.symbol):
        parser.error("无效证券代码")
    day = min(args.day, dt.datetime.now(SHANGHAI).date())
    stamp, symbol = day.isoformat(), args.symbol
    with redirect_stdout(sys.stderr), closing(connect_sqlite(args.db)) if args.db else nullcontext() as db:
        if db is None:
            result = on_demand_detail(symbol, day)
        else:
            session = db.execute("SELECT payload FROM session WHERE day=?", (stamp,)).fetchone()
            quote = archived_quote(decode_archive(db, session[0]), symbol) if session else {}
            statement = db.execute("SELECT payload FROM fundamentals WHERE day=? AND symbol=?", (stamp, symbol)).fetchone()
            result = on_demand_detail(symbol, day, name=quote.get("name"), close_quote=quote,
                report=json.loads(statement[0]) if statement and statement[0] else None,
                existing=archived_detail(db, stamp, symbol),
                save=lambda patch: save_stock_detail(db, stamp, symbol, patch), quick=True)
            result = archived_detail(db, stamp, symbol) or result
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
