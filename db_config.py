"""Shared SQLite connection settings for all workbench processes."""

import sqlite3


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
