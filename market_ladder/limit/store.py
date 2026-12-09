"""Atomic radar checkpoints, event tape and closing reconciliation."""
import datetime as dt
from market_ladder.core.fast_json import dumps_json_str, loads_json

from market_ladder.limit import floor
from market_ladder.feeds.market import decimal, SHANGHAI

from market_ladder.limit.engine import BROKEN, SEALED
from market_ladder.limit.alerts import recent_members, same_wave
from market_ladder.review.close_inputs import seal_value
from market_ladder.review.sectors import rank_groups


def encode(obj):
    return dumps_json_str(obj, allow_nan=False)


COLUMNS = ("day","symbol","state","first_touch","first_seal","last_seal","open_count","seal_peak",
           "seal_now","board_level","concepts","updated","payload")


def restore(db, radar):
    for symbol, raw in db.execute("SELECT symbol,payload FROM intraday_limit WHERE day=?", (radar.day,)):
        if symbol in radar.universe:
            radar.rows[symbol] = loads_json(raw)
            radar.hot.add(symbol)

    for symbol, raw in db.execute("SELECT symbol,payload FROM intraday_floor WHERE day=?", (radar.day,)):
        if symbol in radar.universe:
            row = loads_json(raw)
            radar.floor_rows[symbol] = row
            if not row["riskBlocked"]:
                radar.hot.add(symbol)


def add_close_groups(frame, session):
    """Re-rank the closing view with same-date constituent quotes, keeping tape coverage intact."""
    if (frame.get("status") not in ("盘后补录","收盘核验") or session.get("date") != frame["date"]
            or not session.get("membership") or not session.get("marketQuotes")):
        return False
    stocks = [dict(stock, groups=[]) for stock in frame["stocks"]]
    groups = rank_groups(session["membership"], stocks, session["marketQuotes"])
    if not any(group["sample"] for group in groups):
        return False
    frame.update(stocks=stocks, groups=groups, groupQuoteArchive=session.get("captured") or session["date"])
    return True


def update_archived_groups(db, session):
    saved = db.execute("SELECT payload FROM limit_radar_day WHERE day=?", (session["date"],)).fetchone()
    if saved:
        frame = loads_json(saved[0])
        if add_close_groups(frame, session):
            db.execute("UPDATE limit_radar_day SET payload=? WHERE day=?", (encode(frame),session["date"]))


def record_notices(db, day, frame, alerts):
    prior_waves = None
    lines = []
    for key, line in alerts:
        members = None
        pieces = key.split(":")
        if len(pieces) == 3 and pieces[1] in ("开板", "回封"):
            symbol = pieces[0]
            # Both directions share a rolling cooldown, including after a restart.
            latest = db.execute("""SELECT MAX(COALESCE(queued_at, CAST(substr(key,13) AS REAL)))
                FROM limit_radar_alert WHERE day=? AND (key GLOB ? OR key GLOB ?)""",
                (day, symbol+":开板:*", symbol+":回封:*")).fetchone()[0]
            if latest is not None and frame["updated"] - latest < 60:
                continue
        if key.startswith("floor-wave:"):
            latest = db.execute("""SELECT MAX(COALESCE(queued_at, CAST(substr(key,12) AS INTEGER))) FROM limit_radar_alert
                WHERE day=? AND key LIKE 'floor-wave:%'""", (day,)).fetchone()[0]
            if latest is not None and frame["updated"] - latest < 600:
                continue
        if key.startswith("sector:"):
            if prior_waves is None:
                prior_waves = [set(loads_json(raw)) for raw, in db.execute(
                    "SELECT members FROM limit_radar_alert WHERE day=? AND members IS NOT NULL", (day,))]
                sectors = {g["name"]:g for g in frame["sectors"]}
            symbols = set(recent_members(sectors[key.removeprefix("sector:")],frame["updated"]))
            if any(same_wave(symbols, prior) for prior in prior_waves):
                continue
            members = encode(sorted(symbols))
        inserted = db.execute("INSERT OR IGNORE INTO limit_radar_alert(day,key,members,queued_at) VALUES(?,?,?,?)",
                              (day,key,members,frame["updated"])).rowcount
        if inserted:
            lines.append(line)
            if members is not None:
                prior_waves.append(symbols)
    return lines


def flush(db, radar, frame=None, alerts=()):
    from market_ladder.sprite.store import queue_alerts
    records = []
    for symbol in radar.dirty:
        row = radar.rows[symbol]
        values = {**row,"day":radar.day,"concepts":encode(row["concepts"]),"payload":encode(row)}
        records.append(tuple(values[k] for k in COLUMNS))
    with db:
        db.executemany("INSERT OR REPLACE INTO intraday_limit VALUES("+",".join("?" for _ in COLUMNS)+")", records)
        db.executemany("INSERT OR REPLACE INTO intraday_floor VALUES(?,?,?)",
                       ((radar.day, s, encode(radar.floor_rows[s])) for s in radar.floor_dirty))
        db.executemany("""INSERT OR IGNORE INTO intraday_limit_event
            (day,symbol,stamp,kind,source,payload) VALUES(?,?,?,?,?,?)""", (
            (radar.day,e["symbol"],e["stamp"],e["kind"],e["source"],encode(e)) for e in radar.events))
        if frame is not None:
            db.execute("INSERT OR REPLACE INTO limit_radar_day VALUES(?,?)",(radar.day,encode(frame)))
        lines = record_notices(db,radar.day,frame,alerts)
        if lines:
            queue_alerts(db,radar.day,[{"kind":"涨停雷达摘要","lines":lines}],stamp=frame["updated"])
    radar.floor_dirty.clear()
    radar.events.clear()
    radar.dirty.clear()


def event_tape(db, day, recent=False):
    order = "DESC" if recent else "ASC"
    sql = f"SELECT payload FROM intraday_limit_event WHERE day=? ORDER BY stamp {order},id {order}"
    return [loads_json(raw) for raw, in db.execute(sql+(" LIMIT 60" if recent else ""), (day,))]


def report(db, day, *, timeline=False):
    row = db.execute("SELECT payload FROM limit_radar_day WHERE day=?", (day,)).fetchone()
    result = loads_json(row[0]) if row else {"date":day,"ready":False,"stocks":[],"broken":[],"groups":[],
                                             "metrics":{},"sectors":[],"coverage":{},"issues":[]}
    result.setdefault("floors", [])
    result.setdefault("floorWatch", [])
    result.setdefault("liveSectors", [])
    for key in ("floorUnsealed","floorFailed","floorProminentUnsealed"):
        result["metrics"].setdefault(key, None)
    result["events"] = event_tape(db,day,recent=not timeline)
    result["seats"] = [s for s, in db.execute("SELECT symbol FROM limit_radar_seat WHERE day=? ORDER BY symbol",(day,))]
    return result


def settle_archived_floors(db, session):
    """Fill missing final states only from dated closing quotes. Never infer an intraday unseal."""
    day, captured = session["date"], session.get("captured")
    quotes = session.get("marketQuotes")
    if not captured or not quotes:
        return
    try:
        stamp = dt.datetime.fromisoformat(captured)
    except (ValueError, TypeError):
        return
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=SHANGHAI)
    close_time = dt.datetime.combine(dt.date.fromisoformat(day), dt.time(15), SHANGHAI)
    if stamp < close_time:
        return
    rows, events, changes = [], [], []
    for symbol, raw in db.execute("SELECT symbol,payload FROM intraday_floor WHERE day=?", (day,)):
        row = loads_json(raw)
        rows.append(row)
        quote = quotes.get(symbol, {})
        price, lower = decimal(quote.get("close")), decimal(quote.get("lower") or row.get("lower"))
        if not (price and lower and row["first_down"] and row["state"] not in floor.FINISHED):
            continue
        row.update(close=float(price), rebound=float(100*(price/lower-1)),
                   aboveVwap=float(price)>=row["vwap"] if row.get("vwap") else None)
        floor.settle(row, price == lower, stamp.timestamp(), "收盘快照补核", events)
        changes.append((encode(row),day,symbol))
    if not changes:
        return
    saved = db.execute("SELECT payload FROM limit_radar_day WHERE day=?", (day,)).fetchone()
    with db:
        db.executemany("UPDATE intraday_floor SET payload=? WHERE day=? AND symbol=?", changes)
        db.executemany("""INSERT OR IGNORE INTO intraday_limit_event
            (day,symbol,stamp,kind,source,payload) VALUES(?,?,?,?,?,?)""", (
            (day,e["symbol"],e["stamp"],e["kind"],e["source"],encode(e)) for e in events))
        if saved:
            frame = loads_json(saved[0])
            frame["floors"], frame["floorWatch"], metrics = floor.snapshot(rows, stamp.timestamp())
            frame["metrics"].update(metrics)
            db.execute("UPDATE limit_radar_day SET payload=? WHERE day=?", (encode(frame),day))


def reconcile(db, session, annotations):
    day = session["date"]
    settle_archived_floors(db,session)
    frame = report(db,day,timeline=True)
    if not frame.get("ready"):
        return
    by_symbol = {r["symbol"]:r for r in frame["stocks"]+frame["broken"]}
    sealed = {s["symbol"] for s in session["stocks"]}
    conflicts = {}
    for stock in session["stocks"]:
        symbol = stock["symbol"]
        row = by_symbol.get(symbol)
        if not row:
            if frame.get("closePools",{}).get("sealed"):
                conflicts[symbol] = "收盘定榜与雷达封板池名单不符"
            continue
        evidence = annotations.get(stock["code"],{})
        fbt = seal_value(evidence.get("fbt"))
        opens = evidence.get("zbc")
        if ((row["firstSeal"] and fbt and row["firstSeal"]!=fbt)
                or (opens is not None and int(opens)!=row["openTimes"])
                or row["state"] in BROKEN):
            conflicts[symbol] = "首封、开板次数或收盘状态存在分歧"
        if row["firstSeal"]:
            stock["firstSeal"] = row["firstSeal"]
        stock["openTimes"] = row["openTimes"]
    for r in frame["stocks"]:
        if r["state"]=="封板收盘" and r["symbol"] not in sealed:
            conflicts[r["symbol"]] = "雷达封板收盘与定榜范围或核价不符"
    for r in by_symbol.values():
        east = r.get("eastClose")
        if east and ((east["state"]=="sealed") != (r["state"] in SEALED) or
                     east["openTimes"] is not None and east["openTimes"]!=r["openTimes"]):
            conflicts[r["symbol"]] = "盘中实录与东财收盘池有分歧"
    if conflicts:
        session["issues"].append({"label":"盘中实录与收盘定榜待复核 · "+"、".join(s[2:] for s in conflicts),"count":len(conflicts)})
    session["limitRadar"] = {k:frame[k] for k in ("broken","sectors","events","captured","metrics","floors","floorWatch")}
    session["limitRadar"]["conflicts"] = conflicts
    session["stocks"].sort(key=lambda r:(-r["streak"],r.get("firstSeal") or "99",-r["amount"],r["code"]))
