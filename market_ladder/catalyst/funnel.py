"""Deterministic theme, stock quality and decision rules for premarket review."""

from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
from decimal import Decimal as D
from collections import Counter, defaultdict
from math import prod
from statistics import median

from market_ladder.feeds.market import decimal, growth_board, limit_price, market_board, risky_name

from market_ladder.paths import CONFIG_DIR
from market_ladder.watch.selector import group_strength, quote_change

CASH_MIN = 15_000_000
RATIO_MIN = D(".08")
MIN_LIQUIDITY = 50_000_000
CORE_CAPACITY = 150_000_000
MAX_THEMES = 3
POSITION_HIGH = 15
TOPIC_EXCLUDE = re.compile("股通|融资|融券|低价|微盘|预增|机构重仓|股指|昨日|当地|精选|ST|连板|异动")
BOARD_PREFIX = re.compile(r"^[A-Z][0-9]{2}(?![A-Za-z0-9])\s*")
with (CONFIG_DIR / "topic_aliases.json").open(encoding="utf-8") as config:
    topics = json.load(config)
TOPIC_ALIASES = topics["aliases"]
OVERSEAS_THEMES = topics["overseas"]
PURITY = topics["purity"]
CATALYTIC_NEWS = re.compile(r"正式(?:发布|实施|落地|启动)|印发|批准|获批|通过审议|投产|量产|加征|征收|提价|调涨|涨价|上调(?:报价|价格)|创(?:历史|阶段|近.{1,5})?新高|(?:大|飙|暴)涨|涨(?:幅)?(?:超过|逾|超)?[3-9]\d*(?:\.\d+)?%")
UNCERTAIN_NEWS = re.compile(r"据传|传闻|网传|尚未|可能|有望|或将|或称|已辟谣|不涉及|快讯[！!：:]?$")


NEWS_DIGEST = re.compile(r"(?:^|财联社)\s*(?:\d{1,2}月\d{1,2}日)?(?:早间|午间|晚间)?新闻精选(?=$|[】｜|：:（(])")


def headline_topics(title):
    if NEWS_DIGEST.search(title) or not CATALYTIC_NEWS.search(title) or UNCERTAIN_NEWS.search(title):
        return []
    return [theme for theme, rule in PURITY.items() if any(word.casefold() in title.casefold()
                                                           for word in rule["mentions"])]


def theme_strength(title, session):
    group = next((group for group in session.get("groups", ()) if group["name"] == title), None)
    if group and all(group.get(key) is not None for key in ("count", "ratio", "median")):
        return {key: group[key] for key in ("count", "ratio", "median")}
    board = next((row for row in session.get("membership", ()) if row["name"] == title), {})
    symbols = board.get("symbols", ())
    quotes = session.get("marketQuotes") or session.get("observationQuotes", {})
    strength = group_strength(symbols, quotes)
    limits = session.get("stocks", ())
    hits = {row.get("symbol") for row in (limits.values() if isinstance(limits, dict) else limits)}
    count = sum(symbol in hits for symbol in symbols)
    return {"count": count, "ratio": count / len(symbols) if symbols else None, "median": strength["median"]}


def market_links(item, session):
    canonical = {key for name in item.get("topics", ()) for key in normalize_topic(name)}
    strong = sorted(session.get("groups", ()), key=lambda row: row.get("score") or 0, reverse=True)
    strong = [group for group in strong if group.get("kind", "concept") == "concept"][:5]
    return {group["name"] for group in strong if canonical.intersection(normalize_topic(group["name"]))}


def order_strength(proof, quote, history=None):
    amount = proof.get("yuan")
    if proof.get("kind") != "重大合同或中标" or not amount:
        return proof
    revenue = proof.get("revenueRatio")
    cap = decimal(quote.get("floatCap"))
    liquidity = decimal((history or {}).get("typical"))
    multiplier = amount / (float(liquidity)*15) if liquidity and liquidity > 0 else None
    relative = amount / float(cap) * 100 if cap and cap > 0 else None
    note = [proof["note"]]
    if revenue is not None:
        note.append(f"占最近审计营收 {revenue:g}%")
    elif relative is not None:
        note.append(f"约占流通市值 {relative:.1f}%")
    elif multiplier is not None:
        note.append(f"约为 15 倍日成交额基准的 {multiplier:.2f} 倍")
    elastic = revenue >= 20 if revenue is not None else (relative or 0) >= 10
    if proof.get("longCycle"):
        note.append("长周期工程单")
    return {**proof, "floatCapRatio": relative, "liquidityMultiple": multiplier, "elastic": elastic,
            "note": " · ".join(note)}



def normalize_topic(text):
    normalized = BOARD_PREFIX.sub("", unicodedata.normalize("NFKC", text).strip())
    parts = re.split(r"[()/、]", normalized)
    keys = (re.sub(r"\s+", "", part).casefold().removesuffix("概念") for part in parts)
    return tuple(dict.fromkeys(TOPIC_ALIASES.get(key, key) for key in keys if key))


def theme_targets(item, session, leaders, blocked, excluded):
    """Use explicit structured subjects and complete board archives only."""
    if NEWS_DIGEST.search(item.get("title", "")):
        return []
    topics = {key for name in item["topics"] if not TOPIC_EXCLUDE.search(name) for key in normalize_topic(name)}
    quotes = session.get("marketQuotes") or session.get("observationQuotes", {})
    memberships = session.get("membership", ())
    industries = defaultdict(list)
    concepts = Counter()
    for group in memberships:
        if group.get("kind") == "industry":
            for symbol in group["symbols"]:
                industries[symbol].append(group["name"])
        elif group.get("kind") == "concept":
            concepts.update(group["symbols"])
    groups = []
    for group in memberships:
        symbols = group["symbols"]
        keys = normalize_topic(group["name"])
        matched = sorted(topics.intersection(keys))
        if not matched or TOPIC_EXCLUDE.search(group["name"]) or not group.get("full") or not 2 <= len(symbols) <= 250:
            continue
        rules = [PURITY[key] for key in matched if key in PURITY]
        available = []
        for symbol in symbols:
            if not market_board(symbol) or symbol in blocked or symbol[2:] in excluded:
                continue
            direct = symbol in item["stocks"]
            quote = quotes.get(symbol, {})
            name = quote.get("name") or item["stocks"].get(symbol)
            cash = decimal(quote.get("amount")) or 0
            if not name or risky_name(name):
                continue
            tags = industries[symbol]
            industry_denied = any(part in tag for rule in rules for part in rule["industryDeny"] for tag in tags)
            explicitly_denied = any(symbol[2:] in rule.get("denyAnchors", ()) for rule in rules)
            allowed = any(part in tag for rule in rules for part in rule["industryAllow"] for tag in tags)
            anchored = any(symbol[2:] in rule["anchors"] for rule in rules)
            if not direct and (explicitly_denied or not anchored and (industry_denied or (rules and not allowed and tags))):
                continue
            if not (direct or symbol in leaders or cash >= CORE_CAPACITY or anchored and cash >= MIN_LIQUIDITY):
                continue
            concept_penalty = 0 if anchored else min(5, max(0, concepts[symbol]-12)//3)
            purity = max(0, 5 * anchored + 3 * allowed - concept_penalty)
            change = quote_change(quote)
            available.append((symbol, name, direct, purity, symbol in leaders, change if change is not None else -100, cash))
        available.sort(key=lambda row: (not row[2], -row[3], not row[4], -row[5], -row[6], row[0]))
        if len(available) < 2:
            continue
        links = {symbol: (name, direct) for symbol, name, direct, *_ in available[:4]}
        quality = (min(3, sum(row[2] for row in available)), sum(row[3] for row in available[:4]),
                   sum(row[4] for row in available[:4]), min(len(available), 8), sum(row[6] for row in available[:4]))
        groups.append((quality, matched[0], group["name"], links))
    return sorted(groups, key=lambda row: row[0], reverse=True)


def overseas_events(rows, start, cutoff, seen):
    if not start < seen < cutoff:
        return []
    events = []
    for row in rows:
        mapping = OVERSEAS_THEMES.get(row["code"])
        if not mapping or row.get("stale") or row["change"] < mapping[0]:
            continue
        published = dt.datetime.fromisoformat(row["stamp"])
        if not start < published <= seen:
            continue
        _, theme, topics = mapping
        events.append({"source": "overseas", "id": f'{row["code"]}:{row["stamp"]}',
                       "title": f'{row["name"]} {row["change"]:+.2f}%', "precision": "time",
                       "url": f'https://qt.gtimg.cn/q={row["code"]}', "published": row["stamp"],
                       "seen": seen.isoformat(timespec="seconds"), "stocks": {}, "topics": topics,
                       "proof": {"kind": "隔夜硬涨幅映射", "theme": True,
                                 "note": f'{theme} · {"上游延时行情 · " if row.get("delayed") else ""}只映射已归档的生产端板块'}})
    return events


def historical_inputs(bars, days, symbol=None):
    latest = days[-20:]
    samples = [bars[date] for date in latest if date in bars and bars[date].get("tradestatus") == "1"]
    amounts = [value for row in samples if (value := decimal(row.get("amount"))) and value > 0]
    if not samples or samples[-1].get("isST") != "0" or len(amounts) < 12:
        return None
    ratios = []
    for date in latest[-5:]:
        row = bars.get(date, {})
        final, prior = decimal(row.get("close")), decimal(row.get("preclose"))
        if row.get("tradestatus") == "0":
            ratios.append(D(1))
        elif final and prior and min(final, prior) > 0:
            ratios.append(final / prior)
        else:
            break
    result = {"typical": float(median(amounts)), "amountSamples": len(amounts),
              "runup": float((prod(ratios) - 1) * 100) if len(ratios) == 5 else None}
    if symbol is None:
        return result
    first = next((index for index, date in enumerate(days) if date in bars), len(days))
    count, big_days, cover = 0, 0, 0
    for index, date in enumerate(days):
        if index < max(len(days)-60, first+5):
            continue
        row = bars.get(date, {})
        final, prior, high, cash = (decimal(row.get(key)) for key in ("close", "preclose", "high", "amount"))
        if row.get("tradestatus") != "1" or row.get("isST") != "0" or not (final and prior and high and cash):
            continue
        if min(final, prior, cash) <= 0 or high < final:
            continue
        ceiling = limit_price(prior, symbol)
        if high > ceiling:
            continue
        cover += 1
        count += final == ceiling
        big_days += (final - prior) * 10 >= prior
    return {**result, "limitUps60": count if cover else None, "limitSamples": cover, "bigDays60": big_days if cover else None}


def core_quality(history, symbol=None):
    cash, count = history["typical"], history.get("limitUps60")
    if cash < MIN_LIQUIDITY:
        return None
    if symbol and growth_board(symbol) and (cash >= CORE_CAPACITY or count or (history.get("bigDays60") or 0) >= 2):
        return "弹性前排"
    if cash >= CORE_CAPACITY:
        return "容量中军"
    if count:
        return "涨停前排"
    return None


def decision(item, *, risk=None, auction=None):
    base = item.get("preDecision")
    if not base:
        reasons = []
        if any(event.get("proof", {}).get("longCycle") for event in item.get("events", ())):
            reasons.append("长周期工程单，短线弹性存疑")
        if any(event.get("proof", {}).get("pending") for event in item.get("events", ())):
            reasons.append("交易仍在筹划或待交割")
        if item.get("runupRisk"):
            reasons.append("近 5 日涨幅超过 15%，谨防潜伏盘兑现")
        sources = {event.get("source") for event in item.get("events", ())}
        if sources == {"personal-deepseek"}:
            reasons.append("手动消息待独立核验")
        elif "cninfo" not in sources or item.get("evidencePending"):
            reasons.append("媒体或板块映射待独立确认")
        if item.get("limitSamples", 0) < 48 and item.get("power") is not None and not item.get("core"):
            reasons.append("股性与容量待补")
        base = {"state": "doubt" if reasons else "observe",
                "reason": " · ".join(reasons) if reasons else "原文已核实，股性或容量达标"}
    if risk:
        return {"state": "abandon", "reason": "已出现正式风险公告"}
    status = (auction or {}).get("status")
    if status in ("rejected", "no-match", "risk"):
        return {"state": "abandon", "reason": auction["label"]}
    if status == "sealed":
        return {**base, "mode": "风向标观察", "reason": f'{base["reason"]} · 竞价一字封死'}
    if status in ("watch", "at-limit"):
        first = f'{base["reason"]} · ' if base["state"] == "doubt" else ""
        return {"state": "doubt", "reason": first + auction["label"]}
    if status == "passed":
        return {**base, "reason": f'{base["reason"]} · 竞价达标'}
    return base


def auction_plan(symbol, typical):
    median_cash = decimal(typical)
    minimum = max(D(CASH_MIN), median_cash*RATIO_MIN) if median_cash else D(CASH_MIN)
    return {"gapMin": 2, "gapMax": 12 if growth_board(symbol) else 7, "cashMin": CASH_MIN,
            "ratioMin": float(RATIO_MIN), "effectiveCash": float(minimum)}


def decorate(item):
    return {**item, "market": market_board(item["symbol"]), "decision": decision(item, risk=item.get("risk"), auction=item.get("auction")),
            "auctionPlan": auction_plan(item["symbol"], item.get("typical"))}
