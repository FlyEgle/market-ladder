"""Local minute archives and the alert outbox."""

import json
import sqlite3
from collections import defaultdict

from sprite_signals import Bar, bar_segment, baseline

LIVE_SLOTS = {slot for slot in range(571, 896) if bar_segment(slot)}

def open_store(path):
    db = sqlite3.connect(path, timeout=8)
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
            PRIMARY KEY(day,symbol,stamp,source));
        CREATE TABLE IF NOT EXISTS sprite_events (
            day TEXT NOT NULL, symbol TEXT NOT NULL, kind TEXT NOT NULL, stamp REAL NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(day,symbol,kind,stamp));
        CREATE TABLE IF NOT EXISTS sprite_cards (
            day TEXT NOT NULL, id TEXT NOT NULL, stamp REAL NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL,
            PRIMARY KEY(day,id));
    """)
    return db


def write_bars(db, symbol, width, rows):
    def records():
        for day, bar in rows:
            quality = 3 if bar.source in ("通达信1分K", "BaoStock 5分K") else 2 if bar.source == "腾讯分时" else 1
            yield (day, symbol, width, bar.slot, bar.open, bar.high, bar.low, bar.close,
                   bar.amount, bar.shares, bar.source, quality)

    db.executemany("""INSERT INTO sprite_bars VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(day,symbol,width,slot) DO UPDATE SET opened=excluded.opened, high=excluded.high, low=excluded.low,
        closed=excluded.closed, amount=excluded.amount, shares=excluded.shares, source=excluded.source,
        quality=excluded.quality WHERE excluded.quality >= sprite_bars.quality""", records())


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
            {symbol: sum(LIVE_SLOTS <= slots.keys() for slots in bars.values())
             for symbol, bars in rows.items()})


def write_tick(db, day, quote):
    db.execute("INSERT OR IGNORE INTO sprite_ticks VALUES(?,?,?,?,?,?,?,?)",
               (day, quote.symbol, quote.timestamp, quote.source, quote.price, quote.amount, quote.shares, quote.upper))


def write_event(db, day, event):
    cur = db.execute("INSERT OR IGNORE INTO sprite_events VALUES(?,?,?,?,?)",
                     (day, event["symbol"], event["kind"], event["time"], json.dumps(event, ensure_ascii=False)))
    return bool(cur.rowcount)


def recent_events(db, day, count=100):
    return [json.loads(payload) for (payload,) in db.execute(
        "SELECT payload FROM sprite_events WHERE day=? ORDER BY stamp DESC, symbol LIMIT ?", (day, count))]
