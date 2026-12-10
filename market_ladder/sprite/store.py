"""Local minute archives and the alert outbox."""

import json
import time
from collections import defaultdict

from market_ladder.core.models import Bar
from market_ladder.core.time_utils import bar_segment, minute_end
from market_ladder.sprite.engine import MIN_SAMPLES, amount_baseline
from market_ladder.core.db import open_database as open_store
from market_ladder.sprite.resonance import IGNITION, RESEAL, SWEEP

LIVE_SLOTS = {slot for slot in range(571, 896) if bar_segment(slot)}


def write_bars(db, symbol, width, rows):
    def records():
        for day, bar in rows:
            quality = 3 if bar.source in ("通达信1分K", "BaoStock 5分K") else 2 if bar.source == "腾讯分时" else 1
            yield (day, symbol, width, bar.slot, bar.open, bar.high, bar.low, bar.close,
                   bar.amount, bar.shares, bar.source, quality)

    cursor = db.executemany("""INSERT INTO sprite_bars VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(day,symbol,width,slot) DO UPDATE SET opened=excluded.opened, high=excluded.high, low=excluded.low,
        closed=excluded.closed, amount=excluded.amount, shares=excluded.shares, source=excluded.source,
        quality=excluded.quality WHERE excluded.quality >= sprite_bars.quality AND
        (excluded.opened,excluded.high,excluded.low,excluded.closed,excluded.amount,excluded.shares,excluded.source)
        IS NOT (sprite_bars.opened,sprite_bars.high,sprite_bars.low,sprite_bars.closed,sprite_bars.amount,sprite_bars.shares,sprite_bars.source)
        """, records())
    return cursor.rowcount


def dates_before(db, day):
    return [date for (date,) in db.execute("SELECT day FROM sprite_sessions WHERE day < ? ORDER BY day", (day,))]


def history(db, symbol, width, start, end):
    data = defaultdict(dict)
    for date, slot, opened, high, low, closed, amount, shares, source in db.execute(
        """SELECT day,slot,opened,high,low,closed,amount,shares,source FROM sprite_bars
           WHERE symbol=? AND width=? AND day BETWEEN ? AND ? ORDER BY day,slot""", (symbol, width, start, end)
    ):
        data[date][slot] = Bar(slot, opened, high, low, closed, amount, shares, source)
    return data


def symbol_reference(db, symbol, dates):
    """Use genuine minute samples first. Five-minute projections exist only in the reference."""
    def amounts(width):
        return db.execute("""SELECT day,slot,amount FROM sprite_bars WHERE symbol=? AND width=?
                             AND day BETWEEN ? AND ?""", (symbol,width,dates[0],dates[-1]))
    bars = defaultdict(dict)
    if dates:
        for day, slot, amount in amounts(1):
            bars[day][slot] = amount
    count = sum(LIVE_SLOTS <= slots.keys() and any(slots.values()) for date, slots in bars.items() if date in dates)
    minute, windows = amount_baseline(bars, dates)
    source = "1分钟基准" if minute else None
    if dates and count < MIN_SAMPLES and not LIVE_SLOTS <= minute.keys():
        projected = defaultdict(dict)
        for day, end, amount in amounts(5):
            if end % 5 == 0 and (575 <= end <= 690 or 785 <= end <= 900):
                projected[day].update(dict.fromkeys(range(end - 4, end + 1), amount / 5))
        estimated, totals = amount_baseline(projected, dates, smooth=False)
        if estimated.keys() - minute.keys() or totals.keys() - windows.keys():
            source = "5分钟折算基准"
            minute, windows = estimated | minute, totals | windows
    return (minute, windows), {"fullDays": count, "source": source}


def references(db, symbols, day):
    dates = dates_before(db, day)[-20:]
    if not dates:
        return {}, {}
    ref, coverage = {}, {}
    for symbol in symbols:
        ref[symbol], coverage[symbol] = symbol_reference(db, symbol, dates)
    return ref, coverage


TICK_INSERT = """INSERT OR IGNORE INTO sprite_ticks
    (day,symbol,stamp,source,price,amount,shares,upper,market_stamp,received_at)
    VALUES(?,?,?,?,?,?,?,?,?,?)"""
INDEX_INSERT = "INSERT OR IGNORE INTO sprite_index VALUES(?,?,?,?,?,?)"


def tick_record(day, quote, *, previous=None):
    if (previous is not None and minute_end(previous.sample_time) == minute_end(quote.sample_time)
            and (previous.price, previous.amount, previous.shares, previous.source)
            == (quote.price, quote.amount, quote.shares, quote.source)):
        return None
    return (day, quote.symbol, quote.sample_time, quote.source, quote.price, quote.amount, quote.shares,
            quote.upper, quote.timestamp, quote.observed_at)


def index_record(day, point):
    return day, point.sample_time, point.source, point.price, point.amount, point.reference


def write_tick(db, day, quote, *, previous=None):
    row = tick_record(day, quote, previous=previous)
    return bool(row and db.execute(TICK_INSERT, row).rowcount)


def write_index(db, day, point):
    db.execute(INDEX_INSERT, index_record(day, point))


def write_frames(db, frames):
    """The caller owns the transaction (including any synchronous signals and bars)."""
    db.executemany(TICK_INSERT, (row for ticks, _ in frames for row in ticks))
    db.executemany(INDEX_INSERT, (index for _, index in frames if index is not None))


def read_auction(db, day):
    row=db.execute("SELECT payload FROM sprite_auction WHERE day=?",(day,)).fetchone()
    return json.loads(row[0]) if row else None


def write_event(db, day, event):
    cur = db.execute("INSERT OR IGNORE INTO sprite_events VALUES(?,?,?,?,?)",
                     (day, event["symbol"], event["kind"] + (":" + event["sector"] if event.get("sector") else ""),
                      event["time"], json.dumps(event, ensure_ascii=False)))
    return bool(cur.rowcount)


def queue_alerts(db, day, items, *, stamp=None):
    lanes = defaultdict(list)
    for item in items:
        lanes[int(bool(item.get("holdingRisk")) or item.get("kind") in (IGNITION, RESEAL, SWEEP))].append(item)
    if stamp is None:
        stamp = time.time()
    db.executemany("INSERT INTO sprite_alert_jobs(day,stamp,payload,priority) VALUES(?,?,?,?)",
                   ((day, stamp, json.dumps(rows, ensure_ascii=False), priority) for priority, rows in lanes.items()))


def delivery_status(db, day):
    return dict(db.execute("SELECT state,COUNT(*) FROM sprite_cards WHERE day=? GROUP BY state", (day,)))


def recent_events(db, day, count=100):
    return [json.loads(payload) for (payload,) in db.execute(
        "SELECT payload FROM sprite_events WHERE day=? ORDER BY stamp DESC, symbol LIMIT ?", (day, count))]
