"""Load and merge missing individual stock details."""

import datetime as dt
import json
import subprocess
import sys
import time

from market_ladder.core.retention import decode_archive
from market_ladder.workbench.live_kline import live_klines
from market_ladder.workbench.series import minute_layers
from market_ladder.feeds.market import decimal, market_board
from market_ladder.review.details import CHART_ADJUSTMENT, archived_detail, archived_quote
from market_ladder.review.lhb import aliases_by_key, annotated_stocks, archive_lhb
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
    for _, raw in rows:
        item = json.loads(raw)
        if item.get("adjustment") == CHART_ADJUSTMENT and item.get("day"):
            return {field: item[field] for field in KLINE_FIELDS if field in item}
    return {}


def local_minutes(db, symbol, day, *, now=None, partial=None, remote=()):
    points, _, partial, _ = minute_layers(db, day, symbol, remote,
                                          time.time() if now is None else now, partial)
    if partial:
        points[partial["slot"]] = [partial["price"], partial["vwap"], partial["amount"]]
    return [[f"{slot // 60:02d}{slot % 60:02d}", *points[slot]] for slot in sorted(points)]


def minute_payload(db, symbol, day, now, *, realtime, remote, archive=(), partial=None, upper=None):
    minutes = local_minutes(db, symbol, day, now=now.timestamp(), partial=partial,
                            remote=remote.get("minute") or archive or ())
    source = "历史归档分时"
    if realtime:
        source = "盘中实时分时" if remote.get("minute") else ("短线精灵分时" if minutes else "今日分时暂缺")
    return {"intraday": minutes, "intradayDay": day, "intradaySource": source,
            "intradayLive": realtime, "intradayUpper": upper or remote.get("upper"),
            "intradayRefresh": realtime and now.time() < dt.time(15, 5)}


def stock_detail_response(db, symbol, day, payload, snapshot, *, requested, now,
                          partial=None, remote=None, live_upper=None, live_quote=None, realtime=None):
    result = dict(payload)
    if result.get("adjustment") != CHART_ADJUSTMENT or not result.get("day"):
        result.update(earlier_detail(db, symbol, day))
    today = now.date().isoformat()
    if realtime is None:
        realtime = requested == today and now.time() >= dt.time(9, 30) and (day != today or now.time() < dt.time(15))
    minute_day = requested if requested <= today else day
    remote = remote or {}
    archive = payload.get("intraday") if not realtime and day == minute_day else None
    upper = live_upper if realtime else snapshot.get("upper") if day == minute_day else None
    result.update(minute_payload(db, symbol, minute_day, now, realtime=realtime, remote=remote,
                                 archive=archive, partial=partial, upper=upper))
    minutes = result["intraday"]
    if realtime and requested == today:
        same_day = live_quote or {}
        if day == today or snapshot.get("snapshotDay") == today:
            same_day = {**snapshot, **same_day}
        result.update(live_klines(result, today, minutes, remote, same_day))
    if realtime:
        # Keep yesterday's fundamentals, but never relabel its quote as today's.
        snapshot = {k:v for k,v in snapshot.items() if k not in
                    ("close", "previous", "upper", "change", "amount")}
        if remote.get("amount") is not None:
            snapshot["amount"] = remote["amount"]
        if minutes:
            snapshot["close"] = minutes[-1][1]
        if remote.get("reference") and minutes:
            snapshot.update(previous=remote["reference"], change=(minutes[-1][1]/remote["reference"]-1)*100)
        if result["intradayUpper"]:
            snapshot["upper"] = result["intradayUpper"]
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
