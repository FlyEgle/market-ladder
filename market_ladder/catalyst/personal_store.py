"""Locally confirmed DeepSeek leads and their one-way admission into the shadow pool."""

import datetime as dt
import json
from contextlib import suppress

from market_ladder.catalyst.funnel import POSITION_HIGH, core_quality, historical_inputs, normalize_topic
from market_ladder.catalyst.store import archived, dump
from market_ladder.feeds.market import day_history, market_board, risky_name

SOURCE = "personal-deepseek"


def risk_flags(db, session, cutoff, start):
    from market_ladder.catalyst.event_research import evidence_status, risk_symbols

    blocked = {symbol for symbol, evidence in session.get("risk", {}).items() if evidence.get("excluded")}
    denied = set()
    for raw, in db.execute("""SELECT payload FROM catalyst_event WHERE source IN ('cninfo','cls')
            AND published>=? AND published<? AND seen<?""",
            (start, cutoff.isoformat(), cutoff.isoformat())):
        item = json.loads(raw)
        if evidence_status(item) != "risk":
            continue
        symbols = risk_symbols(item)
        topics = (item.get("review") or {}).get("denyTopics", ())
        if topics:
            denied.update((symbol, key) for symbol in symbols for topic in topics for key in normalize_topic(topic))
        elif not (item.get("review") or {}).get("topicScoped"):
            blocked.update(symbols)
    return blocked, denied


def saved_notes(db, *, day=None, before=None):
    if day and before:
        rows = db.execute("""SELECT payload FROM catalyst_personal WHERE target_day=? AND approved_at<?
            ORDER BY approved_at DESC,id DESC LIMIT 30""", (day, before.isoformat()))
    else:
        rows = db.execute("""SELECT payload FROM catalyst_personal WHERE json_extract(payload,'$.queueOrigin') IS NULL
                             ORDER BY approved_at DESC,id DESC LIMIT 15""")
    return [json.loads(raw) for raw, in rows]


def pool_reason(row, impact, *, for_watch=False):
    status = row.get("archiveStatus","matched")
    if row.get("assessment") == "risk" or row.get("impact",impact) == "negative":
        return "标的命中排雷规则或 DeepSeek 判断为负向风险"
    if status == "unmatched" or not row.get("symbol"):
        return "未匹配到可核验的沪深 A 股代码及行情"
    if status == "name-mismatch":
        return "股票代码与公司简称不一致，请核对"
    if not for_watch and row.get("impact",impact) != "positive":
        return "事件方向仍待确认，暂未进入正向催化池"
    return None


def queued_at(note,row,cutoff):
    stamp = row.get("queuedAt") or (None if note.get("explicitFlows") else note["approvedAt"])
    cutoff_key = cutoff.isoformat()
    removed = row.get("removedAt")
    return stamp if stamp and stamp<cutoff_key and (not removed or removed>=cutoff_key) else None


def refresh_personal_metrics(db, bs, day, cutoff, days, cache, excluded):
    """Recheck confirmed early messages against the actual preceding market session."""
    if not days:
        return
    latest = days[-1]
    first, last = dt.date.fromisoformat(days[0]), dt.date.fromisoformat(latest)
    checked = {}
    patches = []
    for note in saved_notes(db,day=day,before=cutoff):
        candidates = {row["symbol"] for row in note["stocks"]
                      if queued_at(note,row,cutoff) and not pool_reason(row,note["impact"])}
        if not candidates:
            continue
        same_session = (note.get("eligibilityDay") or note.get("archiveDay")) == latest
        if same_session and all(row.get("history") is not None for row in note["stocks"] if row["symbol"] in candidates):
            continue
        stocks = []
        for row in note["stocks"]:
            symbol = row["symbol"]
            history = None
            if symbol in candidates and market_board(symbol) and symbol[2:] not in excluded:
                history = (row.get("history") if same_session else None) or cache.get(symbol) or checked.get(symbol)
                if not history and symbol not in checked and len(checked)<8:
                    with suppress(RuntimeError,OSError,ValueError,TypeError,KeyError):
                        history = historical_inputs(day_history(bs,symbol,first,last),days,symbol)
                    checked[symbol] = history
            stocks.append({**row,"history":history,"core":core_quality(history,symbol) if history else None}
                          if symbol in candidates else row)
        # Preserve an incomplete note for the next scan if all history requests failed.
        if any(row["history"] for row in stocks):
            patches.append((dump({**note,"stocks":stocks,"eligibilityDay":latest}),note["id"],dump(note)))
    if patches:
        with db:
            db.executemany("UPDATE catalyst_personal SET payload=? WHERE id=? AND payload=?",patches)


def merge_rows(db, day, cutoff, base, excluded, *, preview=False):
    """Preview explicitly queued leads immediately and enforce full eligibility at lock time."""
    result = [{**row,"events":list(row["events"])} for row in base if row["symbol"][2:] not in excluded]
    by_symbol = {row["symbol"]: row for row in result}
    notes = saved_notes(db,day=day,before=cutoff)
    if not notes:
        return result
    prior, = db.execute("SELECT max(day) FROM session WHERE day<?", (day,)).fetchone()
    if not prior:
        return result
    session = archived(db,prior)
    floor = (dt.date.fromisoformat(day)-dt.timedelta(days=4)).isoformat()
    blocked, denied = risk_flags(db,session,cutoff,floor)
    for note in notes:
        ready = (note.get("eligibilityDay") or note.get("archiveDay")) == prior
        if not ready and not preview:
            continue
        keys = {key for topic in note["topics"] for key in normalize_topic(topic)}
        for stock in note["stocks"]:
            stamp = queued_at(note,stock,cutoff)
            symbol = stock["symbol"]
            if (not stamp or pool_reason(stock,note["impact"]) or not market_board(symbol)
                    or symbol[2:] in excluded or risky_name(stock["name"])
                    or symbol in blocked or any((symbol,key) in denied for key in keys)):
                continue
            history = (stock.get("history") or {}) if ready else {}
            core = core_quality(history,symbol) if history and history.get("runup") is not None else None
            if not core and (not preview or not note.get("explicitFlows")):
                continue
            event = {"source":SOURCE,"id":note["id"],"title":note.get("summary") or "用户确认的手动消息线索","url":"",
                     "seen":stamp,"published":stamp,"timeLabel":"确认","precision":"time","topics":note["topics"],
                     "direct":stock["association"]=="direct",
                     "proof":{"kind":"手动消息待核","note":stock.get("reason") or note.get("summary") or stock["basis"]}}
            if symbol in by_symbol:
                if all(item["source"] != SOURCE for item in by_symbol[symbol]["events"]):
                    by_symbol[symbol]["events"].append(event)
                continue
            row = {**history,"symbol":symbol,"name":stock["name"],"core":core,"events":[event],"power":0,
                   "runupRisk":bool(history and history.get("runup") is not None and history["runup"]>POSITION_HIGH),
                   "evidencePending":True,"personalPreview":bool(preview and note.get("explicitFlows"))}
            if not core:
                row["preDecision"] = {"state":"doubt","reason":"已排队 · 待核验股性与容量后锁池"}
            by_symbol[symbol] = row
            result.append(row)
    return result
