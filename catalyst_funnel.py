"""Deterministic theme, stock quality and decision rules for premarket review."""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from decimal import Decimal as D
from math import prod
from statistics import median

from market_data import decimal, growth_board, limit_price, market_board, risky_name

CASH_MIN = 15_000_000
RATIO_MIN = D(".08")
MIN_LIQUIDITY = 50_000_000
CORE_CAPACITY = 150_000_000
MAX_THEMES = 3
POSITION_HIGH = 15
TOPIC_EXCLUDE = re.compile("股通|融资|融券|低价|微盘|预增|机构重仓|股指|昨日|当地|精选|ST|连板|异动")
BOARD_PREFIX = re.compile(r"^[A-Z][0-9]{2}(?![A-Za-z0-9])\s*")
TOPIC_ALIASES = {
    "cpo": "光模块", "光电共封装": "光模块", "共封装光学": "光模块", "光通信模块": "光模块",
    "ai算力": "算力", "人工智能算力": "算力", "智算": "算力",
    "固态电池产业": "固态电池", "低空产业": "低空经济", "商业太空": "商业航天",
    "人形机器人产业": "人形机器人", "具身智能机器人": "具身智能",
}
# An explicit positive channel from the commodity to its producers. No index-to-stock keyword expansion.
OVERSEAS_THEMES = {
    "fuCL": (2.5, "原油上行", ("石油和天然气开采业", "油气开采", "石油开采")),
    "hf_XAU": (2., "黄金上行", ("黄金", "黄金采掘")),
    "hf_CAD": (2., "铜价上行", ("铜矿", "铜矿采选", "铜矿资源")),
}


def normalize_topic(text):
    normalized = BOARD_PREFIX.sub("", unicodedata.normalize("NFKC", text).strip())
    parts = re.split(r"[()/、]", normalized)
    keys = (re.sub(r"\s+", "", part).casefold().removesuffix("概念") for part in parts)
    return tuple(dict.fromkeys(TOPIC_ALIASES.get(key, key) for key in keys if key))


def theme_targets(item, session, leaders, blocked, excluded):
    """Use explicit structured subjects and complete board archives only."""
    topics = {key for name in item["topics"] if not TOPIC_EXCLUDE.search(name) for key in normalize_topic(name)}
    quotes = session.get("observationQuotes", {})
    groups = []
    for group in session.get("membership", ()):
        symbols = group["symbols"]
        keys = normalize_topic(group["name"])
        if (not topics.intersection(keys) or TOPIC_EXCLUDE.search(group["name"])
                or not group.get("full") or not 2 <= len(symbols) <= 250):
            continue
        available = []
        for symbol in symbols:
            if not market_board(symbol) or symbol in blocked or symbol[2:] in excluded:
                continue
            direct = symbol in item["stocks"]
            quote = quotes.get(symbol, {})
            name = quote.get("name") or item["stocks"].get(symbol)
            cash = decimal(quote.get("amount")) or 0
            if not name or risky_name(name) or not (direct or symbol in leaders or cash >= CORE_CAPACITY):
                continue
            available.append((symbol, name, direct, symbol in leaders, cash))
        available.sort(key=lambda row: (not row[2], not row[3], -row[4], row[0]))
        if len(available) < 2:
            continue
        links = {symbol: (name, direct) for symbol, name, direct, _, _ in available[:4]}
        quality = (min(3, sum(row[2] for row in available)), sum(row[3] for row in available[:4]),
                   min(len(available), 8), sum(row[4] for row in available[:4]))
        groups.append((quality, keys[0], group["name"], links))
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
    count, cover = 0, 0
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
    return {**result, "limitUps60": count if cover else None, "limitSamples": cover}


def core_quality(history):
    cash, count = history["typical"], history.get("limitUps60")
    if cash < MIN_LIQUIDITY:
        return None
    if cash >= CORE_CAPACITY:
        return "容量中军"
    if count:
        return "涨停前排"
    return None


def decision(item, *, risk=None, auction=None):
    base = item.get("preDecision")
    if not base:
        reasons = []
        if item.get("runupRisk"):
            reasons.append("近 5 日涨幅超过 15%，谨防潜伏盘兑现")
        if not any(event.get("source") == "cninfo" for event in item.get("events", ())) or item.get("evidencePending"):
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
