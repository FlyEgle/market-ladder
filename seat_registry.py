"""Local catalogue of disclosed seats, published aliases, and appearance history."""

import hashlib
import json
import logging
import re
import unicodedata
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP
from pathlib import Path
from urllib.parse import urlsplit

from market_data import decimal
from db_config import ensure_column

LOG = logging.getLogger("seats")
ALIASES = Path(__file__).with_name("seat_aliases.json")
DISCLOSURE_SOURCE = "东方财富龙虎榜 / adata"
KIND_LABELS = {"institution": "机构专用", "connect": "股通专用", "branch": "券商席位", "unknown": "类型待核"}
STYLES = {"positive", "negative", "retail"}


def normalize(name):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", name))


def seat_key(name):
    return hashlib.sha256(normalize(name).encode()).hexdigest()[:24]


def seat_kind(name):
    name = normalize(name)
    if re.fullmatch(r"机构专用(?:交易单元)?", name):
        return "institution"
    if re.fullmatch(r"(?:北向)?[沪深]股通(?:专用|交易单元)", name):
        return "connect"
    return "branch" if name.endswith(("营业部", "分公司", "总部")) else "unknown"


def init_seats(db):
    db.executescript("""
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
    """)
    ensure_column(db, "lhb_seat_alias", "style", "TEXT NOT NULL DEFAULT ''")


def load_aliases():
    try:
        data = json.loads(ALIASES.read_text(encoding="utf-8"))
        checked_on = date.fromisoformat(data["checkedOn"]).isoformat()
        rows = []
        for item in data["entries"]:
            name, alias, source, url = (item[field].strip() for field in ("name", "alias", "source", "url"))
            style = item["style"]
            link = urlsplit(url)
            if not (name and alias and source and link.scheme == "https" and link.netloc
                    and seat_kind(name) == "branch" and style in STYLES):
                raise ValueError("席位别名证据无效")
            rows.append((seat_key(name), name, alias, source, url, item["sourceDate"], checked_on, style))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        LOG.warning("席位别名配置未更新：%s", type(error).__name__)
        return None
    return rows


def alias_styles():
    result = defaultdict(set)
    for key, _, alias, _, _, _, _, style in load_aliases() or []:
        result[key].add((alias, style))
    return result


def sync_aliases(db):
    rows = load_aliases()
    if rows is None:
        return
    with db:
        db.executemany("INSERT OR IGNORE INTO lhb_seat VALUES(?,?,'branch')", ((row[0], row[1]) for row in rows))
        db.execute("DELETE FROM lhb_seat_alias")
        db.executemany("INSERT INTO lhb_seat_alias VALUES(?,?,?,?,?,?,?)",
                       ((key, alias, source, url, stamp, checked_on, style) for key, _, alias, source, url, stamp, checked_on, style in rows))


def fen(value):
    amount = decimal(value)
    return int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP)) if amount is not None else None


def record_seats(db, day, stocks):
    """Refresh only disclosed groups with data. Retain anonymous rows individually."""
    for stock in stocks:
        for report in stock["lhb"].get("seatReports", []):
            reason = report["reason"]
            group = []
            for seat in report.get("seats", []):
                name = seat.get("name") or ""
                if not normalize(name):
                    continue
                key = seat_key(name)
                db.execute("INSERT OR IGNORE INTO lhb_seat VALUES(?,?,?)", (key, name, seat_kind(name)))
                group.append((day, stock["code"], reason, len(group), key, name, stock["name"],
                              seat.get("providerCode"), DISCLOSURE_SOURCE, bool(report.get("multiday")),
                              fen(seat.get("buy")), fen(seat.get("sell")), fen(seat.get("net"))))
            if group:
                db.execute("DELETE FROM lhb_seat_record WHERE day=? AND stock_code=? AND reason=?", (day, stock["code"], reason))
                db.executemany("INSERT INTO lhb_seat_record VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", group)


def available(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lhb_seat'").fetchone() is not None


def aliases_by_key(db):
    aliases = defaultdict(list)
    if available(db):
        has_styles = "style" in {row[1] for row in db.execute("PRAGMA table_info(lhb_seat_alias)")}
        style = "style" if has_styles else "''"
        for key, alias, source, url, stamp, checked, tone in db.execute(
            f"SELECT seat_key,alias,source,source_url,source_date,checked_on,{style} FROM lhb_seat_alias ORDER BY alias,source,source_url"
        ):
            aliases[key].append({"name": alias, "source": source, "url": url, "sourceDate": stamp, "checkedOn": checked, "style": tone})
    return aliases


def annotated_stocks(stocks, aliases):
    for stock in stocks:
        reports = stock["lhb"].get("seatReports")
        if not reports:
            continue
        stock["lhb"] = {**stock["lhb"], "seatReports": [
            {**report, "seats": [{**seat, "seatKey": (key := seat_key(seat["name"])), "kind": seat_kind(seat["name"]),
                                  "aliases": aliases.get(key, [])} for seat in report["seats"]]}
            for report in reports]}


def catalogue(db, excluded):
    if not available(db):
        return []
    aliases = aliases_by_key(db)
    keys = tuple(sorted(excluded))
    permitted = f"WHERE stock_code NOT IN ({','.join('?' for _ in keys)})" if keys else ""
    rows = db.execute(f"""
        SELECT s.seat_key, s.name, s.kind, COUNT(r.stock_code), COUNT(DISTINCT r.day), MIN(r.day), MAX(r.day)
        FROM lhb_seat AS s
        LEFT JOIN (SELECT * FROM lhb_seat_record {permitted}) AS r USING(seat_key)
        GROUP BY s.seat_key ORDER BY COUNT(r.stock_code) DESC, s.name
    """, keys)
    return [{"key": key, "name": name, "kind": kind, "count": count, "days": days, "first": first, "last": last,
             "aliases": aliases.get(key, [])} for key, name, kind, count, days, first, last in rows if count or key in aliases]


def seat_history(db, key, excluded):
    if not available(db) or not re.fullmatch(r"[0-9a-f]{24}", key):
        return None
    seat = db.execute("SELECT name,kind FROM lhb_seat WHERE seat_key=?", (key,)).fetchone()
    if not seat:
        return None
    codes = tuple(sorted(excluded))
    permitted = f"AND stock_code NOT IN ({','.join('?' for _ in codes)})" if codes else ""
    rows = db.execute(f"""
        SELECT day,stock_code,stock_name,reported_name,provider_code,reason,multiday,buy_fen,sell_fen,net_fen,source
        FROM lhb_seat_record WHERE seat_key=? {permitted}
        ORDER BY day DESC,stock_code,reason,record_no LIMIT 100
    """, (key, *codes))
    return {"seat": seat[0], "kind": seat[1], "aliases": aliases_by_key(db).get(key, []),
            "records": [{"day": day, "code": code, "name": name, "reportedName": reported, "providerCode": provider,
                         "reason": reason, "multiday": bool(multi), "source": source,
                         **{k: v / 100 if v is not None else None for k, v in zip(("buy", "sell", "net"), (buy, sell, net))}}
                        for day, code, name, reported, provider, reason, multi, buy, sell, net, source in rows]}
