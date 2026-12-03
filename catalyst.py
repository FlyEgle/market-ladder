"""Selection, durable snapshots and evaluation for the premarket shadow pool."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from decimal import Decimal as D
from pathlib import Path

from catalyst_funnel import (CASH_MIN, MAX_THEMES, MIN_LIQUIDITY, POSITION_HIGH, RATIO_MIN, auction_plan,
                            core_quality, decision, decorate, historical_inputs, overseas_events, theme_targets)
from catalyst_performance import first_disclosure
from catalyst_sources import (CN_PAGE, RISK_KEYWORDS, Feed, Restricted, SourceError, auction_quotes, clock,
                              cls_electric, cninfo, overseas, pdf_text, popularity)
from db_config import connect_sqlite
from market_data import (SHANGHAI, api_rows, bao_connection, day_history, decimal,
                         limit_price, price_tick, risky_name, snapshot_bar)
from observation import read_pool
from research import risk_evidence

LOG = logging.getLogger("catalyst")
ROLE = "盘前催化"
SLOTS = 6
CUTOFF = dt.time(9, 20)
NEGATIVE = re.compile("下修|下调|预亏|预减|预计亏损|续亏|传闻|不实|辟谣|流标|废标|解除合同|终止合同|取消中标|拟终止|不再实施")
NON_COMMITTAL = re.compile("框架|意向书|意向协议|备忘录|尚未签订|不构成(?:重大|实质)|进展公告|进度公告|中标候选人|预中标|预成交")
POLICY = re.compile("正式发布|印发|正式实施|正式落地|批准|通过审议|获批|投产|量产|正式启动|加征|征收|上调")
SPECULATIVE = re.compile("拟|有望|据传|传闻|或将|尚未|可能|网传|回应称未")
NUMBER = r"[+-]?[0-9][0-9,]*(?:\.[0-9]+)?"
UNIT = r"亿元|亿人民币|万元|万人民币|人民币元|亿(?:美|欧|港)元|万(?:美|欧|港)元|元"
AMOUNT = re.compile(rf"(?<![0-9.,-])({NUMBER})({UNIT})")
MONEY_RANGE = re.compile(rf"({NUMBER})({UNIT})?(?:至|[~～—–－-])({NUMBER})({UNIT})")
AMOUNT_SCALE = {"亿元": 100_000_000, "亿人民币": 100_000_000, "万元": 10_000, "万人民币": 10_000,
                "人民币元": 1, "元": 1}
PHASES = ("evening", "0850", "0905", "0915")
SCAN_ERRORS = (SourceError, RuntimeError, OSError, ValueError, KeyError, TypeError)


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS catalyst_event (
            source TEXT NOT NULL, source_id TEXT NOT NULL, published TEXT NOT NULL,
            seen TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(source,source_id));
        CREATE INDEX IF NOT EXISTS catalyst_event_published ON catalyst_event(published);
        CREATE TABLE IF NOT EXISTS catalyst_scan (
            trade_day TEXT NOT NULL, phase TEXT NOT NULL, source TEXT NOT NULL, stamp TEXT NOT NULL,
            state TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(trade_day,phase,source));
        CREATE TABLE IF NOT EXISTS catalyst_candidate (
            trade_day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(trade_day,symbol));
    """)


def known_table(db, table):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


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


def day_time(day, time):
    return dt.datetime.combine(day, time, SHANGHAI)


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


def announcement_kind(title):
    if NEGATIVE.search(title) or NON_COMMITTAL.search(title):
        return None
    if re.search(r"业绩(?:预告|快报|预增)", title):
        return "业绩超预期"
    if re.search(r"重大(?:销售|经营|工程|采购)?合同|中标", title):
        return "重大合同或中标"
    if re.search(r"控制权.{0,16}(?:变更|转让)|(?:并购|重组).{0,20}复牌|复牌.{0,20}(?:并购|重组)", title):
        return "控制权或重组复牌"
    if "回购" in title and "注销" in title:
        return "大额回购注销"
    if re.search(r"实际控制人|实控人", title) and "增持" in title:
        return "实控人增持"
    return None


def proof_values(text, label, *, bound=None):
    for match in re.finditer(label, text):
        section = re.split(r"[。；;]", text[match.end():match.end()+65], maxsplit=1)[0]
        ranged = MONEY_RANGE.search(section)
        single = AMOUNT.search(section)
        if ranged and ranged.start() <= 22 and (not single or ranged.start() <= single.start()):
            captures = ((ranged[1], ranged[2] or ranged[4]), (ranged[3], ranged[4]))
            left, right = ranged.start(), ranged.group()
        elif single and single.start() <= 22:
            captures, left, right = ((single[1], single[2]),), single.start(), single.group()
        else:
            continue
        qualifier = section[:left]
        if re.search(r"不披露|不予披露|保密|尚未确定|无法确定|未确定|尚未披露", qualifier):
            continue
        if (bound == "upper" and re.search(r"至少|不低于", qualifier) or
                bound == "lower" and re.search(r"至多|最高|不超过|不高于", qualifier)):
            continue
        numbers = [(decimal(number.replace(",", "")), unit) for number, unit in captures]
        if any(number is None or number <= 0 for number, _ in numbers):
            continue
        for number, unit in numbers:
            yield number * AMOUNT_SCALE.get(unit, 1), unit, right
        return


def verify(kind, title, text):
    body = re.sub(r"[\s\u3000]+", "", text.replace("，", ","))
    if not body:
        return None
    if kind == "控制权或重组复牌":
        if ("复牌" in title and "起复牌" in body) or re.search(
                r"已(?:办理|完成).{0,16}(?:过户|交割)|(?:控制权|实际控制人)(?:已|正式)(?:发生)?变更", body):
            return {"kind": kind, "note": "原文确认过户、交割、控制权变更或复牌安排"}
        return None
    if kind == "业绩超预期":
        before = list(proof_values(body, r"(?:前次|原)(?:预计|预告).{0,16}(?:归母净利(?:润)?|归属于.{0,12}净利润)|(?:上次|前次)归母净利润预告值", bound="upper"))
        after = list(proof_values(body, r"(?:本次|修正后|实际)(?:预计|实现)?.{0,16}(?:归母净利(?:润)?|归属于.{0,12}净利润)", bound="lower"))
        if (before and after and not re.search(r"(?:净利润|预计|原预计|前次预计).{0,8}(?:亏损|为负)", body[:1100])
                and all(unit in AMOUNT_SCALE for _, unit, _ in before + after)):
            ceiling = max(n for n, _, _ in before)
            floor = min(n for n, _, _ in after)
            if floor >= ceiling * D("1.2"):
                return {"kind": kind, "note": f"本次归母净利下限较前次预告上限高 {(floor/ceiling-1)*100:.1f}%"}
        if first := first_disclosure(title, text):
            return {"kind": kind, **first}
        return None
    match = {
        "重大合同或中标": r"合同(?:总)?金额|中标(?:总)?(?:金额|价)|签约合同价|合同总价",
        "大额回购注销": r"回购(?:实际)?(?:总金额|总额|资金总额|金额)|支付(?:的)?总金额",
        "实控人增持": r"增持(?:股份)?(?:总金额|总额|金额)|增持资金总额",
    }.get(kind)
    if not match:
        return None
    values = list(proof_values(body, match))
    if not values:
        return None
    amount, unit, published = min(values)
    if kind == "重大合同或中标":
        if "重大" not in title and (unit not in AMOUNT_SCALE or amount < 100_000_000):
            return None
    elif (unit not in AMOUNT_SCALE or amount < (100_000_000 if kind == "大额回购注销" else 30_000_000)
          or not re.search(r"已(?:回购|增持|实施)|累计(?:回购|增持)|实施(?:完成|完毕)", body)):
        return None
    return {"kind": kind, "note": f"原文明确披露 {published}", "yuan": int(amount) if unit in AMOUNT_SCALE else None}


def negative_notice(title, day):
    return (bool(risk_evidence([{"title": title, "date": day.isoformat()}], day, mode="公告"))
            or (not re.search(r"不存在|未涉及|未取消|不涉及", title) and
                bool(re.search(r"取消(?:中标|采购结果)|中标(?:结果)?被取消|(?:终止|解除)(?:重大)?(?:合同|订单)|(?:合同|订单)(?:终止|解除)|澄清.{0,14}(?:不实|传闻)", title))))


def notice_priority(item):
    title = item["title"]
    kind = announcement_kind(title) if item["source"] == "cninfo" else None
    priority = {"控制权或重组复牌":4, "业绩超预期":3, "重大合同或中标":2 if "重大" in title else 1,
                "大额回购注销":1, "实控人增持":1}.get(kind,0)
    return priority, item["published"], item["id"]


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


def archived(db, day):
    if not known_table(db, "session"):
        return {}
    row = db.execute("SELECT payload FROM session WHERE day=?", (day,)).fetchone()
    return json.loads(row[0]) if row else {}


def recent_leaders(db, end):
    if not known_table(db, "session"):
        return set()
    rows = db.execute("""SELECT json_extract(payload,'$.stocks') FROM session
        WHERE day<=? ORDER BY day DESC LIMIT 10""", (end,))
    return {stock["symbol"] for (payload,) in rows if payload for stock in json.loads(payload)}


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


def paused_until(db, source, now):
    row = db.execute("""SELECT max(json_extract(payload,'$.retryAt')) FROM catalyst_scan
        WHERE source=? AND stamp>=?""", (source, (now-dt.timedelta(days=2)).isoformat(timespec="seconds"))).fetchone()
    stamp = row[0] if row else None
    return stamp if stamp and dt.datetime.fromisoformat(stamp) > now else None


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


def last_draft(db, day, *, before):
    marks = ",".join("?" for _ in PHASES)
    row = db.execute(f"""SELECT payload FROM catalyst_scan
        WHERE trade_day=? AND source='system' AND phase IN ({marks}) AND stamp<? AND state IN ('ok','partial')
        ORDER BY stamp DESC LIMIT 1""", (day.isoformat(), *PHASES, before.isoformat(timespec="seconds"))).fetchone()
    return json.loads(row[0]) if row else {}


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
    pool = read_pool(db, excluded, target=key) if known_table(db, "observation_pool") else None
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


def candidates(db, key):
    return [json.loads(payload) for (payload,) in db.execute(
        "SELECT payload FROM catalyst_candidate WHERE trade_day=? ORDER BY rowid", (key,))]


def update_candidate(db, day, item):
    db.execute("UPDATE catalyst_candidate SET payload=? WHERE trade_day=? AND symbol=?", (dump(item), day, item["symbol"]))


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
    if not known_table(db, "catalyst_candidate"):
        return None
    row = db.execute("SELECT payload FROM catalyst_candidate WHERE trade_day=? AND symbol=?", (day, symbol)).fetchone()
    if row:
        return json.loads(row[0])
    if state(db, day, "lock"):
        return None
    date = dt.date.fromisoformat(day)
    draft = last_draft(db, date, before=day_time(date, CUTOFF))
    return next((item for item in draft.get("rows", []) if item["symbol"] == symbol), None)


def report(db, day, excluded):
    if not known_table(db, "catalyst_scan"):
        return {"day": day, "dates": [], "rows": [], "themes": [], "rejections": [], "scans": [], "overseas": [], "lock": None, "metrics": metrics([], False)}
    dates = [key for key, in db.execute("""SELECT DISTINCT trade_day FROM catalyst_scan WHERE
        phase IN ('evening','0850','0905','0915','lock') AND state!='closed' ORDER BY trade_day DESC LIMIT 45""")]
    result = state(db, day, "lock")
    auction_state = state(db, day, "auction")
    locked_rows = candidates(db, day)
    rows = [item for item in locked_rows if item["symbol"][2:] not in excluded]
    scans = []
    newest_overseas = []
    for phase, source, stamp, status, raw in db.execute("""SELECT phase,source,stamp,state,payload FROM catalyst_scan
        WHERE trade_day=? AND (source!='system' OR state='error') ORDER BY stamp DESC,phase DESC""", (day,)):
        data = json.loads(raw)
        if source == "overseas" and not newest_overseas:
            newest_overseas = data.get("rows", [])
        if len(scans) < 16:
            scans.append({"phase": phase, "source": source, "stamp": stamp, "state": status,
                          "count": data.get("count", 0), "errors": data.get("errors", []),
                          "oldest": data.get("oldest"), "newest": data.get("newest")})
    date = dt.date.fromisoformat(day)
    pending = last_draft(db, date, before=day_time(date, CUTOFF))
    preview = [] if result else [{**item, "role": ROLE, "preview": True} for item in pending.get("rows", [])
                                 if item["symbol"][2:] not in excluded][:SLOTS]
    watch = read_pool(db, excluded, target=day) if known_table(db, "observation_pool") else None
    watched = {item["symbol"] for item in watch["stocks"]} if watch else set()
    watch_enabled = bool(watch and result and result["state"] == "locked" and date == clock().date())
    items = [decorate({**item, "inWatch": item["symbol"] in watched}) for item in (rows or preview)]
    show_draft = not result or result["state"] == "locked"
    rejections = pending.get("rejections", []) if show_draft else []
    return {"day": day, "dates": dates, "rows": items, "watchEnabled": watch_enabled,
            "themes": pending.get("themes", []) if show_draft else [],
            "rejections": [item for item in rejections if item["symbol"][2:] not in excluded], "scans": scans, "overseas": newest_overseas,
            "lock": result, "auctionState": (auction_state or {}).get("state"), "pendingPdf": pending.get("pendingPdf", 0),
            "hidden": len(locked_rows)-len(rows),
            "metrics": metrics(locked_rows, bool(result and result["state"] == "locked" and result.get("originalCount") is not None))}


def main():
    from dashboard import EXCLUDED_STOCKS, read_excluded_codes

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", choices=("scan", "auction", "risk", "settle"))
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--day", required=True, type=dt.date.fromisoformat)
    parser.add_argument("--phase", required=True, choices=(*PHASES, "auction", "risk1000", "risk1100", "risk1305",
                        "risk1400", "risk1450", "settle1520", "settle1745", "settle2030"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    now = clock()
    if args.day != now.date() or (args.job == "scan" and
            (args.phase == "evening" and now.time() < dt.time(21,30) or args.phase != "evening" and now.time() >= CUTOFF)):
        return
    lock_path = args.db.with_suffix(f".catalyst-{args.job}.lock")
    with lock_path.open("a") as lock, closing(connect_sqlite(args.db)) as db:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        init(db)
        try:
            if args.job == "scan":
                scan(db, args.day, args.phase, read_excluded_codes(EXCLUDED_STOCKS))
            elif args.job == "auction":
                auction(db, args.day)
            elif args.job == "risk":
                monitor_risks(db, args.day, args.phase)
            else:
                settle(db, args.day, args.phase)
        except SCAN_ERRORS as error:
            LOG.warning("盘前催化 %s 暂未完成：%s", args.phase, type(error).__name__)
            with db:
                write_scan(db, args.day.isoformat(), args.phase, "system", {"state": "error"}, clock())
            raise SystemExit(75) from None


if __name__ == "__main__":
    main()
