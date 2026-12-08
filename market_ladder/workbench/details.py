"""Load and merge missing individual stock details."""

import datetime as dt
import json
import subprocess
import sys

from market_ladder.core.retention import decode_archive
from market_ladder.core.time_utils import bar_segment, minute_slot
from market_ladder.feeds.market import decimal, market_board
from market_ladder.review.details import CHART_ADJUSTMENT, archived_detail, archived_quote
from market_ladder.review.lhb import aliases_by_key, annotated_stocks, archive_lhb
from market_ladder.sprite.engine import MAX_GAP
from market_ladder.watch.selector import quote_change

KLINE_FIELDS = ("day", "week", "year", "movingAverages", "dailySource", "adjustment")


def stock_detail_job(root, db_path, symbol, day):
    command = [sys.executable, "-m", "market_ladder", "stock-detail", symbol, day, "--db", str(db_path)]
    try:
        run = subprocess.run(command, cwd=root, timeout=38, check=True,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        return json.loads(run.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def watch_stock_snapshot(db, stock, session, excluded):
    symbol, code = stock["symbol"], stock["symbol"][2:]
    quote = archived_quote(session, symbol)
    listing = next((row for row in session.get("stocks", ()) if row["symbol"] == symbol), {})
    memberships = [group for group in session.get("membership", ()) if symbol in group.get("symbols", ())]
    result = {key: float(value) for key in ("close", "previous", "turnover", "floatCap", "amount", "upper")
              if (value := decimal(quote.get(key, listing.get(key)))) is not None}
    name = quote.get("name") or listing.get("name") or stock.get("name")
    result.update(symbol=symbol, code=code, market=market_board(symbol))
    if name:
        result["name"] = name
    if (change := quote_change(quote)) is not None:
        result["change"] = change
    if industry := next((group["name"] for group in memberships if group["kind"] == "industry"), listing.get("industry")):
        result["industry"] = industry
    result["groups"] = list(dict.fromkeys([*(listing.get("groups") or ()), *(tag["sector"] for tag in stock.get("tags", ())),
        *(f'{group["kind"]}:{group["name"]}' for group in memberships)]))
    entry = archive_lhb(session, excluded).get(code)
    result["lhbKnown"] = isinstance(session.get("lhb"), dict) and not any(
        item.get("label") == "龙虎榜仍在分批披露，待补齐" for item in session.get("issues", ()))
    if entry:
        result["lhb"] = entry
        annotated_stocks([result], aliases_by_key(db))
    elif result["lhbKnown"]:
        result["lhb"] = {"listed": False}
    return result


def completed_archive(db, requested, now):
    last_close = now.date() if now.time() >= dt.time(15) else now.date() - dt.timedelta(days=1)
    target = min(requested, last_close)
    row = db.execute("SELECT day,payload FROM session WHERE day<=? ORDER BY day DESC LIMIT 1",
                     (target.isoformat(),)).fetchone()
    if row:
        return row[0], decode_archive(db, row[1])
    while target.weekday() >= 5:
        target -= dt.timedelta(days=1)
    return target.isoformat(), {}


def earlier_detail(db, symbol, day):
    rows = db.execute("""SELECT day,payload FROM detail WHERE symbol=? AND day<?
        ORDER BY day DESC LIMIT 12""", (symbol, day))
    chart, minute, series = {}, None, []
    for saved_day, raw in rows:
        item = json.loads(raw)
        if not chart and item.get("adjustment") == CHART_ADJUSTMENT and item.get("day"):
            chart = {field: item[field] for field in KLINE_FIELDS if field in item}
        if not series and item.get("intraday"):
            minute, series = saved_day, item["intraday"]
        if chart and series:
            break
    return chart, minute, series


def local_minutes(db, symbol, day, *, now=None, partial=None):
    rows = db.execute("""SELECT slot,closed,amount FROM sprite_bars
        WHERE day=? AND symbol=? AND width=1 ORDER BY slot""", (day, symbol))
    limit = minute_slot(now) if now is not None else 900
    points = {slot: [price, None, amount] for slot, price, amount in rows if slot <= limit}
    if now is not None:
        ticks = db.execute("""SELECT stamp,price,amount,shares FROM sprite_ticks
            WHERE day=? AND symbol=? AND stamp<=? ORDER BY stamp""", (day, symbol, now))
        for stamp, price, amount, shares in ticks:
            slot = minute_slot(stamp)
            if bar_segment(slot):
                points.setdefault(slot, [price, None, None])[1] = amount / shares if shares > 0 else None
        if partial and -2 <= now - partial["stamp"] <= MAX_GAP and partial["slot"] == limit:
            points.setdefault(limit, [partial["price"], partial["vwap"], partial["amount"]])
    return [[f"{slot // 60:02d}{slot % 60:02d}", *points[slot]] for slot in sorted(points)]


def stock_detail_response(db, symbol, day, payload, snapshot, *, requested, now, watching=False, partial=None):
    result = dict(payload)
    earlier_chart, earlier_day, earlier_minutes = ({}, None, [])
    needs_adjusted_chart = result.get("adjustment") != CHART_ADJUSTMENT or not result.get("day")
    if needs_adjusted_chart or not result.get("intraday"):
        earlier_chart, earlier_day, earlier_minutes = earlier_detail(db, symbol, day)
    if needs_adjusted_chart and earlier_chart:
        result.update(earlier_chart)
    trading_day = now.date().isoformat()
    live = local_minutes(db, symbol, trading_day, now=now.timestamp(), partial=partial) if watching else []
    if live:
        result.update(intraday=live, intradayDay=trading_day, intradaySource="短线精灵分时")
    elif result.get("intraday"):
        result.update(intradayDay=day, intradaySource="腾讯分时")
    elif minutes := local_minutes(db, symbol, day):
        result.update(intraday=minutes, intradayDay=day, intradaySource="本地分时归档")
    elif earlier_minutes:
        result.update(intraday=earlier_minutes, intradayDay=earlier_day, intradaySource="腾讯分时归档")
    result["stock"] = snapshot
    result["requestedDay"] = requested
    result["detailDay"] = day
    if result.get("day"):
        result["chartDay"] = result["day"][-1][0]
    return result


def merge_catalyst_detail(archived, fetched, candidate=None):
    result = {**fetched, **{field: value for field, value in archived.items()
                           if value is not None and (value or not fetched.get(field))}}
    if fetched.get("adjustment") == CHART_ADJUSTMENT and archived.get("adjustment") != CHART_ADJUSTMENT:
        result.update({field: fetched[field] for field in KLINE_FIELDS if field in fetched})
    if candidate is None:
        return result
    notices = list(result.get("announcements") or [])
    urls = {notice.get("url") for notice in notices}
    for event in candidate.get("events", ()):
        if event["source"] == "cninfo" and event["url"] not in urls:
            notices.append({"kind": "notice", "title": event["title"], "date": event["published"],
                            "source": "巨潮资讯", "url": event["url"], "major": True})
            urls.add(event["url"])
    if notices or "announcements" in result:
        result["announcements"] = notices
    return result
