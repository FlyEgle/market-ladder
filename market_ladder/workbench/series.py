"""Historical and live chart alignment and cache."""

import datetime as dt
import json
import time
from bisect import bisect_left
from collections import OrderedDict

import requests

from market_ladder.core.time_utils import SHANGHAI, bar_segment, minute_end, minute_slot, segment
from market_ladder.feeds.history import intraday
from market_ladder.sprite.engine import MAX_GAP
from market_ladder.sprite.resonance import INDEX
from market_ladder.sprite.store import dates_before, history, recent_events, symbol_reference


class ChartCache:
    def __init__(self, limit=60, ttl=300, *, live_ttl=None):
        self.entries = OrderedDict()
        self.limit, self.ttl, self.live_ttl = limit, ttl, live_ttl

    def fetch(self, key, now, submit, *, wall=None):
        for old, (expires, future) in list(self.entries.items()):
            if future.done() and ((self.live_ttl is None and old[1] != key[1]) or now >= expires
                                  or future.cancelled() or future.exception() or not future.result()):
                del self.entries[old]
        if key not in self.entries:
            if len(self.entries) >= self.limit:
                removable = next((old for old, (_, future) in self.entries.items() if future.done()), None)
                if removable is None:
                    return None
                del self.entries[removable]
            ttl = self.ttl
            if self.live_ttl is not None:
                wall = wall or dt.datetime.now(SHANGHAI)
                if key[1] == wall.date().isoformat() and wall.time() < dt.time(15, 5):
                    ttl = self.live_ttl
            self.entries[key] = now + ttl, submit(*key)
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


def with_pending(rows, pending, source_col):
    """Only merge the uncommitted tail; the ordered trading-day prefix is already final."""
    if not pending:
        return rows
    rows = list(rows)
    first = bisect_left(rows, (min(row[0] for row in pending),))
    tail = {(row[0], row[source_col]): row for row in rows[first:]}
    for row in pending:
        tail.setdefault((row[0], row[source_col]), row)
    rows[first:] = [tail[key] for key in sorted(tail)]
    return rows


def minute_layers(db, day, symbol, archived, now, live_minute=None):
    """Join right-labelled minute observations without distributing a gap across bars."""
    clock = dt.datetime.fromtimestamp(now, SHANGHAI)
    current_day = day == clock.date().isoformat()
    limit = min(900, minute_slot(now)) if current_day else 900
    points = {}
    for stamp, price, vwap, amount in archived:
        slot = int(stamp[:2]) * 60 + int(stamp[2:])
        if slot <= limit:
            points[slot] = [price, vwap, amount]
    bars = history(db, symbol, 1, day, day).get(day, {})
    bars = {slot: bar for slot, bar in bars.items() if slot <= limit}
    for slot, bar in bars.items():
        points.setdefault(slot, [bar.close, None, None])[2] = bar.amount

    ticks = db.execute("""SELECT stamp,price,amount,shares,source FROM sprite_ticks
        WHERE day=? AND symbol=? AND stamp<=? ORDER BY stamp,source""", (day, symbol, now)).fetchall()
    pending = [r for r in (live_minute or {}).get("_ticks", ()) if r[0] <= now]
    ticks = with_pending(ticks, pending, 4)
    live, ends, unreliable = {}, {}, set()
    previous = None
    for tick in ticks:
        stamp, price, amount, shares, source = tick
        slot = minute_slot(stamp)
        if not bar_segment(slot) or not segment(stamp):
            continue
        if previous and (amount < previous[2] or shares < previous[3] or source != previous[4]):
            unreliable.add(slot)
        previous = ends[slot] = tick
        live[slot] = [slot, price, amount / shares if shares > 0 else None]
    for slot, (_, price, vwap) in live.items():
        row = points.setdefault(slot, [price, vwap, None])
        if row[1] is None:
            row[1] = vwap
        prior = ends.get(slot - 1)
        if (row[2] is None and prior and slot not in unreliable
                and bar_segment(slot - 1) == bar_segment(slot)):
            row[2] = ends[slot][2] - prior[2]

    if (current_day and live_minute and minute_slot(now) == live_minute.get("slot")
            and -2 <= now - live_minute["stamp"] <= MAX_GAP):
        partial = {key: value for key, value in live_minute.items() if key not in ("stamp", "_ticks")}
    else:
        partial = open_minute(ticks, now) if current_day else None
    if partial and partial["slot"] in bars:
        partial = None
    extremes = [min(b.low for b in bars.values()), max(b.high for b in bars.values())] if bars else []
    return points, live, partial, extremes


def series(db, day, symbol, archived, index_archive=(), *, now=None, live_minute=None, pending_index=()):
    now = time.time() if now is None else now
    points, live, partial, extremes = minute_layers(db, day, symbol, archived, now, live_minute)
    dates = dates_before(db, day)[-20:]
    (median_amount, _), coverage = symbol_reference(db, symbol, dates)
    index_ticks = {}
    index_ref = None
    index_rows = db.execute("SELECT stamp,source,price,reference FROM sprite_index WHERE day=? ORDER BY stamp,source",(day,))
    for stamp, _, price, ref in with_pending(index_rows, pending_index, 1):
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
            "extremes": extremes,
            "ticks": list(live.values()), "openMinute": partial, "median": sorted(median_amount.items()),
            "baselineSource": coverage["source"],
            "index": [[slot,(price/index_ref-1)*100] for slot,price in sorted(index.items())] if index_ref else [],
            "events": [event for event in recent_events(db, day) if event["symbol"] == symbol]}


def request_chart(symbol, day):
    try:
        return intraday(symbol, dt.date.fromisoformat(day), include_quote=True)
    except (ValueError, KeyError, TypeError, AttributeError, requests.RequestException):
        return {}


def chart_requests(cache, gate, executor, symbols, day, wall=None):
    with gate:
        return [cache.fetch((code, day), time.monotonic(),
                            lambda *args: executor.submit(request_chart, *args), wall=wall)
                for code in symbols]


def chart_result(future, deadline):
    try:
        return future.result(timeout=max(0, deadline - time.monotonic())) if future else {}
    except (TimeoutError, ValueError, TypeError, OSError):
        return {}
