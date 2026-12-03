"""Persist manual and automatic observation pool views."""

import datetime as dt
import json

from market_ladder.feeds.market import SHANGHAI, decimal, limit_price, market_board, risky_name
from market_ladder.watch.selector import WATCH_POOL_LIMIT, quote_change

MANUAL_SECTOR = "focus:手动自选"
MANUAL_ROLE = "手动自选"


def read_pool(db, excluded_codes, *, source=None, target=None, adjusted=True):
    if source:
        query, args = "SELECT source_day,target_day,payload FROM observation_pool WHERE source_day=?", (source,)
    elif target:
        query, args = "SELECT source_day,target_day,payload FROM observation_pool WHERE target_day=?", (target,)
    else:
        query, args = "SELECT source_day,target_day,payload FROM observation_pool ORDER BY source_day DESC LIMIT 1", ()
    row = db.execute(query, args).fetchone()
    if row is None:
        return None
    source_day, target_day, payload = row
    pool = json.loads(payload)
    pool.setdefault("sourceDate", source_day)
    pool.setdefault("targetDate", target_day)
    pool["stocks"] = [row for row in pool["stocks"] if row["code"] not in excluded_codes]
    if adjusted:
        edits = {symbol: (action, payload) for symbol, action, payload in db.execute(
            "SELECT symbol,action,payload FROM watch_adjustment WHERE target_day=? ORDER BY symbol", (pool["targetDate"],))
            if symbol[2:] not in excluded_codes}
        automatic = {row["symbol"]: row for row in pool["stocks"]}
        manual = [dict(json.loads(payload), pinned=True) for symbol, (action, payload) in edits.items()
                  if action == "add" and symbol not in automatic]
        ordered = manual + [
            dict(row, pinned=True) if edits.get(symbol, (None,))[0] in ("pin", "add") else row
            for symbol, row in automatic.items() if edits.get(symbol, (None,))[0] != "remove"]
        ordered.sort(key=lambda row: not row.get("pinned", False))
        if len(ordered) > WATCH_POOL_LIMIT:
            pool["issues"].append(f"手动自选优先，观察池已按 {WATCH_POOL_LIMIT} 只上限截取")
        pool["stocks"] = ordered[:WATCH_POOL_LIMIT]
        if manual:
            pool["roles"] = list(dict.fromkeys([*(pool.get("roles") or
                                   [tag["role"] for stock in automatic.values() for tag in stock["tags"]]), MANUAL_ROLE]))
            pool["sectors"].append({"key": MANUAL_SECTOR, "name": MANUAL_ROLE, "kind": "focus",
                                    "count":0, "codes":[row["symbol"] for row in manual]})
    present = {row["symbol"] for row in pool["stocks"]}
    for sector in pool["sectors"]:
        sector["codes"] = [symbol for symbol in sector["codes"] if symbol in present]
    return pool


def adjust_watch_pool(db, excluded, target, code, action, *, live_quote=None):
    symbol = ("sh" if code.startswith("6") else "sz") + code
    if not market_board(symbol) or code in excluded or action not in {"add", "pin", "unpin", "remove"}:
        raise ValueError("股票代码或观察池操作无效")
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = read_pool(db, excluded, target=target)
        if not current:
            raise ValueError("该日暂无观察池")
        present = next((row for row in current["stocks"] if row["symbol"] == symbol), None)
        existing = db.execute("SELECT action,payload FROM watch_adjustment WHERE target_day=? AND symbol=?",
                              (target,symbol)).fetchone()
        if action == "unpin":
            db.execute("DELETE FROM watch_adjustment WHERE target_day=? AND symbol=? AND action='pin'", (target,symbol))
        else:
            payload = None
            if action == "add":
                original = read_pool(db, excluded, target=target, adjusted=False)
                if not present and len(current["stocks"]) >= WATCH_POOL_LIMIT:
                    raise ValueError(f"观察池已满 {WATCH_POOL_LIMIT} 只，请先移出一只")
                if any(row["symbol"] == symbol for row in original["stocks"]):
                    action = "pin"
                else:
                    entry = db.execute("SELECT payload FROM session WHERE day=?", (current["sourceDate"],)).fetchone()
                    session = json.loads(entry[0]) if entry else {}
                    quote = (session.get("observationQuotes") or {}).get(symbol) or {}
                    if not quote and live_quote and target == dt.datetime.now(SHANGHAI).date().isoformat():
                        date_stamp = target.replace("-", "")
                        reference = decimal(live_quote.get("previous"))
                        if (str(live_quote.get("stamp") or "").startswith(date_stamp) and reference and reference > 0
                                and decimal(live_quote.get("upper")) == limit_price(reference, symbol)):
                            quote = live_quote
                    close, upper = (decimal(quote.get(key)) for key in ("close", "upper"))
                    if (not quote or not close or not upper or not 0 < close <= upper or risky_name(quote.get("name")) or
                            (session.get("risk") or {}).get(symbol, {}).get("excluded")):
                        raise ValueError("该代码缺少当日有效报价或属于已排除股票")
                    payload = json.dumps({
                        "symbol":symbol, "code":code, "name":quote["name"], "market":market_board(symbol), "isST":False,
                        "close":float(close), "upper":float(upper),
                        "amount":float(decimal(quote.get("amount")) or 0), "change":quote_change(quote),
                        "turnover":float(value) if (value := decimal(quote.get("turnover"))) is not None else None,
                        "lhb":(session.get("lhb") or {}).get(code), "primaryRole":MANUAL_ROLE,
                        "tags":[{"sector":MANUAL_SECTOR, "role":MANUAL_ROLE}],
                    }, ensure_ascii=False)
            elif not present:
                raise ValueError("该股票当前未入池")
            elif action == "pin" and existing and existing[0] == "add":
                action, payload = existing
            db.execute("""INSERT INTO watch_adjustment VALUES(?,?,?,?)
                          ON CONFLICT(target_day,symbol) DO UPDATE SET action=excluded.action,payload=excluded.payload""",
                       (target,symbol,action,payload))
        return read_pool(db, excluded, target=target)
