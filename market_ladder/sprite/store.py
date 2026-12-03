"""Local minute archives and the alert outbox."""

import json
import time
from collections import defaultdict

from market_ladder.core.models import Bar
from market_ladder.core.time_utils import bar_segment, minute_end
from market_ladder.sprite.engine import baseline
from market_ladder.core.db import open_database as open_store
from market_ladder.sprite.resonance import RESEAL, SWEEP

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


def references(db, symbols, day):
    dates = dates_before(db, day)[-20:]
    if not dates:
        return {}, {}
    rows = {symbol: history(db, symbol, 1, dates[0], dates[-1]) for symbol in symbols}
    return ({symbol: baseline(bars, dates) for symbol, bars in rows.items()},
            {symbol: sum(LIVE_SLOTS <= slots.keys() and any(bar.amount > 0 for bar in slots.values()) for slots in bars.values())
             for symbol, bars in rows.items()})


def write_tick(db, day, quote, *, previous=None):
    if (previous is not None and minute_end(previous.sample_time) == minute_end(quote.sample_time)
            and (previous.price, previous.amount, previous.shares, previous.source)
            == (quote.price, quote.amount, quote.shares, quote.source)):
        return False
    cursor = db.execute("""INSERT OR IGNORE INTO sprite_ticks
               (day,symbol,stamp,source,price,amount,shares,upper,market_stamp,received_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
               (day, quote.symbol, quote.sample_time, quote.source, quote.price, quote.amount, quote.shares,
                quote.upper, quote.timestamp, quote.observed_at))
    return bool(cursor.rowcount)


def write_index(db, day, point):
    db.execute("INSERT OR IGNORE INTO sprite_index VALUES(?,?,?,?,?,?)",
               (day,point.sample_time,point.source,point.price,point.amount,point.reference))


def read_auction(db, day):
    row=db.execute("SELECT payload FROM sprite_auction WHERE day=?",(day,)).fetchone()
    return json.loads(row[0]) if row else None


def write_event(db, day, event):
    cur = db.execute("INSERT OR IGNORE INTO sprite_events VALUES(?,?,?,?,?)",
                     (day, event["symbol"], event["kind"] + (":" + event["sector"] if event.get("sector") else ""),
                      event["time"], json.dumps(event, ensure_ascii=False)))
    return bool(cur.rowcount)


def queue_alerts(db, day, items):
    lanes = defaultdict(list)
    for item in items:
        lanes[int(item.get("kind") in (RESEAL, SWEEP))].append(item)
    stamp = time.time()
    db.executemany("INSERT INTO sprite_alert_jobs(day,stamp,payload,priority) VALUES(?,?,?,?)",
                   ((day, stamp, json.dumps(rows, ensure_ascii=False), priority) for priority, rows in lanes.items()))


def delivery_status(db, day):
    return dict(db.execute("SELECT state,COUNT(*) FROM sprite_cards WHERE day=? GROUP BY state", (day,)))


def recent_events(db, day, count=100):
    return [json.loads(payload) for (payload,) in db.execute(
        "SELECT payload FROM sprite_events WHERE day=? ORDER BY stamp DESC, symbol LIMIT ?", (day, count))]
