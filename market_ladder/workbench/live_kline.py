"""Build unclosed chart candles in a response, always from the archived period tail."""
import datetime as dt

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.market import decimal, number
from market_ladder.review.details import CHART_ADJUSTMENT, aggregate, iso_week


def positive(value):
    parsed = number(value)
    return parsed if parsed is not None and parsed > 0 else None


def current_candle(day, minutes, remote, quote):
    prices = [p for _, price, _, _ in minutes if (p := positive(price)) is not None]
    close = prices[-1] if prices else None
    latest = minutes[-1][0] + "00" if prices else ""
    ticks = [(remote.get("quoteTime") or "", positive(remote.get("close")))]
    quote_close = positive(quote.get("price")) or positive(quote.get("close"))
    if quote.get("marketTime"):
        stamp = dt.datetime.fromtimestamp(quote["marketTime"], SHANGHAI)
        if stamp.date().isoformat() == day:
            ticks.append((stamp.strftime("%H%M%S"), quote_close))
    elif quote_close:
        ticks.append(("", quote_close))
    for stamp, price in sorted(ticks, key=lambda tick: tick[0]):
        if price and (not close or stamp >= latest):
            latest, close = stamp, price
    if not close:
        return None
    opened = positive(remote.get("open")) or positive(quote.get("open")) or (prices[0] if prices else close)
    highs = [p for p in (positive(remote.get("high")), positive(quote.get("high"))) if p]
    high = max([opened, close] + (highs or prices))
    lows = [p for p in (positive(remote.get("low")), positive(quote.get("low"))) if p]
    low = min([opened, close] + (lows or prices))
    totals = [v for raw in (remote.get("amount"), quote.get("amount"))
              if (v := number(raw)) is not None and v >= 0]
    amount = max(totals) if totals else None
    if amount is None and minutes and all(row[3] is not None for row in minutes):
        amount = sum(row[3] for row in minutes)
    return [day, opened, high, low, close, amount]


def live_klines(history, today, minutes, remote, quote):
    """Return K-line fields only. The archived lists (including warmed MAs) stay immutable."""
    days = history.get("day")
    if (history.get("adjustment") != CHART_ADJUSTMENT or not days or len(days[-1]) != 6
            or days[-1][0] >= today):
        return {}
    candle = current_candle(today, minutes, remote, quote)
    if not candle:
        return {}
    reference = decimal(positive(remote.get("reference")) or positive(quote.get("previous")))
    previous = decimal(days[-1][4])
    if not reference or not previous or previous <= 0:
        return {"klineLiveSkipped": "今日参考昨收暂缺，待核验"}
    if abs(reference - previous) > previous * decimal("0.005"):
        return {"klineLiveSkipped": "今日除权待盘后复权"}

    result = {"day": [*days, candle], "chartDay": today, "klineLive": True, "movingAverages": None}
    for period, key in (("week", iso_week), ("year", lambda day: day[:4])):
        rows = history.get(period) or []
        if rows and len(rows[-1]) == 6 and key(rows[-1][0]) == key(today):
            result[period] = rows[:-1] + aggregate([rows[-1], candle], key)
        elif rows:
            result[period] = [*rows, candle]
        else:
            result[period] = aggregate(result["day"], key)
    return result
