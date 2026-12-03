"""Selection, durable snapshots and evaluation for the premarket shadow pool."""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

from market_ladder.catalyst.funnel import (
    MAX_THEMES,
    MIN_LIQUIDITY,
    POSITION_HIGH,
    core_quality,
    decision,
    historical_inputs,
    overseas_events,
    theme_targets,
)
from market_ladder.catalyst.parsers import NEGATIVE, NON_COMMITTAL, announcement_kind, negative_notice, notice_priority, verify
from market_ladder.catalyst.session import CUTOFF
from market_ladder.catalyst.store import (
    archived,
    cached_event,
    last_draft,
    paused_until,
    recent_leaders,
    store_event,
    write_scan,
)
from market_ladder.core.time_utils import day_time
from market_ladder.feeds.disclosures import (
    CN_PAGE,
    Feed,
    Restricted,
    SourceError,
    auction_quotes,
    clock,
    cls_electric,
    cninfo,
    overseas,
    pdf_text,
    popularity,
)
from market_ladder.feeds.market import api_rows, bao_connection, day_history, decimal, risky_name

LOG = logging.getLogger("catalyst")
POLICY = re.compile("正式发布|印发|正式实施|正式落地|批准|通过审议|获批|投产|量产|正式启动|加征|征收|上调")
SPECULATIVE = re.compile("拟|有望|据传|传闻|或将|尚未|可能|网传|回应称未")
SCAN_ERRORS = (SourceError, RuntimeError, OSError, ValueError, KeyError, TypeError)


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


def prepare_events(db, items, start, cutoff):
    pdf_failed = 0
    pdf_reads = 0
    retry_at = paused_until(db, "cninfo", clock())
    enriched = []
    with Feed(CN_PAGE, interval=.45, deadline=40) as feed:
        for item in sorted(items, key=notice_priority, reverse=True):
            previous = cached_event(db, item)
            if previous:
                item["seen"] = min(item["seen"], previous["seen"])
            text = item.pop("body", "")
            if not in_window(item, start, cutoff):
                continue
            title = item["title"]
            if negative_notice(title, cutoff.date()):
                item["risk"] = True
            elif item["source"] == "cninfo" and (kind := announcement_kind(title)):
                if previous.get("proof") is not None:
                    item["proof"] = previous["proof"]
                elif previous.get("checked") and (kind != "业绩超预期" or previous.get("proofVersion") == 2):
                    item.update(checked=True, proofVersion=previous.get("proofVersion"))
                else:
                    if not retry_at and pdf_failed < 4 and pdf_reads < 28:
                        pdf_reads += 1
                        try:
                            result = verify(kind, title, pdf_text(feed, item["url"]))
                            item.update(proof=result, checked=True, proofVersion=2)
                        except Restricted as error:
                            pdf_failed = 4
                            retry_at = error.retry_at
                        except (SourceError, ImportError):
                            pdf_failed += 1
            elif item["source"] == "cls" and not NEGATIVE.search(title):
                kind = announcement_kind(title)
                clue = verify(kind, title, text) if kind else None
                if clue and item["stocks"]:
                    item["proof"] = clue
                elif (item.get("red") and not kind and not NON_COMMITTAL.search(title)
                      and not SPECULATIVE.search(title) and POLICY.search(title) and item["topics"]):
                    item["proof"] = {"kind": "加红产业事件", "theme": True,
                                     "note": "财联社加红电报，按结构化题材映射"}
            enriched.append(item)
    with db:
        for item in enriched:
            store_event(db, item)
    pending = sum(item["source"] == "cninfo" and not item.get("risk") and bool(announcement_kind(item["title"]))
                  and not item.get("checked") and not item.get("proof") for item in enriched)
    return pending, retry_at


def source_proof(item, direct):
    return {key: item[key] for key in ("source", "id", "title", "url", "published", "precision", "seen", "proof")} | {
        "direct": direct}


def select(db, bs, days, today, start, cutoff, excluded, history_cache, *, foreign=(), hot=None):
    previous_day = days[-1]
    session = archived(db, previous_day)
    leaders = recent_leaders(db, previous_day)
    quotes = session.get("observationQuotes", {})
    blocked = {symbol for symbol, row in session.get("risk", {}).items() if row.get("excluded")}
    events = [item for (raw,) in db.execute(
        "SELECT payload FROM catalyst_event WHERE published>=? AND published<? ORDER BY published DESC, source, source_id",
        (start.date().isoformat(), (today+dt.timedelta(days=1)).isoformat()))
        if in_window(item := json.loads(raw), start, cutoff)]
    events.extend(foreign)
    blocked.update(symbol for item in events if item.get("risk") for symbol in item["stocks"])
    ideas, themes, rejected = {}, {}, []

    def name_for(symbol, hint):
        name = quotes.get(symbol, {}).get("name") or hint
        return name if name and not risky_name(name) and symbol not in blocked and symbol[2:] not in excluded else None

    def explain_rejection(item, name, symbol, reason):
        if len(rejected) < 6:
            rejected.append({"name": name, "symbol": symbol, "state": "abandon", "reason": reason,
                             "event": {key: item[key] for key in ("source", "title", "url", "published", "precision", "seen")}})

    for item in events:
        proof = item.get("proof")
        if not proof:
            if item["source"] == "cninfo" and item.get("checked") and not item.get("risk"):
                for symbol, hint in item["stocks"].items():
                    if name := name_for(symbol, hint):
                        explain_rejection(item, name, symbol, "公告原文未满足硬催化标准")
            continue
        thematic = proof.get("theme") or proof["kind"] == "加红产业事件"
        if thematic:
            if item["source"] == "cls" and not item.get("red"):
                continue
            groups = theme_targets(item, session, leaders, blocked, excluded)
            if groups:
                quality, key, title, links = groups[0]
                priority = (item["source"] == "cls", *quality, item["published"], item["id"])
                if key not in themes or priority > themes[key]["priority"]:
                    themes[key] = {"name": title, "links": links, "item": item, "priority": priority}
            continue
        for symbol, hint in item["stocks"].items():
            if name := name_for(symbol, hint):
                power = 4 if item["source"] == "cninfo" else 3
                row = ideas.setdefault(symbol, {"name": name, "events": [], "power": power})
                row["events"].append(source_proof(item, True))
                row["power"] = max(power, row["power"])

    # Limit exploratory history calls. A topic must still have two qualified names after verification.
    ranked_themes = sorted(themes.values(), key=lambda row: row["priority"], reverse=True)[:6]
    priorities = {symbol: row["power"] for symbol, row in ideas.items()}
    for row in ranked_themes:
        for symbol in row["links"]:
            priorities.setdefault(symbol, 2)

    def cash_at_close(symbol):
        return decimal(quotes.get(symbol, {}).get("amount")) or 0

    def rank_input(symbol):
        return -priorities[symbol], -cash_at_close(symbol), symbol

    qualified = {}
    checked, failures, capped = 0, 0, False
    symbols = sorted(priorities, key=rank_input)
    checked_symbols = {symbol for row in ranked_themes[:MAX_THEMES] for symbol in row["links"]}
    # Preserve some checks for plausible sector spillovers when there are many direct notices.
    direct = [symbol for symbol in symbols if symbol in ideas]
    order = list(dict.fromkeys(direct[:10] + [s for s in symbols if s in checked_symbols] + symbols))
    for symbol in order:
        history = history_cache.get(symbol)
        if not history or "limitUps60" not in history:
            if checked >= 18 or failures >= 3:
                capped = True
                continue
            checked += 1
            try:
                bars = day_history(bs, symbol, dt.date.fromisoformat(days[0]), dt.date.fromisoformat(previous_day))
                history = historical_inputs(bars, days, symbol)
                if not history or history["runup"] is None:
                    continue
                history_cache[symbol] = history
            except SCAN_ERRORS:
                failures += 1
                continue
        if core := core_quality(history):
            qualified[symbol] = (history, core)
        elif symbol in ideas:
            lead = ideas[symbol]["events"][0]
            reason = ("20 日成交额中位数低于 5,000 万元" if history["typical"] < MIN_LIQUIDITY
                      else "股性和容量均未达到门槛")
            if history["typical"] < MIN_LIQUIDITY or history.get("limitSamples", 0) >= 48:
                explain_rejection(lead, ideas[symbol]["name"], symbol, reason)

    focus = []
    verified_themes = []
    for theme in ranked_themes:
        eligible = {symbol: value for symbol, value in theme["links"].items() if symbol in qualified}
        if len(eligible) >= 2:
            verified_themes.append((len(eligible), theme["priority"], theme, eligible))
    verified_themes.sort(key=lambda row: row[:2], reverse=True)
    for breadth, _, theme, eligible in verified_themes[:MAX_THEMES]:
        item = theme["item"]
        focus.append({"name": theme["name"], "coreCount": breadth, "event": source_proof(item, False)})
        for symbol, (name, explicit) in eligible.items():
            power = 2 if explicit else 1
            row = ideas.setdefault(symbol, {"name": name, "power": power, "events": []})
            row["power"] = max(power, row["power"])
            row["events"].append(source_proof(item, explicit))

    result = []
    for symbol, row in ideas.items():
        if symbol not in qualified:
            continue
        history, core = qualified[symbol]
        evidence = sorted(row["events"], key=lambda event: (event["source"] != "cninfo",
                          bool(event["proof"].get("theme")), not event["direct"]))
        unique = {}
        for event in evidence:
            unique.setdefault((event["source"], event["proof"]["kind"]), event)
        voice = None
        if hot and hot["state"] == "ok":
            voice = {"name": hot["name"], "stamp": hot["stamp"], "rank": hot["ranks"].get(symbol)}
        item = {**row, "symbol": symbol, **history, "events": list(unique.values())[:4], "core": core,
                "runupRisk": history["runup"] > POSITION_HIGH, "popularity": voice}
        item["preDecision"] = decision(item)
        result.append(item)

    # A clean starting position and hard facts govern priority. Popularity is display-only.
    result.sort(key=lambda row: (row["runupRisk"], -row["power"], row["runup"] > 5,
                                -(row["limitUps60"] or 0), -row["typical"], row["symbol"]))
    return result[:12], bool(failures or capped), focus, rejected


def calendar(bs, stamp):
    first = stamp - dt.timedelta(days=125)
    last = stamp + dt.timedelta(days=30)
    rows = api_rows(bs.query_trade_dates(start_date=first.isoformat(), end_date=last.isoformat()))
    dates = sorted({r["calendar_date"] for r in rows if r["is_trading_day"] == "1"})
    if not dates or not rows or not any(row["calendar_date"] == stamp.isoformat() for row in rows):
        raise RuntimeError("交易日历覆盖不足")
    return dates


def scan(db, day, phase, excluded):
    now = clock()
    bs = bao_connection()
    try:
        dates = calendar(bs, now.date())
        if phase == "evening":
            target = next((dt.date.fromisoformat(value) for value in dates if value > day.isoformat()), None)
            if target is None:
                raise RuntimeError("下一交易日未核验")
        else:
            if day.isoformat() not in dates:
                with db:
                    write_scan(db, day.isoformat(), phase, "system", {"state": "closed"}, clock())
                return
            target = day
        preceding = [value for value in dates if value < target.isoformat()][-65:]
        if len(preceding) < 20:
            raise RuntimeError("过去 20 个交易日未覆盖")
        source_day = dt.date.fromisoformat(preceding[-1])
        start, cutoff = day_time(source_day, dt.time(15)), day_time(target, CUTOFF)
        day_key = target.isoformat()
        hot_row = db.execute("""SELECT payload FROM catalyst_scan WHERE trade_day=? AND source='hot'
                             ORDER BY stamp DESC LIMIT 1""", (day_key,)).fetchone()
        hot = json.loads(hot_row[0]) if hot_row else None
        # Keep the catch-up watermark only after a complete CLS scan.
        row = db.execute("""SELECT max(stamp) FROM catalyst_scan
            WHERE trade_day=? AND source='cls' AND state='ok'""", (day_key,)).fetchone()
        cls_start = max(start, dt.datetime.fromisoformat(row[0]) - dt.timedelta(minutes=5)) if row and row[0] else start
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = {"cninfo": (cninfo, source_day, target), "cls": (cls_electric, cls_start)}
            if phase != "evening":
                jobs["overseas"] = (overseas,)
            if phase in ("0905", "0915") and hot is None:
                jobs["hot"] = (popularity,)
            futures = {}
            items, results = [], {}
            for name, (collect, *params) in jobs.items():
                if retry_at := paused_until(db, name, now):
                    results[name] = {"state": "error", "errors": ["源限流冷却"], "retryAt": retry_at, "count": 0}
                else:
                    futures[name] = pool.submit(collect, *params)
            for name, future in futures.items():
                try:
                    value = future.result()
                    if name in ("overseas", "hot"):
                        results[name] = value
                    else:
                        data, coverage = value
                        results[name] = coverage
                        items.extend(data)
                except SCAN_ERRORS as error:
                    results[name] = {"state": "error", "errors": [type(error).__name__], "count": 0}
        with db:
            for source, result in results.items():
                # A scan start is a safe lower watermark when the newest page is followed by slow pagination.
                write_scan(db, day_key, phase, source, result, now)
        missing_pdf, retry_at = prepare_events(db, items, start, cutoff)
        if retry_at and not results["cninfo"].get("retryAt"):
            result = {**results["cninfo"], "state": "partial", "retryAt": retry_at,
                      "errors": [*results["cninfo"].get("errors", []), "公告附件源限流"]}
            with db:
                write_scan(db, day_key, phase, "cninfo", result, now)
        previous = last_draft(db, target, before=cutoff)
        cache = dict(previous.get("history") or {})
        hot = results.get("hot", hot)
        foreign = overseas_events(results.get("overseas", {}).get("rows", ()), start, cutoff, clock())
        rows, missing_history, focus, rejected = select(db, bs, preceding, target, start, cutoff, excluded, cache,
                                                        foreign=foreign, hot=hot)
        stamp = clock()
        result = {"state": "partial" if (missing_pdf or missing_history or
                  any(value["state"] != "ok" for key, value in results.items() if key != "hot")) else "ok",
                  "rows": rows, "history": cache, "pendingPdf": missing_pdf, "themes": focus, "rejections": rejected}
        if stamp >= cutoff:
            result = {"state": "late", "rows": [], "pendingPdf": missing_pdf}
        with db:
            write_scan(db, day_key, phase, "system", result, stamp)
            if phase == "evening":
                write_scan(db, day.isoformat(), "evening_done", "system", {"state": "ok", "target": day_key}, stamp)
        LOG.info("盘前催化 %s %s %s：候选 %d，待核公告 %d", day_key, phase, result["state"], len(result["rows"]), missing_pdf)
    finally:
        with suppress(OSError, RuntimeError, AttributeError):
            bs.logout()
