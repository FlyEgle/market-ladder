"""Shared SQLite connection settings for all workbench processes."""

import sqlite3


_SCHEMA = """
        CREATE TABLE IF NOT EXISTS session (day TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS fundamentals
            (day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT, PRIMARY KEY(day, symbol));
        CREATE TABLE IF NOT EXISTS detail
            (day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(day, symbol));
        CREATE TABLE IF NOT EXISTS observation_pool
            (source_day TEXT PRIMARY KEY, target_day TEXT NOT NULL UNIQUE, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS watch_adjustment (
            target_day TEXT NOT NULL, symbol TEXT NOT NULL, action TEXT NOT NULL, payload TEXT,
            PRIMARY KEY(target_day,symbol)
        );


        CREATE TABLE IF NOT EXISTS lhb_seat (
            seat_key TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS lhb_seat_alias (
            seat_key TEXT NOT NULL REFERENCES lhb_seat(seat_key), alias TEXT NOT NULL,
            source TEXT NOT NULL, source_url TEXT NOT NULL, source_date TEXT, checked_on TEXT NOT NULL,
            style TEXT NOT NULL,
            PRIMARY KEY(seat_key, alias, source_url)
        );
        CREATE TABLE IF NOT EXISTS lhb_seat_record (
            day TEXT NOT NULL, stock_code TEXT NOT NULL, reason TEXT NOT NULL, record_no INTEGER NOT NULL,
            seat_key TEXT NOT NULL REFERENCES lhb_seat(seat_key), reported_name TEXT NOT NULL,
            stock_name TEXT NOT NULL, provider_code TEXT, source TEXT NOT NULL, multiday INTEGER NOT NULL,
            buy_fen INTEGER, sell_fen INTEGER, net_fen INTEGER,
            PRIMARY KEY(day, stock_code, reason, record_no)
        );
        CREATE INDEX IF NOT EXISTS lhb_seat_recent
            ON lhb_seat_record(seat_key, day DESC, stock_code, reason);


        CREATE TABLE IF NOT EXISTS sprite_sessions (day TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS intraday_limit (
            day TEXT NOT NULL, symbol TEXT NOT NULL, state TEXT NOT NULL, first_touch REAL,
            first_seal REAL, last_seal REAL, open_count INTEGER NOT NULL, seal_peak REAL, seal_now REAL,
            board_level INTEGER NOT NULL, concepts TEXT NOT NULL, updated REAL NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(day,symbol));
        CREATE TABLE IF NOT EXISTS intraday_limit_event (
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, symbol TEXT NOT NULL, stamp REAL NOT NULL,
            kind TEXT NOT NULL, source TEXT NOT NULL, payload TEXT NOT NULL,
            UNIQUE(day,symbol,stamp,kind));
        CREATE INDEX IF NOT EXISTS limit_day_events ON intraday_limit_event(day,stamp,id);
        CREATE TABLE IF NOT EXISTS limit_radar_day (day TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS limit_radar_alert (
            day TEXT NOT NULL, key TEXT NOT NULL, members TEXT, PRIMARY KEY(day,key));
        CREATE TABLE IF NOT EXISTS limit_radar_seat (
            day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(day,symbol));
        CREATE TABLE IF NOT EXISTS sprite_warm_attempt (
            day TEXT NOT NULL, symbol TEXT NOT NULL, PRIMARY KEY(day,symbol));
        CREATE TABLE IF NOT EXISTS sprite_bars (
            day TEXT NOT NULL, symbol TEXT NOT NULL, width INTEGER NOT NULL, slot INTEGER NOT NULL,
            opened REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, closed REAL NOT NULL,
            amount REAL NOT NULL, shares REAL, source TEXT NOT NULL, quality INTEGER NOT NULL,
            PRIMARY KEY(day,symbol,width,slot));
        CREATE INDEX IF NOT EXISTS sprite_bars_by_symbol ON sprite_bars(symbol,width,day,slot);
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


        CREATE TABLE IF NOT EXISTS catalyst_event (
            source TEXT NOT NULL, source_id TEXT NOT NULL, published TEXT NOT NULL,
            seen TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(source,source_id));
        CREATE INDEX IF NOT EXISTS catalyst_event_published ON catalyst_event(published);
        CREATE TABLE IF NOT EXISTS catalyst_scan (
            trade_day TEXT NOT NULL, phase TEXT NOT NULL, source TEXT NOT NULL, stamp TEXT NOT NULL,
            state TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(trade_day,phase,source));
        CREATE TABLE IF NOT EXISTS catalyst_candidate (
            trade_day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(trade_day,symbol));


        CREATE TABLE IF NOT EXISTS catalyst_personal (
            id TEXT PRIMARY KEY, target_day TEXT, approved_at TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS catalyst_personal_target ON catalyst_personal(target_day,approved_at);

        CREATE TABLE IF NOT EXISTS delivery (recipient TEXT NOT NULL, item TEXT NOT NULL, PRIMARY KEY(recipient,item));
"""


def connect_sqlite(path):
    db = sqlite3.connect(path, timeout=15)
    db.execute("PRAGMA busy_timeout=15000")
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def ensure_column(db, table, column, declaration):
    def present():
        return any(row[1] == column for row in db.execute(f"PRAGMA table_info({table})"))

    if not present():
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not present():
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def initialize(db):
    db.executescript(_SCHEMA)
    ensure_column(db, "sprite_ticks", "market_stamp", "REAL")
    ensure_column(db, "sprite_ticks", "received_at", "REAL")
    ensure_column(db, "sprite_alert_jobs", "priority", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(db, "sprite_card_delivery", "priority", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(db, "lhb_seat_alias", "style", "TEXT NOT NULL DEFAULT ''")
    ensure_column(db, "limit_radar_alert", "members", "TEXT")


def open_database(path):
    db = connect_sqlite(path)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        initialize(db)
    except BaseException:
        db.close()
        raise
    return db
