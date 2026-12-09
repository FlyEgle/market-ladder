"""Closing quote, concept and limit-up reference inputs."""

import datetime as dt
import json
import logging
import re
import time
from contextlib import suppress


from market_ladder.feeds.market import (SHANGHAI, connect_tdx, decimal, fetch_quotes, growth_board, limit_price, local_tdx,
                                       parse_concepts, price_tick, quote_records)
from market_ladder.review.universe import quote_gaps

LOG = logging.getLogger("dashboard")
RULE_CHANGE = "2026-07-06"
MIN_CLOSE_COVERAGE = .95


def close_snapshot(directory, universe, day):
    cache = directory / f"tencent-close-{day}.json"
    stamp = day.strftime("%Y%m%d")
    try:
        modified = cache.stat().st_mtime
        archived = json.loads(cache.read_text(encoding="utf-8"))
        quotes = {symbol: {key: value if key in ("stamp", "name") else decimal(value)
                          for key, value in row.items()} for symbol, row in archived.items()
                  if symbol in universe and valid_close_quote(row, stamp)}
    except (OSError, AttributeError, TypeError, ValueError, KeyError):
        quotes = {}
        modified = 0
    if len(quotes) == len(universe) or (not quote_gaps(universe, quotes, MIN_CLOSE_COVERAGE)
            and time.time() - modified < 600):
        return quotes
    if day < dt.datetime.now(SHANGHAI).date():
        # A live endpoint can still serve Friday's close over the weekend. Once it
        # has rolled over, a full-market request cannot fill a dated archive.
        sample = fetch_quotes(["sh600000"]).get("sh600000")
        if not valid_close_quote(sample, stamp):
            return quotes
    quotes.update({symbol: row for symbol, row in fetch_quotes(universe - quotes.keys()).items()
                   if symbol in universe and valid_close_quote(row, stamp)})
    if quotes:
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps(quotes, ensure_ascii=False, default=str), encoding="utf-8")
        tmp.replace(cache)
    return quotes


def read_concepts(path, directory, preferred, day):
    if path is not None:
        local_tdx(directory)
        frame = parse_concepts(path.read_bytes())
        return frame, "通达信本地文件（日期由导入者提供）"
    cache = directory / f"concept-verified-{day}.json"
    if cache.exists():
        import pandas as pd
        return pd.read_json(cache, dtype={"code": str}), "通达信 7709 当日快照"
    client, frame = connect_tdx(directory, preferred)
    if client is None:
        return None, "通达信 7709 未取得有效概念文件"
    frame.to_json(cache, orient="records", force_ascii=False)
    with suppress(Exception):
        client.close()
    return frame, "通达信 7709 当次快照"


def prior_concepts(directory, day):
    import pandas as pd

    for cache in sorted(directory.glob("concept-verified-*.json"), reverse=True):
        try:
            observed = dt.date.fromisoformat(cache.stem.removeprefix("concept-verified-"))
            if observed >= day:
                continue
            frame = pd.read_json(cache, dtype={"code": str})
            if not frame.empty and {"blockname", "code"} <= set(frame.columns) and frame["code"].str.fullmatch(r"[0-9]{6}").all():
                return frame, observed.isoformat()
        except (OSError, ValueError, AttributeError):
            continue
    return None, None


def seal_value(number):
    if number is None:
        return None
    encoded = str(int(number)).zfill(6)
    if not re.fullmatch(r"(?:09|10|11|13|14|15)[0-5]\d[0-5]\d", encoded):
        return None
    return f"{encoded[:2]}:{encoded[2:4]}:{encoded[4:]}"


def load_quote_folder(path):
    records = {}
    files = [*sorted(path.glob("tencent_all_*.raw")), *sorted(path.glob("qq_pool_current_*.raw"))]
    for file in files:
        for symbol, quote in quote_records(file.read_bytes()):
            if symbol not in records or quote["stamp"] >= records[symbol]["stamp"]:
                records[symbol] = quote
    return records


def valid_close_quote(row, date):
    return row is not None and row["stamp"].startswith(date) and row["stamp"][8:] >= "150000"


def preferred_tdx(value):
    if value is None:
        return None
    host, port = value.rsplit(":", 1)
    return host, int(port)


def historical_streak(history, days, day, symbol, ipo):
    # Today's limit-up has been confirmed by the end-of-day checks.
    count = 1
    for prior in reversed(days[:-1][-14:]):
        if prior <= ipo:
            return count, False
        row = history.get(prior)
        if not row or row.get("tradestatus") not in ("0", "1"):
            return count, True
        if row["tradestatus"] == "0":
            return count, False
        prev, close = decimal(row.get("preclose")), price_tick(decimal(row.get("close")))
        if prev is None or prev <= 0 or close is None or row.get("isST") not in ("0", "1"):
            return count, True
        if row["isST"] == "1" and not growth_board(symbol) and prior < RULE_CHANGE:
            from decimal import Decimal
            upper = price_tick(max(prev + Decimal(".01"), price_tick(prev * Decimal("1.05"))))
        else:
            upper = limit_price(prev, symbol)
        if close != upper:
            return count, False
        # Registration-era IPOs have five sessions without price limits. A
        # pre-listing date ends the streak. Use the full calendar for counting.
        if day.isoformat() >= ipo and sum(ipo <= item <= prior for item in days) <= 5 and ipo >= days[0]:
            return count, False
        count += 1
    return count, count >= 15
