"""Score common event/stock routes for both the candidate table and event cards."""

import datetime as dt
import json

from market_ladder.catalyst.event_research import evidence_status, event_key, risk_symbols
from market_ladder.catalyst.funnel import (
    MAX_THEMES, MIN_LIQUIDITY, NEWS_DIGEST, POSITION_HIGH, core_quality, decision, historical_inputs, market_links,
    normalize_topic, order_strength, theme_strength, theme_targets,
)
from market_ladder.catalyst.parsers import ASSET_SALE, CONTROL_TAKE
from market_ladder.catalyst.store import archived, recent_leaders
from market_ladder.feeds.market import day_history, decimal, market_board, risky_name

PREVIEW_SLOTS = 8
REJECTION_LIMIT = 30


def in_window(item, start, cutoff):
    try:
        seen = dt.datetime.fromisoformat(item["seen"])
        if seen >= cutoff:
            return False
        if item["precision"] == "date":
            # Previous trading day's date-only records cannot be certified as after the close.
            return start.date() < dt.date.fromisoformat(item["published"]) <= cutoff.date()
        return start < dt.datetime.fromisoformat(item["published"]) < cutoff
    except (KeyError, TypeError, ValueError):
        return False


def source_proof(item, direct):
    return {key: item[key] for key in ("source", "id", "title", "url", "published", "precision", "seen", "proof")} | {
        "direct": direct, "topics": item.get("topics", [])}


def select(db, bs, days, today, start, cutoff, excluded, history_cache, *, foreign=(), hot=None,
           research_items=(), outcomes=None, observed_at=None):
    """Route every examined event/stock pair through the same evidence and history checks."""
    previous_day = days[-1]
    session = archived(db, previous_day)
    leaders = recent_leaders(db, previous_day)
    quotes = session.get("marketQuotes") or session.get("observationQuotes", {})
    blocked = {symbol for symbol, row in session.get("risk", {}).items() if row.get("excluded")}
    events = [item for (raw,) in db.execute(
        "SELECT payload FROM catalyst_event WHERE published>=? AND published<? ORDER BY published DESC, source, source_id",
        (start.date().isoformat(), (today+dt.timedelta(days=1)).isoformat()))
        if in_window(item := json.loads(raw), start, cutoff)]
    events.extend(event for event in foreign if in_window(event, start, cutoff))
    if observed_at is not None:
        events = [event for event in events if dt.datetime.fromisoformat(event["seen"]) <= observed_at and (
            event["precision"] == "date" or dt.datetime.fromisoformat(event["published"]) <= observed_at)]
    risks = [item for item in (*events, *research_items) if evidence_status(item) == "risk"]
    blocked.update(symbol for item in risks if not ((item.get("review") or {}).get("denyTopics") or (item.get("review") or {}).get("topicScoped"))
                   for symbol in risk_symbols(item))
    denied = {(symbol, topic) for item in risks for symbol in risk_symbols(item)
              for name in (item.get("review") or {}).get("denyTopics", ()) for topic in normalize_topic(name)}
    routes, mapped, ideas, themes, rejected = {}, {}, {}, {}, {}
    if outcomes is not None:
        outcomes.update(routes=routes, mapped=mapped)

    def record(item, symbol, reason, state, name=None, *, score=0):
        name = quotes.get(symbol, {}).get("name") or name or item["stocks"].get(symbol) or symbol
        key = (*event_key(item), symbol)
        routes[key] = {"reason": reason, "route": state}
        if state == "rejection":
            rejected[key] = {"name": name, "symbol": symbol, "state": "abandon", "reason": reason, "score": score,
                             "event": {key: item.get(key) for key in ("source", "id", "title", "url", "published", "precision", "seen")}}

    def add_idea(symbol, name, item, explicit, power, board=None, position=0):
        ideas.setdefault(symbol, []).append((name, item, explicit, power, board, position))

    for item in events:
        if evidence_status(item) == "risk" or item["source"] in {"cls", "ifind"} and NEWS_DIGEST.search(item["title"]):
            continue
        proof = item.get("proof")
        if not proof:
            for symbol, name in item.get("stocks", {}).items():
                if symbol[2:] in excluded or risky_name(name):
                    continue
                if symbol in blocked:
                    record(item, symbol, "已有监管问询或正式风险公告", "risk", name)
                elif item["source"] == "cninfo" and item.get("checked"):
                    record(item, symbol, item.get("rejectionReason") or "公告原文未达到硬催化门槛", "rejection", name)
                else:
                    record(item, symbol, "等待公告原文或结构化证据复核", "lead", name)
            continue
        if proof.get("theme"):
            topics = {topic for name in item.get("topics", ()) for topic in normalize_topic(name)}
            refused = {symbol for symbol, topic in denied if topic in topics}
            groups = theme_targets(item, session, leaders, blocked | refused, excluded)
            if groups:
                quality, key, title, links = groups[0]
                priority = (item["source"] == "cls", *quality, item["published"], item["id"])
                mapped[event_key(item)] = {"board": title, "market": theme_strength(title, session), "links": links}
                if key not in themes or priority > themes[key]["priority"]:
                    themes[key] = {"name": title, "links": links, "item": item, "priority": priority}
            for symbol, name in item.get("stocks", {}).items():
                if symbol in blocked or symbol in refused:
                    record(item, symbol, "已有监管问询、风险公告或题材澄清", "risk", name)
                elif symbol[2:] not in excluded:
                    record(item, symbol, "板块事件待验证标的", "lead", name)
            continue
        for symbol, hint in item["stocks"].items():
            name = quotes.get(symbol, {}).get("name") or hint
            if not name or risky_name(name) or not market_board(symbol) or symbol[2:] in excluded:
                continue
            if symbol in blocked:
                record(item, symbol, "已有监管问询或正式风险公告", "risk", name)
                continue
            power = (6 if proof["kind"] in {CONTROL_TAKE, ASSET_SALE} else 5) if item["source"] == "cninfo" else 3
            if proof.get("longCycle"):
                power = 2
            add_idea(symbol, name, item, True, power)

    # Media-only thematic leads share the same purity mapping, but cannot enter without hard evidence.
    for item in research_items:
        if item.get("proof") or not item.get("topics") or evidence_status(item) != "lead":
            continue
        topics = {topic for name in item["topics"] for topic in normalize_topic(name)}
        refused = {symbol for symbol, topic in denied if topic in topics}
        groups = theme_targets(item, session, leaders, blocked | refused, excluded)
        if groups:
            _, _, title, links = groups[0]
            mapped.setdefault(event_key(item), {"board": title, "market": theme_strength(title, session), "links": links})

    ranked = sorted(themes.values(), key=lambda row: row["priority"], reverse=True)[:6]
    matching = {symbol for theme in ranked[:MAX_THEMES] for symbol in theme["links"]}
    direct = sorted(ideas, key=lambda s: (-max(row[3] for row in ideas[s]), -(decimal(quotes.get(s, {}).get("amount")) or 0), s))
    order = list(dict.fromkeys(direct[:12] + [s for theme in ranked for s in theme["links"] if s in matching] +
                               direct + [s for theme in ranked for s in theme["links"]]))
    histories, checked, failures, capped = {}, 0, 0, False
    unavailable = {}
    for symbol in order:
        history = history_cache.get(symbol)
        if not history or "limitUps60" not in history or (
                "bigDays60" not in history and bs is not None and symbol.startswith(("sh688", "sz30"))):
            if checked >= 30 or failures >= 3:
                unavailable[symbol] = "本轮历史核验配额已满，等待补核"
                capped = True
                continue
            checked += 1
            try:
                history = historical_inputs(day_history(bs, symbol, dt.date.fromisoformat(days[0]),
                                                        dt.date.fromisoformat(previous_day)), days, symbol)
            except (RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError):
                failures += 1
                history = None
            if history and history["runup"] is not None:
                history_cache[symbol] = history
        if history and history.get("runup") is not None:
            histories[symbol] = history
        else:
            unavailable[symbol] = "可用日线或近 5 日位置数据不足，等待补核"

    def assess_stock(symbol, name, item):
        history = histories.get(symbol)
        proof = order_strength(item["proof"], quotes.get(symbol, {}), history)
        if proof.get("amountFloor") and proof["yuan"] < proof["amountFloor"] and not proof.get("elastic"):
            amount = proof["yuan"]/10000
            prefix = "披露金额下限" if proof.get("lowerBound") else "合同额"
            reason = f"{prefix} {amount:,.0f} 万元，低于 {proof['amountFloor']/10000:,.0f} 万元，未证实相对体量达标"
            record(item, symbol, reason, "rejection", name, score=1)
            return None
        if not history:
            record(item, symbol, unavailable[symbol], "lead", name)
            return None
        if not core_quality(history, symbol):
            reason = (f"20 日成交额中位数 {history['typical']/10000:,.0f} 万元，低于 5,000 万元"
                      if history["typical"] < MIN_LIQUIDITY else
                      f"股性或容量未达标：20 日成交额 {history['typical']/10000:,.0f} 万元，60 日涨停 {history.get('limitUps60') or 0} 次")
            record(item, symbol, reason, "rejection", name, score=2 if not proof.get("theme") else 1)
            return None
        return {**item, "proof": proof}

    focus = []
    for theme in ranked:
        item = theme["item"]
        eligible = []
        for position, (symbol, (name, explicit)) in enumerate(theme["links"].items()):
            if assess_stock(symbol, name, item):
                eligible.append((symbol, name, explicit, position))
        if len(eligible) < 2 or len(focus) >= MAX_THEMES:
            for symbol, name, _, _ in eligible:
                record(item, symbol, "板块合格核心少于 2 只" if len(eligible) < 2 else "板块催化超出每日 3 个主题配额", "lead", name)
            continue
        focus.append({"name": theme["name"], "coreCount": len(eligible), "event": source_proof(item, False),
                      "market": theme_strength(theme["name"], session)})
        for symbol, name, explicit, position in eligible:
            add_idea(symbol, name, item, explicit, 3 if explicit else 1, theme["name"], position)

    result = []
    for symbol, records in ideas.items():
        valid = []
        for name, item, explicit, power, board, position in records:
            if proof_item := assess_stock(symbol, name, item):
                adjust = 2 if proof_item["proof"].get("elastic") and not proof_item["proof"].get("longCycle") else 0
                valid.append((name, proof_item, explicit, power+adjust, board, position))
        if not valid:
            continue
        history = histories[symbol]
        valid.sort(key=lambda row: (-row[3], row[1]["source"] != "cninfo", not row[2], row[5]))
        name, _, _, power, _, _ = valid[0]
        evidence = {}
        matched = set()
        for _, item, explicit, _, board, _ in valid:
            raw = source_proof(item, explicit)
            evidence.setdefault((raw["source"], raw["proof"]["kind"]), raw)
            topics = list(raw["topics"])
            if board:
                topics.append(board)
            topics.extend(group["name"] for group in session.get("groups", ()) if symbol in group.get("symbols", ()))
            matched.update(market_links({"topics": topics}, session))
        voice = {"name": hot["name"], "stamp": hot["stamp"], "rank": hot["ranks"].get(symbol)} if hot and hot["state"] == "ok" else None
        row = {"name": name, "symbol": symbol, **history, "events": list(evidence.values())[:4], "power": power,
               "core": core_quality(history, symbol), "runupRisk": history["runup"] > POSITION_HIGH, "popularity": voice,
               "resonance": sorted(matched), "mappingRank": min(item[5] for item in valid)}
        row["preDecision"] = decision(row)
        result.append((row, valid))

    result.sort(key=lambda pair: (pair[0]["runupRisk"], -(pair[0]["power"] + bool(pair[0]["resonance"])), not pair[0]["resonance"],
                                  pair[0]["mappingRank"], pair[0]["runup"] > 5, -(pair[0]["limitUps60"] or 0),
                                  -pair[0]["typical"], pair[0]["symbol"]))
    rows = []
    for index, (row, valid) in enumerate(result):
        entered = index < PREVIEW_SLOTS
        if entered:
            rows.append(row)
        for name, item, _, _, _, _ in valid:
            record(item, row["symbol"], "已入候选池" if entered else "催化与股性达标，综合评分未进预扫前 8",
                   "candidate" if entered else "rejection", name, score=3)
    listed = sorted(rejected.values(), key=lambda item: (-item["score"], item["symbol"], item["event"].get("id") or ""))
    return rows, bool(failures or capped or unavailable), focus, listed[:REJECTION_LIMIT]
