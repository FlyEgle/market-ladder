"""Lock the premarket pool, verify the auction and monitor official risks."""

import datetime as dt

from market_ladder.core.time_utils import day_time
from market_ladder.catalyst.funnel import CASH_MIN, RATIO_MIN, auction_plan
from market_ladder.catalyst.parsers import negative_notice
from market_ladder.catalyst.store import candidates, dump, last_draft, paused_until, state, update_candidate, write_scan
from market_ladder.feeds.disclosures import RISK_KEYWORDS, Restricted, auction_quotes, clock, cninfo
from market_ladder.feeds.market import decimal, limit_price, risky_name
from market_ladder.watch.adjustments import read_pool

ROLE = "盘前催化"
SLOTS = 6
CUTOFF = dt.time(9, 20)


def lock_pool(db, day, now, excluded):
    cutoff = day_time(day, CUTOFF)
    if now.date() != day or now < cutoff:
        return None
    key = day.isoformat()
    existing = state(db, key, "lock")
    if existing and existing["state"] == "locked":
        return existing
    verified_closed = state(db, key, "0915") or state(db, key, "0905") or state(db, key, "0850")
    if verified_closed and verified_closed["state"] == "closed":
        return None
    draft = last_draft(db, day, before=cutoff)
    if existing and not draft:
        return existing
    pool = read_pool(db, excluded, target=key)
    if not draft and pool is None:
        return None
    delayed = now > cutoff + dt.timedelta(minutes=2)
    # A late lock can recover the evidence, but the then-current manual watch membership is unknown.
    originals = {item["symbol"] for item in pool["stocks"]} if pool and not delayed else None
    missed_auction = now.time() >= dt.time(9, 30)
    result = {"state": "locked" if draft else "missed" if delayed else "missing",
              "originalCount": len(originals) if originals is not None else None,
              "draftState": draft.get("state"), "lockedAt": now.isoformat(timespec="seconds"),
              "recovered": bool(draft and delayed)}
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = state(db, key, "lock")
        if current and (current["state"] == "locked" or not draft):
            return current
        saved = 0
        for item in draft.get("rows", []):
            if saved >= SLOTS:
                break
            symbol = item["symbol"]
            if symbol[2:] in excluded:
                continue
            evidence = []
            for event in item["events"]:
                try:
                    seen = dt.datetime.fromisoformat(event["seen"])
                    released = (dt.date.fromisoformat(event["published"]) <= day if event["precision"] == "date"
                                else dt.datetime.fromisoformat(event["published"]) < cutoff)
                    if seen < cutoff and released:
                        evidence.append(event)
                except (ValueError, TypeError, KeyError):
                    continue
            if not evidence:
                continue
            candidate = {**item, "events": evidence, "role": ROLE, "covered": symbol in originals if originals is not None else None}
            if len(evidence) != len(item["events"]):
                candidate.pop("preDecision", None)
            cursor = db.execute("INSERT OR IGNORE INTO catalyst_candidate VALUES(?,?,?)", (key, symbol, dump(candidate)))
            saved += cursor.rowcount
        write_scan(db, key, "lock", "system", result, now)
        if draft and saved and missed_auction and not state(db, key, "auction"):
            write_scan(db, key, "auction", "system", {"state": "missed", "missing": saved}, now)
    return result


def auction_result(item, quote, day):
    stamp = str(quote.get("stamp") or "")
    if len(stamp) != 14 or not stamp.startswith(day.strftime("%Y%m%d")) or not "092500" <= stamp[8:] < "093000":
        return None
    if risky_name(quote.get("name")):
        return {"status": "risk", "label": "风险股 · 取消关注", "stamp": stamp[8:]}
    price, previous, opened, amount = (decimal(quote.get(field)) for field in ("close", "previous", "open", "amount"))
    if not (price and previous and min(price, previous) > 0 and amount is not None and amount >= 0):
        return None
    if opened and price != opened:
        return None
    defined_limit = limit_price(previous, item["symbol"])
    upper = decimal(quote.get("upper"))
    if upper != defined_limit or price > upper:
        return None
    gap = (price / previous - 1) * 100
    if amount == 0:
        return {"status": "no-match", "label": "竞价无成交 · 取消关注", "amount": 0., "stamp": stamp[8:]}
    plan = auction_plan(item["symbol"], item.get("typical"))
    typical = decimal(item.get("typical"))
    ratio = amount / typical if typical and typical > 0 else None
    enough = amount >= CASH_MIN and ratio is not None and ratio >= RATIO_MIN
    if price == upper:
        bid, bid_qty, ask, ask_qty = (decimal(quote.get(field)) for field in ("bid", "bidLots", "ask", "askLots"))
        multiplier = 1 if item["symbol"].startswith("sh688") else 100
        confirmed = bid == upper and bid_qty and bid_qty * multiplier * upper >= CASH_MIN and ask == 0 and ask_qty == 0
        status, label = ("sealed", "催化风向标 · 竞价一字封死") if confirmed else ("at-limit", "竞价涨停价 · 封单待核")
    elif gap <= 0 and not enough:
        status, label = "rejected", "市场不认 · 取消关注"
    elif enough and plan["gapMin"] <= gap <= plan["gapMax"]:
        status, label = "passed", "竞价通过 · 继续观察"
    else:
        status, label = "watch", "竞价未达标 · 仅观察"
    return {"status": status, "label": label, "price": float(price), "gap": float(gap), "amount": float(amount),
            "ratio": float(ratio) if ratio is not None else None, "stamp": stamp[8:]}


def auction(db, day):
    key = day.isoformat()
    pending = [item for item in candidates(db, key) if not item.get("auction")]
    if not pending or not dt.time(9,25,10) <= clock().time() < dt.time(9,30):
        return
    now = clock()
    if paused_until(db, "auction", now):
        return
    try:
        quotes = auction_quotes([item["symbol"] for item in pending])
    except Restricted as error:
        with db:
            write_scan(db, key, "auction", "auction", {"state": "error", "errors": [str(error)],
                       "retryAt": error.retry_at, "count": 0}, now)
        return
    stamp = clock()
    if stamp.date() != day or stamp.time() >= dt.time(9, 30):
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        latest = {item["symbol"]: item for item in candidates(db, key)}
        for item in pending:
            if (result := auction_result(item, quotes.get(item["symbol"], {}), day)) and not latest[item["symbol"]].get("auction"):
                update_candidate(db, key, {**latest[item["symbol"]], "auction": result})
        missing = sum(not item.get("auction") for item in candidates(db, key))
        write_scan(db, key, "auction", "system", {"state": "partial" if missing else "ok", "missing": missing}, stamp)


def monitor_risks(db, day, phase):
    key = day.isoformat()
    current = [item for item in candidates(db, key) if not item.get("risk")]
    if not current:
        return
    if retry_at := paused_until(db, "cninfo", clock()):
        with db:
            write_scan(db, key, phase, "cninfo", {"state": "error", "errors": ["源限流冷却"], "count": 0, "retryAt": retry_at}, clock())
        return
    items, coverage = cninfo(day, day, keywords=RISK_KEYWORDS, max_pages=2)
    indexed = {symbol: item for item in items if negative_notice(item["title"], day)
               for symbol in item["stocks"]}
    with db:
        db.execute("BEGIN IMMEDIATE")
        for item in candidates(db, key):
            event = indexed.get(item["symbol"])
            if not event or item.get("risk"):
                continue
            update_candidate(db, key, {**item, "risk": {field: event[field] for field in ("title", "url", "seen", "source", "published", "precision")}})
        write_scan(db, key, phase, "cninfo", coverage, clock())
