"""Read audited profit figures and growth bounds from forecast and earnings notices."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal as D

from market_data import decimal

ATTRIBUTION = r"归属于(?:上市公司|母公司|公司)(?:普通)?(?:股东|所有者)的?"
PARENT = rf"{ATTRIBUTION}净利润|归母净利(?:润)?"
DEDUCT = r"扣除非经常性损益(?:后)?的?"
ADJUSTED = (rf"{DEDUCT}(?:归母|{ATTRIBUTION})?净利润|{ATTRIBUTION}{DEDUCT}净利润"
            r"|扣非(?:后的?)?(?:归母)?净利(?:润)?")
METRIC = re.compile(rf"(?P<adjusted>{ADJUSTED})|(?P<parent>{PARENT})")
END = re.compile(r"基本每股收益|稀释每股收益|营业收入|利润总额|加权平均净资产收益率|每股净资产")
NUM = r"[+\-−－]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
SEP = r"(?:至|到|[-~～—–－])"
MONEY = r"(?:亿元|亿人民币|万元|万人民币|人民币元|元)"
SCALE = {"亿元":100_000_000, "亿人民币":100_000_000, "万元":10_000, "万人民币":10_000, "人民币元":1, "元":1}
MONEY_VALUE = re.compile(rf"({NUM})({MONEY})?{SEP}({NUM})({MONEY})|({NUM})({MONEY})")
GROWTH = re.compile(r"(?:同比|(?:与|比|较)上年同期(?:相比)?|上年同期相比)(?:同向)?(?:增长|上升|增加|提高)(?:幅度)?")
PERCENT = re.compile(rf"({NUM})%?{SEP}({NUM})%|({NUM})%")
TABLE_HEADER = re.compile(r"(?:本报告期|本期|本年度|本会计年度).{0,45}?(?:上年同期|上年度)")
TABLE_CHANGE = re.compile(r"增减变动|增减幅度|增减率|变动幅度|增减\(")
TABLE_END = re.compile(r"[二三四五]、(?:与|会计|业绩|其他|说明)|与会计师事务所沟通情况")
TABLE_UNIT = re.compile(rf"单位[:：](?:人民币)?({MONEY})")
TABLE_VALUE = re.compile(rf"\s*[:：]?\s*(亏损|盈利)?\s*[:：]?\s*({NUM})(?:\s*{SEP}\s*({NUM}))?"
                         r"(?=\s|$|比上年|较上年|同比)")
TABLE_RATE = re.compile(rf"\s+({NUM})(?:\s*%)?(?=\s|$)")
UNCERTAIN_LOWER = re.compile(r"最高|至多|不高于|不超过|小于|低于")
PRIOR = re.compile(r"(?:比|较|与)?(?:去年同期|上年同期|上年度|前次|原预计)")


def quantity(number):
    return decimal(number.replace(",", "").replace("−", "-").replace("－", "-"))


def lower_amount(section):
    match = MONEY_VALUE.search(section[:115])
    if not match:
        return None
    prefix = section[:match.start()]
    if (match.start() > 38 or UNCERTAIN_LOWER.search(prefix) or PRIOR.search(prefix)
            or re.search(r"影响|主要|导致|原因|增加|减少|变动", prefix)):
        return None
    if match[5]:
        values = [(match[5], match[6])]
    else:
        values = [(match[1], match[2] or match[4]), (match[3], match[4])]
    result = [quantity(raw) * SCALE[unit] for raw, unit in values]
    if re.search(r"亏损|为负|减亏", prefix) and not re.search(r"扭亏为盈|由亏转盈", prefix):
        return -max(map(abs, result))
    return min(result)


def growth_floor(section):
    for heading in GROWTH.finditer(section):
        match = PERCENT.search(section[heading.end():heading.end()+65])
        if not match:
            continue
        qualifier = section[heading.end():heading.end()+match.start()]
        if match.start() > 19 or UNCERTAIN_LOWER.search(qualifier) or re.search("由|下降|减少|扣非|净利润", qualifier):
            continue
        return min(quantity(match[1]), quantity(match[2])) if match[1] else quantity(match[3])
    return None


def table_row(tail, section, scale, has_change_column):
    current = TABLE_VALUE.match(tail)
    if not current:
        return None
    bounds = [quantity(number) for number in (current[2], current[3]) if number is not None]
    profit = -max(map(abs, bounds)) if current[1] == "亏损" else min(bounds)
    rest = tail[current.end():]
    prior = TABLE_VALUE.match(rest)
    rate = growth_floor(section)
    previous = None
    if prior and prior[3] is None:
        previous = quantity(prior[2])
        if prior[1] == "亏损":
            previous = -abs(previous)
        # A bare third column in a 快报 is accepted only if it agrees with the published amounts.
        if rate is None and has_change_column and previous > 0 and len(bounds) == 1:
            change = TABLE_RATE.match(rest[prior.end():])
            if change:
                reported = quantity(change[1])
                if abs((profit / previous - 1) * 100 - reported) <= D("0.5"):
                    rate = reported
    return profit * scale, rate, previous is not None and previous < 0


def first_disclosure(title, text):
    """Evidence for a large positive first disclosure, with a separate turnaround path."""
    raw = unicodedata.normalize("NFKC", text)
    positions = [i for i, char in enumerate(raw) if not char.isspace()]
    body = "".join(raw[i] for i in positions)
    if re.search(r"修正|更正|补充|下修|下调", title) or re.search(r"(?:前次|原)业绩预告(?:区间|情况)|本次(?:上调|修正)", body):
        return None
    sections = {"parent": [], "adjusted": []}
    matches = list(METRIC.finditer(body))
    header = TABLE_HEADER.search(body[:1400])
    units = list(TABLE_UNIT.finditer(body[:header.start()])) if header else []
    table = header if units else None
    end_table = TABLE_END.search(body, table.end()) if table else None
    for i, heading in enumerate(matches):
        end = matches[i+1].start() if i + 1 < len(matches) else len(body)
        if table:
            if heading.start() < table.end() or (end_table and heading.start() >= end_table.start()):
                continue
            if sections[heading.lastgroup]:
                continue
            if end_table:
                end = min(end, end_table.start())
        section = END.split(body[heading.end():min(end, heading.end()+220)], maxsplit=1)[0]
        values = None
        if table:
            # Locate wrapped PDF labels in compact text, then inspect raw cell separators.
            first = positions[heading.end()-1]+1
            boundary = heading.end()+len(section)
            after = positions[boundary] if boundary < len(positions) else len(raw)
            values = table_row(raw[first:after], section, SCALE[units[-1][1]],
                               bool(TABLE_CHANGE.search(body[table.end():heading.start()])))
        if not values and (amount := lower_amount(section)) is not None:
            values = (amount, growth_floor(section), bool(re.search(r"(?:上年同期|去年同期)(?:为|[:：])?亏损", section)))
        if values:
            sections[heading.lastgroup].append(values)
    # Positive data for both metrics must be present. Conflicting values fail closed.
    parent, adjusted = sections["parent"], sections["adjusted"]
    if not parent or not adjusted or min(item[0] for item in parent+adjusted) <= 0:
        return None
    profit = min(item[0] for item in parent)
    adjusted_profit = min(item[0] for item in adjusted)
    growth = min((item[1] for item in parent if item[1] is not None), default=None)
    if growth is not None and growth >= 50 and profit >= 30_000_000:
        return {"profitFloor": int(profit), "adjustedProfitFloor": int(adjusted_profit), "yoyFloor": float(growth),
                "note": f"首次披露归母净利下限 {profit/10000:,.0f} 万元，扣非为正，同比增幅下限 {growth:g}%"}
    turn_title = re.search("扭亏为盈|由亏转盈", title) and not re.search("未能|不能|无法|未实现", title)
    turn_body = re.search(r"(?:预计|实现|实现了)(?:将)?(?:扭亏为盈|由亏转盈)|(?:上年|去年)同期为亏损.{0,35}本期盈利", body)
    reported_turn = any(item[2] for item in parent)
    if profit >= 50_000_000 and (turn_title or turn_body or reported_turn):
        return {"profitFloor": int(profit), "adjustedProfitFloor": int(adjusted_profit), "turnaround": True,
                "note": f"首次披露扭亏为盈，归母净利下限 {profit/10000:,.0f} 万元，扣非为正"}
    return None
