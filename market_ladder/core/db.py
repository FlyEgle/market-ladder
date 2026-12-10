"""Shared SQLite connection settings for all workbench processes."""

import sqlite3


CARD_ATTEMPT_SCHEMA = """CREATE TABLE IF NOT EXISTS feishu_card_attempt(
    day TEXT NOT NULL, id TEXT NOT NULL, route TEXT NOT NULL, recipient TEXT NOT NULL,
    attempt INTEGER NOT NULL, started REAL NOT NULL, reason TEXT, http_status INTEGER, business_code INTEGER, request_id TEXT,
    PRIMARY KEY(day,id,route,recipient,attempt))"""

_SCHEMA = CARD_ATTEMPT_SCHEMA + ";\n" + """
        CREATE TABLE IF NOT EXISTS session (day TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS session_archive_state ON session(day,
            json_extract(payload,'$.captured'), json_extract(payload,'$.publishComplete'),
            json_extract(payload,'$.provisional'), instr(json_extract(payload,'$.issues'),'龙虎榜仍在分批披露'));
        CREATE INDEX IF NOT EXISTS session_repair_inputs ON session(day,
            json_extract(payload,'$.publishComplete'), json_extract(payload,'$.provisional'), json_extract(payload,'$.issues'));
        CREATE TABLE IF NOT EXISTS limit_reason_day(
            day TEXT NOT NULL, symbol TEXT NOT NULL, source TEXT NOT NULL, raw_reason TEXT,
            reason_tags TEXT NOT NULL, reason_summary TEXT, keywords TEXT NOT NULL, continue_day_text TEXT,
            captured_at TEXT NOT NULL, PRIMARY KEY(day,symbol,source));
        CREATE TABLE IF NOT EXISTS limit_reason_text(
            day TEXT NOT NULL, symbol TEXT NOT NULL, source TEXT NOT NULL, body TEXT NOT NULL,
            PRIMARY KEY(day,symbol,source));
        CREATE TABLE IF NOT EXISTS limit_reason_meta(
            day TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL, total INTEGER NOT NULL,
            covered INTEGER NOT NULL, stats_json TEXT, warnings_json TEXT, captured_at TEXT NOT NULL,
            PRIMARY KEY(day,source));
        CREATE TABLE IF NOT EXISTS manual_theme_notes(
            id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, symbol TEXT, theme TEXT,
            source_label TEXT NOT NULL, reason TEXT, summary TEXT, stage TEXT, updated_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS manual_theme_day ON manual_theme_notes(day,symbol);
        CREATE TABLE IF NOT EXISTS maintenance_run(day TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS archive_quote_extras(day TEXT PRIMARY KEY, payload BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS market_daily_quotes(
            day TEXT NOT NULL, symbol TEXT NOT NULL, close REAL NOT NULL, previous REAL, amount REAL NOT NULL,
            turnover REAL, PRIMARY KEY(day,symbol));
        CREATE INDEX IF NOT EXISTS market_daily_quotes_symbol_day ON market_daily_quotes(symbol,day);
        CREATE TABLE IF NOT EXISTS rotation_day(
            day TEXT NOT NULL, group_key TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(day,group_key));
        CREATE TABLE IF NOT EXISTS curated_rotation_day(
            day TEXT NOT NULL, group_key TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(day,group_key));
        CREATE TABLE IF NOT EXISTS market_attention(
            day TEXT PRIMARY KEY, market_amount REAL, median_turnover REAL, amount_pct60 REAL, amount_pct250 REAL,
            amount_peak_ratio REAL, hot_top20_sum REAL, hot_top20_median REAL, hot_source TEXT, hot_captured_at TEXT,
            wechat_index REAL, douyin_index REAL, note TEXT, updated_at TEXT);
        CREATE TABLE IF NOT EXISTS fundamentals
            (day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT, PRIMARY KEY(day, symbol));
        CREATE TABLE IF NOT EXISTS detail
            (day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(day, symbol));
        CREATE TABLE IF NOT EXISTS holdings(
            symbol TEXT PRIMARY KEY, code TEXT NOT NULL, name TEXT NOT NULL, cost REAL, stop_loss REAL,
            note TEXT, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS trade_outcomes(
            id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT NOT NULL,
            exit_price REAL, exit_reason TEXT NOT NULL, created_at TEXT NOT NULL, request_id TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS judgments(
            id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT NOT NULL UNIQUE, day TEXT NOT NULL,
            author TEXT NOT NULL, scope TEXT NOT NULL, target TEXT NOT NULL, direction TEXT NOT NULL,
            confidence TEXT NOT NULL, timeframe_days TEXT NOT NULL, band_pct REAL NOT NULL, criteria TEXT NOT NULL,
            reasoning TEXT NOT NULL, created_at TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}');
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
        CREATE TABLE IF NOT EXISTS intraday_floor (
            day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(day,symbol));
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

        CREATE TABLE IF NOT EXISTS review_pool_receipt (
            recipient TEXT NOT NULL, source_day TEXT NOT NULL, target_day TEXT NOT NULL,
            members TEXT NOT NULL, pending TEXT, state TEXT NOT NULL DEFAULT 'ready',
            attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
            revision INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(recipient,source_day));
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
    for column in ("open", "low", "upper"):
        ensure_column(db, "market_daily_quotes", column, "REAL")
    ensure_column(db, "market_attention", "median_turnover", "REAL")
    ensure_column(db, "market_attention", "hot_captured_at", "TEXT")
    ensure_column(db, "sprite_ticks", "market_stamp", "REAL")
    ensure_column(db, "sprite_ticks", "received_at", "REAL")
    ensure_column(db, "sprite_alert_jobs", "priority", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(db, "sprite_card_delivery", "priority", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(db, "lhb_seat_alias", "style", "TEXT NOT NULL DEFAULT ''")
    ensure_column(db, "limit_radar_alert", "members", "TEXT")
    ensure_column(db, "limit_radar_alert", "queued_at", "REAL")


def open_database(path):
    db = connect_sqlite(path)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        initialize(db)
    except BaseException:
        db.close()
        raise
    return db
