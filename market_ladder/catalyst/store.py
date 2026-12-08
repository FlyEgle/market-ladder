"""Local evidence, drafts and candidate persistence."""

import datetime as dt
import json

from market_ladder.core.retention import decode_archive
PHASES = ("evening", "0850", "0905", "0915", "manual")
MANUAL_RESULT = "盘前催化扫描结果 "


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def write_scan(db, day, phase, source, result, now):
    db.execute("""INSERT INTO catalyst_scan VALUES(?,?,?,?,?,?)
        ON CONFLICT(trade_day,phase,source) DO UPDATE SET
        stamp=excluded.stamp,state=excluded.state,payload=excluded.payload""",
        (day, phase, source, now.isoformat(timespec="seconds"), result["state"], dump(result)))


def state(db, day, phase, source="system"):
    row = db.execute("SELECT payload FROM catalyst_scan WHERE trade_day=? AND phase=? AND source=?",
                     (day, phase, source)).fetchone()
    return json.loads(row[0]) if row else None


def store_event(db, item):
    db.execute("""INSERT INTO catalyst_event VALUES(?,?,?,?,?)
        ON CONFLICT(source,source_id) DO UPDATE SET
        published=excluded.published,seen=min(catalyst_event.seen,excluded.seen),
        payload=json_set(excluded.payload,'$.seen',min(catalyst_event.seen,excluded.seen))""",
        (item["source"], item["id"], item["published"], item["seen"], dump(item)))


def cached_event(db, item):
    row = db.execute("SELECT payload FROM catalyst_event WHERE source=? AND source_id=?",
                     (item["source"], item["id"])).fetchone()
    return json.loads(row[0]) if row else {}


def archived(db, day):
    row = db.execute("SELECT payload FROM session WHERE day=?", (day,)).fetchone()
    return decode_archive(db, row[0]) if row else {}


def recent_leaders(db, end):
    rows = db.execute("""SELECT json_extract(payload,'$.stocks') FROM session
        WHERE day<=? ORDER BY day DESC LIMIT 10""", (end,))
    return {stock["symbol"] for (payload,) in rows if payload for stock in json.loads(payload)}


def paused_until(db, source, now):
    row = db.execute("""SELECT max(json_extract(payload,'$.retryAt')) FROM catalyst_scan
        WHERE source=? AND stamp>=?""", (source, (now-dt.timedelta(days=2)).isoformat(timespec="seconds"))).fetchone()
    stamp = row[0] if row else None
    return stamp if stamp and dt.datetime.fromisoformat(stamp) > now else None


def last_draft(db, day, *, before):
    marks = ",".join("?" for _ in PHASES)
    row = db.execute(f"""SELECT payload FROM catalyst_scan
        WHERE trade_day=? AND source='system' AND phase IN ({marks}) AND stamp<? AND state IN ('ok','partial')
        ORDER BY stamp DESC LIMIT 1""", (day.isoformat(), *PHASES, before.isoformat(timespec="seconds"))).fetchone()
    return json.loads(row[0]) if row else {}


def candidates(db, key):
    return [json.loads(payload) for (payload,) in db.execute(
        "SELECT payload FROM catalyst_candidate WHERE trade_day=? ORDER BY rowid", (key,))]


def update_candidate(db, day, item):
    db.execute("UPDATE catalyst_candidate SET payload=? WHERE trade_day=? AND symbol=?", (dump(item), day, item["symbol"]))
