"""Settle shadow outcomes and expose the report views."""

import datetime as dt
import json
import math
from decimal import Decimal as D
from contextlib import suppress

from market_ladder.catalyst.pipeline import SCAN_ERRORS, calendar
from market_ladder.catalyst.selection import PREVIEW_SLOTS
from market_ladder.catalyst.personal_store import merge_rows

from market_ladder.catalyst.funnel import NEWS_DIGEST, decorate
from market_ladder.catalyst.session import CUTOFF, ROLE
from market_ladder.catalyst.store import PHASES, archived, candidates, state, last_draft, update_candidate, write_scan
from market_ladder.core.time_utils import day_time
from market_ladder.feeds.disclosures import SourceError, auction_quotes, clock
from market_ladder.feeds.market import api_rows, bao_connection, day_history, decimal, price_tick, snapshot_bar
from market_ladder.watch.adjustments import read_pool


def usable(item):
    result = item.get("auction") or {}
    return result.get("status") in {"passed", "watch", "rejected"} and result.get("price", 0) > 0


def quote_bar(row, day):
    cleaned = snapshot_bar(row, day)
    return {**cleaned, "preclose": cleaned["previous"]} if cleaned else None


def settle(db, today, phase):
    floor = (today - dt.timedelta(days=14)).isoformat()
    entries = [(key, item) for key, in db.execute("SELECT DISTINCT trade_day FROM catalyst_candidate WHERE trade_day>=? AND trade_day<=?",
               (floor, today.isoformat())) for item in candidates(db, key) if usable(item) and
               (item.get("dayClose") is None or (item.get("nextHigh") is None and not item.get("settlementNote")))]
    if not entries:
        return
    updated = []
    try:
        bs = bao_connection()
    except SCAN_ERRORS:
        bs = None
    try:
        dates = []
        if bs:
            with suppress(*SCAN_ERRORS):
                dates = calendar(bs, today)
        # With an unavailable exchange calendar, never skip a missing intervening archive.
        next_dates = dict(zip(dates, dates[1:]))
        archives = {}
        today_key = today.isoformat()
        archives[today_key] = archived(db, today_key).get("observationQuotes", {})
        today_symbols = {item["symbol"] for key, item in entries if key == today_key or next_dates.get(key) == today_key}
        needs_quote = [symbol for symbol in sorted(today_symbols) if not quote_bar(archives[today_key].get(symbol, {}), today)][:36]
        if needs_quote and dt.time(15, 15) <= clock().time():
            with suppress(SourceError):
                archives[today_key].update(auction_quotes(needs_quote))
        for key, item in entries[:42]:
            symbol = item["symbol"]
            next_day = next_dates.get(key)
            end = max(key, next_day if next_day and next_day <= today.isoformat() else key)
            needed = ([key] if item.get("dayClose") is None else []) + ([end] if end != key and item.get("nextHigh") is None else [])
            bars, patch = {}, {}
            for stamp in needed:
                if stamp not in archives:
                    archives[stamp] = archived(db, stamp).get("observationQuotes", {})
                if bar := quote_bar(archives[stamp].get(symbol, {}), dt.date.fromisoformat(stamp)):
                    bars[stamp] = bar
            if bs and set(needed) - bars.keys():
                try:
                    bars.update({stamp: bar for stamp, bar in day_history(bs, symbol, dt.date.fromisoformat(key),
                                 dt.date.fromisoformat(end)).items() if stamp in needed and stamp not in bars})
                except SCAN_ERRORS:
                    pass
            day_bar = bars.get(key) or {}
            close = decimal(item.get("dayClose")) or decimal(day_bar.get("close"))
            if close and close > 0 and day_bar.get("tradestatus") == "1":
                patch["dayClose"] = float(close)
            if close and close > 0 and end != key and (second := bars.get(end)):
                high, reference = decimal(second.get("high")), decimal(second.get("preclose"))
                if second.get("tradestatus") == "0":
                    patch["settlementNote"] = "次交易日停牌"
                elif high and reference and min(high, reference) > 0:
                    if price_tick(reference) != price_tick(close):
                        patch["settlementNote"] = "次日参考价改变，已排除跨除权溢价"
                    else:
                        patch["nextHigh"] = float(high)
            if patch:
                updated.append((key, symbol, patch))
    finally:
        if bs:
            with suppress(OSError, RuntimeError, AttributeError):
                bs.logout()
    with db:
        db.execute("BEGIN IMMEDIATE")
        latest = {}
        for key, symbol, patch in updated:
            if key not in latest:
                latest[key] = {item["symbol"]: item for item in candidates(db, key)}
            update_candidate(db, key, {**latest[key][symbol], **patch})
        write_scan(db, today.isoformat(), phase, "system", {"state": "ok", "updated": len(updated)}, clock())


def metrics(rows, original_known):
    comparable = [item for item in rows if usable(item)]
    auction_rows = [item["auction"] for item in rows if item.get("auction")]
    close = [(item["dayClose"] / item["auction"]["price"] - 1) * 100 for item in comparable if item.get("dayClose")]
    high = [(item["nextHigh"] / item["auction"]["price"] - 1) * 100 for item in comparable if item.get("nextHigh")]
    fades = sum(item["auction"]["gap"] >= 2 and decimal(item["dayClose"]) <= decimal(item["auction"]["price"]) * D(".97")
                for item in comparable if item.get("dayClose"))
    valid = [result for result in auction_rows if "price" in result or result["status"] == "no-match"]
    passed = sum(result["status"] == "passed" for result in valid)
    return {"count": len(rows), "new": sum(item["covered"] is False for item in rows) if original_known else None,
            "passed": passed, "quoted": len(valid), "passRate": passed / len(valid) if valid else None,
            "sealed": sum(result["status"] == "sealed" for result in valid),
            "atLimit": sum(result["status"] == "at-limit" for result in valid),
            "missing": len(rows) - len(auction_rows), "risk": len(auction_rows)-len(valid), "comparable": len(comparable),
            "close": sum(close) / len(close) if close else None, "closeN": len(close),
            "nextHigh": sum(high) / len(high) if high else None, "nextN": len(high),
            "fadeRate": fades / len(close) if close else None, "fadeN": fades}


def detail_candidate(db, day, symbol):
    row = db.execute("SELECT payload FROM catalyst_candidate WHERE trade_day=? AND symbol=?", (day, symbol)).fetchone()
    if row:
        return json.loads(row[0])
    date = dt.date.fromisoformat(day)
    draft = last_draft(db, date, before=day_time(date, CUTOFF))
    if not state(db, day, "lock"):
        rows = merge_rows(db,day,day_time(date,CUTOFF),draft.get("rows", ()),set(),preview=True)
        if row := next((item for item in preview_slots(rows) if item["symbol"] == symbol), None):
            return row
    related = [card for card in draft.get("research", []) if any(row["symbol"] == symbol for row in card["targets"])]
    if related:
        return {"symbol": symbol, "events": [event for card in related for event in card["evidence"]]}
    return None


def preview_slots(rows):
    return ([row for row in rows if not row.get("personalPreview")][:PREVIEW_SLOTS] +
            [row for row in rows if row.get("personalPreview")][:6])


def landscape_available(landscape):
    context = landscape or {}
    return any(row.get("status") == "OK" and isinstance(value := row.get(field), (int, float))
               and math.isfinite(value)
               for key, field in (("groups", "change"), ("macro", "level"))
               for row in context.get(key, ()))


def report(db, day, excluded):
    marks = ",".join("?" for _ in PHASES)
    dates = [key for key, in db.execute(f"""SELECT DISTINCT trade_day FROM catalyst_scan WHERE
        phase IN ({marks},'lock') AND state!='closed' ORDER BY trade_day DESC LIMIT 45""", PHASES)]
    personal_dates = [key for key, in db.execute("""SELECT DISTINCT target_day FROM catalyst_personal
        WHERE target_day IS NOT NULL ORDER BY target_day DESC LIMIT 45""")]
    dates = sorted(set(dates+personal_dates),reverse=True)[:45]
    result = state(db, day, "lock")
    auction_state = state(db, day, "auction")
    latest = db.execute(f"""SELECT phase,stamp,state FROM catalyst_scan WHERE trade_day=? AND source='system'
        AND phase IN ({marks}) ORDER BY stamp DESC,phase DESC LIMIT 1""", (day, *PHASES)).fetchone()
    locked_rows = candidates(db, day)
    rows = [item for item in locked_rows if item["symbol"][2:] not in excluded]
    scans = []
    newest_overseas = []
    date = dt.date.fromisoformat(day)
    cutoff = day_time(date, CUTOFF)
    landscape = None
    ifind = None
    for phase, source, stamp, status, raw in db.execute("""SELECT phase,source,stamp,state,payload FROM catalyst_scan
        WHERE trade_day=? AND (source!='system' OR state='error') ORDER BY stamp DESC,phase DESC""", (day,)):
        data = json.loads(raw)
        if source == "overseas" and not newest_overseas:
            newest_overseas = data.get("rows", [])
        if source == "us-landscape" and landscape is None and dt.datetime.fromisoformat(stamp) < cutoff:
            landscape = {key: data[key] for key in ("asOf", "session", "groups", "rotation", "macro", "style", "spread")
                         if key in data}
        if source == "ifind" and ifind is None:
            ifind = {"state": status, "stamp": stamp, "rows": data.get("rows", []), "errors": data.get("errors", [])}
        if len(scans) < 16:
            scans.append({"phase": phase, "source": source, "stamp": stamp, "state": status,
                          "count": data.get("count", 0), "errors": data.get("errors", []),
                          "oldest": data.get("oldest"), "newest": data.get("newest"),
                          "added": data.get("added"), "cumulative": data.get("cumulative")})
    pending = last_draft(db, date, before=cutoff)
    proposed = [] if result else merge_rows(db,day,cutoff,pending.get("rows", ()),excluded,preview=True)
    preview = [{**item, "role":ROLE,"preview":True} for item in preview_slots(proposed)]
    watch = read_pool(db, excluded, target=day)
    watched = {item["symbol"] for item in watch["stocks"]} if watch else set()
    watch_enabled = bool(result and result["state"] == "locked" and date == clock().date() and
                         (watch or db.execute("SELECT 1 FROM session WHERE day<? LIMIT 1",(day,)).fetchone()))
    items = [decorate({**item, "inWatch": item["symbol"] in watched}) for item in (rows or preview)]
    show_draft = not result or result["state"] == "locked"
    rejections = pending.get("rejections", []) if show_draft else []
    rejected_notices = {(row["symbol"], row["event"]["title"]) for row in rejections
                        if row["event"]["source"] == "cninfo"}
    by_symbol = {item["symbol"]: item for item in items}
    research = []
    for card in pending.get("research", []):
        if card["status"] != "risk" and NEWS_DIGEST.search(card["title"]):
            continue
        targets = []
        for row in card["targets"]:
            if row["symbol"][2:] in excluded:
                continue
            route = row.get("evidenceStatus")
            if card["status"] != "risk" and (route == "rejection" or card["status"] == "rejected") and (
                    (row["symbol"], card["title"]) in rejected_notices):
                continue
            candidate = by_symbol.get(row["symbol"]) if route not in {"rejection", "risk"} else None
            if route == "candidate" and candidate:
                grade = {"observe": "可观察", "doubt": "观察但存疑", "abandon": "放弃"}[candidate["decision"]["state"]]
                label = grade if result else "已入候选池 · " + grade
            elif route == "candidate":
                label = "综合排序未入锁定前 6" if result else "已入候选池"
            elif route in {"rejection", "risk", "lead"}:
                label = row.get("note") or {"rejection": "未通过核验", "risk": "风险与澄清", "lead": "待查证"}[route]
            else:
                label = ("放弃" if card["status"] == "risk" else "待查证" if card["status"] == "lead"
                         else "观察但存疑" if card["status"] == "pending" else "研究观察")
            targets.append({**row, "state": label, "shadow": bool(candidate and route == "candidate"), "inCandidatePool": bool(candidate), "auction": (candidate or {}).get("auction"),
                            "auctionPlan": (candidate or {}).get("auctionPlan")})
        if targets or not card["targets"]:
            research.append({**card, "targets": targets})
    return {"day": day, "dates": dates, "rows": items, "watchEnabled": watch_enabled,
            "collection": dict(zip(("phase", "stamp", "state"), latest)) if latest else None,
            "draftReady": bool(pending or proposed), "ifind": ifind, "research": research, "usLandscape": landscape,
            "usLandscapeReady": landscape_available(landscape), "usSectors": pending.get("usSectors", []),
            "themes": pending.get("themes", []) if show_draft else [],
            "rejections": [item for item in rejections if item["symbol"][2:] not in excluded], "scans": scans, "overseas": newest_overseas,
            "lock": result, "auctionState": (auction_state or {}).get("state"), "pendingPdf": pending.get("pendingPdf", 0),
            "hidden": len(locked_rows)-len(rows),
            "metrics": metrics(locked_rows, bool(result and result["state"] == "locked" and result.get("originalCount") is not None))}
