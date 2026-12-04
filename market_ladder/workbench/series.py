"""Historical and live chart alignment and cache."""

import datetime as dt
import json
import time
from collections import OrderedDict

import requests

from market_ladder.core.time_utils import bar_segment, minute_end, minute_slot, segment
from market_ladder.feeds.history import intraday
from market_ladder.sprite.engine import MAX_GAP
from market_ladder.sprite.resonance import INDEX
from market_ladder.sprite.store import dates_before, history, recent_events, symbol_reference


class ChartCache:
    def __init__(self, limit=60, ttl=300):
        self.entries = OrderedDict()
        self.limit, self.ttl = limit, ttl

    def fetch(self, key, now, submit):
        for old, (created, future) in list(self.entries.items()):
            if future.done() and (old[1] != key[1] or now - created >= self.ttl
                                  or future.cancelled() or future.exception() or not future.result()):
                del self.entries[old]
        if key not in self.entries:
            if len(self.entries) >= self.limit:
                removable = next((old for old, (_, future) in self.entries.items() if future.done()), None)
                if removable is None:
                    return None
                del self.entries[removable]
            self.entries[key] = now, submit(*key)
        self.entries.move_to_end(key)
        return self.entries[key][1]


def open_minute(ticks, now):
    if not ticks:
        return None
    last = ticks[-1]
    edge = minute_end(last[0])
    slot = minute_slot(last[0])
    if (not -2 <= now-last[0] <= MAX_GAP or minute_slot(now) != slot or minute_end(now) != edge
            or not bar_segment(slot) or segment(now) != bar_segment(slot)):
        return None
    boundary = edge - 60
    for i in range(len(ticks)-1, -1, -1):
        if ticks[i][0] <= boundary:
            break
    else:
        return None
    start = ticks[i]
    if boundary-start[0] > MAX_GAP or segment(start[0]) != segment(last[0]):
        return None
    for left, right in zip(ticks[i:], ticks[i+1:]):
        if (right[0]-left[0] > MAX_GAP or right[2] < left[2] or right[3] < left[3]
                or right[4] != left[4] and right[1:4] != left[1:4]):
            return None
    return {"slot":slot, "price":last[1], "vwap":last[2]/last[3] if last[3] > 0 else None,
            "amount":last[2]-start[2]}


def series(db, day, symbol, archived, index_archive=(), *, now=None, live_minute=None):
    points = {}
    for stamp, price, vwap, amount in archived:
        slot = int(stamp[:2]) * 60 + int(stamp[2:])
        points[slot] = [price, vwap, amount]
    bars = history(db, symbol, 1, day, day).get(day, {})
    for slot, bar in bars.items():
        current = points.get(slot, [bar.close, None, None])
        points[slot] = [current[0], current[1], bar.amount]
    live = {}
    ticks = db.execute("""SELECT stamp,price,amount,shares,source
        FROM sprite_ticks WHERE day=? AND symbol=? ORDER BY stamp,source""", (day, symbol)).fetchall()
    for stamp, price, amount, shares, _ in ticks:
        slot = minute_slot(stamp)
        live[slot] = [slot, price, amount / shares if shares > 0 else None]
    now = time.time() if now is None else now
    if (live_minute and minute_slot(now) == live_minute["slot"]
            and -2 <= now - live_minute["stamp"] <= MAX_GAP):
        partial = {key: value for key, value in live_minute.items() if key != "stamp"}
    else:
        partial = open_minute(ticks, now)
    if partial and partial["slot"] in bars:
        partial = None
    dates = dates_before(db, day)[-20:]
    (median_amount, _), coverage = symbol_reference(db, symbol, dates)
    index_ticks = {}
    index_ref = None
    for stamp, price, ref in db.execute("SELECT stamp,price,reference FROM sprite_index WHERE day=? ORDER BY stamp",(day,)):
        index_ref = ref
        index_ticks[minute_slot(stamp)] = price
    index = {int(stamp[:2])*60+int(stamp[2:]):price for stamp,price,_,_ in index_archive}
    if not index_ref or not index:
        archived_session = db.execute("SELECT payload FROM session WHERE day=?", (day,)).fetchone()
        saved_index = ((json.loads(archived_session[0]).get("pulse") or {}).get("index") or {}) if archived_session else {}
        if not index:
            index = {int(stamp[:2])*60+int(stamp[2:]):price for stamp,price in saved_index.get("minute", [])}
        if not index_ref:
            index_ref = saved_index.get("previous")
    index.update(index_ticks)
    if not index_ref and index:
        index_ref = index[min(index)]
    return {"minute": [[slot, *parts] for slot, parts in sorted(points.items())],
            "extremes": [min(b.low for b in bars.values()), max(b.high for b in bars.values())] if bars else [],
            "ticks": list(live.values()), "openMinute": partial, "median": sorted(median_amount.items()),
            "baselineSource": coverage["source"],
            "index": [[slot,(price/index_ref-1)*100] for slot,price in sorted(index.items())] if index_ref else [],
            "events": [event for event in recent_events(db, day) if event["symbol"] == symbol]}


def request_chart(symbol, day):
    try:
        return intraday(symbol, dt.date.fromisoformat(day))
    except (ValueError, KeyError, TypeError, AttributeError, requests.RequestException):
        return []

def chart_archives(cache, gate, executor, symbol, day):
    entries = []
    with gate:
        for code in (symbol, INDEX):
            key = (code, day)
            entries.append(cache.fetch(key, time.monotonic(), lambda *args: executor.submit(request_chart, *args)))
    deadline = time.monotonic() + 2.5
    result = []
    for future in entries:
        if future is None:
            result.append([])
            continue
        try:
            result.append(future.result(timeout=max(0, deadline - time.monotonic())))
        except (TimeoutError, ValueError, TypeError, OSError):
            result.append([])
    return result
