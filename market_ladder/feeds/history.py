"""Historical minute bars from the free quote providers."""

import datetime as dt
import math
import time

import requests

from market_ladder.core.models import Bar
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.http import http_json
from market_ladder.feeds.live import traded_shares, valid_turnover
from market_ladder.feeds.market import api_rows, decimal, number, source_code

MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query"
DAY_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"


def tdx_history(client, symbol, pages):
    seen = set()
    for page in range(pages):
        rows = client.bars(symbol[2:], frequency="1m", start=800 * page, offset=800)
        if rows is None or (rows.empty and not getattr(rows, "attrs", {}).get("wire_count")):
            break
        for row in rows.to_dict("records"):
            stamp = str(row["datetime"])
            if stamp in seen:
                continue
            seen.add(stamp)
            amount, vol = decimal(row.get("amount")), decimal(row.get("vol"))
            if amount is None or vol is None:
                continue
            opened, high, low, close = (float(row[key]) for key in ("open", "high", "low", "close"))
            shares = traded_shares(float(amount), float(vol), low, high)
            if min(opened, high, low, close) > 0 and shares is not None:
                yield stamp[:10], Bar(slot(stamp[11:13] + stamp[14:16]), opened, high, low, close,
                                     float(amount), shares, "通达信1分K")
        if getattr(rows, "attrs", {}).get("wire_count", len(rows)) < 800:
            break
        time.sleep(.12)


def slot(value):
    return int(value[:2]) * 60 + int(value[2:4])


def tencent_history(http, symbol):
    response = http.get(DAY_URL, params={"code": symbol}, timeout=(2, 5))
    response.raise_for_status()
    data = (response.json().get("data") or {}).get(symbol, {}).get("data") or []
    for date in data:
        day = dt.datetime.strptime(date["date"], "%Y%m%d").date().isoformat()
        previous = afternoon_origin = None
        for entry in sorted(date["data"], key=lambda row: row[:4]):
            fields = entry.split()
            if len(fields) < 4:
                continue
            stamp, price, lots, amount = fields[:4]
            values = [decimal(item) for item in (price, lots, amount)]
            if any(value is None or value < 0 for value in values):
                continue
            close, raw_volume, cash = map(float, values)
            shares = next((raw_volume * scale for scale in (100, 1)
                           if raw_volume and close * .75 <= cash / (raw_volume * scale) <= close * 1.25), 0)
            if close <= 0:
                continue
            current = slot(stamp)
            sample = current, close, shares, cash
            if current == 780:
                if previous and previous[0] == 690:
                    afternoon_origin = previous
                previous = sample
                continue
            consecutive = previous and (previous[0] + 1 == current or (previous[0], current) == (690, 781))
            if consecutive:
                anchor = previous
                prices = [previous[1], close]
                if (current == 781 and previous[0] == 780 and afternoon_origin
                        and afternoon_origin[2] <= previous[2] <= shares and afternoon_origin[3] <= previous[3] <= cash):
                    anchor = afternoon_origin
                    prices.append(anchor[1])
                _, opened, prior_shares, prior_cash = anchor
                flow, volume = cash - prior_cash, shares - prior_shares
                low, high = min(prices), max(prices)
                # These are sampled prices, not the original intraminute extremes.
                if flow >= 0 and valid_turnover(flow, volume, low * .97, high * 1.03):
                    yield day, Bar(current, opened, high, low, close, flow, volume, "腾讯分时")
            previous = sample


def bao_history(bs, symbol, start, end):
    rows = api_rows(bs.query_history_k_data_plus(
        source_code(symbol), "date,time,open,high,low,close,volume,amount", start_date=start, end_date=end,
        frequency="5", adjustflag="3"))
    for row in rows:
        values = [decimal(row[field]) for field in ("open", "high", "low", "close", "amount", "volume")]
        if any(value is None for value in values):
            continue
        opened, high, low, close, amount, shares = map(float, values)
        if min(opened, high, low, close) > 0 and amount >= 0 and valid_turnover(amount, shares, low, high):
            yield row["date"], Bar(slot(row["time"][8:12]), opened, high, low, close, amount, shares, "BaoStock 5分K")


def intraday(symbol, day, *, include_quote=False):
    stamp = day.strftime("%Y%m%d")
    now = dt.datetime.now(SHANGHAI)
    wrapped = {}
    if day == now.date() and now.time() < dt.time(15):
        try:
            result = http_json(MINUTE_URL, {"code": symbol}, "https://gu.qq.com/")
            wrapped = (result.get("data") or {}).get(symbol, {}).get("data") or {}
        except (requests.RequestException, ValueError):
            pass
    if wrapped.get("date") != stamp or not wrapped.get("data"):
        result = http_json(MINUTE_URL.replace("/minute/", "/day/"), {"code": symbol}, "https://gu.qq.com/")
        days = (result.get("data") or {}).get(symbol, {}).get("data") or []
        wrapped = next((row for row in days if row.get("date") == stamp), {})
    if wrapped.get("date") != stamp:
        raise ValueError("免费分时历史未覆盖该复盘日期")
    points = {}
    previous_cum = 0.0
    minimum, maximum = math.inf, -math.inf
    for record in wrapped.get("data", []):
        fields = record.split()
        if len(fields) < 2:
            continue
        stamp = fields[0]
        if not ("0930" <= stamp <= "1130" or "1300" <= stamp <= "1500"):
            continue
        price = number(fields[1])
        if not price or price <= 0:
            continue
        lots = number(fields[2]) if len(fields) > 2 else None
        cum = number(fields[3]) if len(fields) > 3 else None
        minimum, maximum = min(minimum, price), max(maximum, price)
        amount = cum - previous_cum if cum is not None and previous_cum is not None and cum >= previous_cum else None
        previous_cum = cum
        vwap = next((candidate for scale in (100, 1) if cum is not None and lots and lots > 0
                     and minimum - .03 <= (candidate := cum / (lots * scale)) <= maximum + .03), None)
        points[stamp] = [stamp, price, round(vwap, 4) if vwap is not None else None, amount]
    minutes = [points[key] for key in sorted(points)]
    if not include_quote:
        return minutes
    # /day may contain historical bars alongside the latest quote in qt.
    fields = (result["data"][symbol].get("qt") or {}).get(symbol) or []
    quote = {}
    if (len(fields) > 47 and fields[2] == symbol[2:]
            and str(fields[30])[:8] == day.strftime("%Y%m%d")):
        quote = {"reference": number(fields[4]), "upper": number(fields[47])}
        for key, index in (("close", 3), ("open", 5), ("high", 33), ("low", 34)):
            value = number(fields[index])
            if value is not None and value > 0:
                quote[key] = value
        quote["quoteTime"] = str(fields[30])[8:14]
        trade = str(fields[35]).split("/")
        exact = number(trade[2]) if len(trade) == 3 else None
        if exact is not None and exact > 0:
            quote["amount"] = exact
        elif (cash := number(fields[37])) is not None:
            quote["amount"] = cash * 10_000
    return {"minute": minutes, **quote} if minutes or quote else {}
