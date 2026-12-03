"""Local minute archives and the alert outbox."""

import json
import time
from collections import defaultdict

from sprite_signals import Bar, bar_segment, baseline
from db_config import connect_sqlite, ensure_column
from dragon import RESEAL, SWEEP

LIVE_SLOTS = {slot for slot in range(571, 896) if bar_segment(slot)}

def open_store(path):
    db = connect_sqlite(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sprite_sessions (day TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS sprite_bars (
            day TEXT NOT NULL, symbol TEXT NOT NULL, width INTEGER NOT NULL, slot INTEGER NOT NULL,
            opened REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, closed REAL NOT NULL,
            amount REAL NOT NULL, shares REAL, source TEXT NOT NULL, quality INTEGER NOT NULL,
            PRIMARY KEY(day,symbol,width,slot));
        CREATE TABLE IF NOT EXISTS sprite_ticks (
            day TEXT NOT NULL, symbol TEXT NOT NULL, stamp REAL NOT NULL, source TEXT NOT NULL,
            price REAL NOT NULL, amount REAL NOT NULL, shares REAL NOT NULL, upper REAL NOT NULL,
            market_stamp REAL, received_at REAL,
            PRIMARY KEY(day,symbol,stamp,source));
        CREATE TABLE IF NOT EXISTS sprite_events (
            day TEXT NOT NULL, symbol TEXT NOT NULL, kind TEXT NOT NULL, stamp REAL NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(day,symbol,kind,stamp));
        CREATE TABLE IF NOT EXISTS sprite_cards (
            day TEXT NOT NULL, id TEXT NOT NULL, stamp REAL NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL,
            PRIMARY KEY(day,id));
        CREATE TABLE IF NOT EXISTS sprite_index (
            day TEXT NOT NULL, stamp REAL NOT NULL, source TEXT NOT NULL, price REAL NOT NULL,
            amount REAL NOT NULL, reference REAL NOT NULL, PRIMARY KEY(day,stamp,source));
        CREATE TABLE IF NOT EXISTS sprite_auction (day TEXT PRIMARY KEY,payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sprite_alert_jobs (
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, stamp REAL NOT NULL, payload TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS sprite_alert_jobs_day ON sprite_alert_jobs(day,stamp,id);
        CREATE TABLE IF NOT EXISTS sprite_card_delivery (
            day TEXT NOT NULL, id TEXT NOT NULL, recipient TEXT NOT NULL, due REAL NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, priority INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day,id));
    """)
    ensure_column(db, "sprite_ticks", "market_stamp", "REAL")
    ensure_column(db, "sprite_ticks", "received_at", "REAL")
    ensure_column(db, "sprite_alert_jobs", "priority", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(db, "sprite_card_delivery", "priority", "INTEGER NOT NULL DEFAULT 0")
    return db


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


def write_tick(db, day, quote):
    db.execute("""INSERT OR IGNORE INTO sprite_ticks
               (day,symbol,stamp,source,price,amount,shares,upper,market_stamp,received_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
               (day, quote.symbol, quote.sample_time, quote.source, quote.price, quote.amount, quote.shares,
                quote.upper, quote.timestamp, quote.observed_at))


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
