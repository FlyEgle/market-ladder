"""Industry and concept membership and ranking."""

import re
from collections import defaultdict

from market_ladder.watch.selector import group_strength
BLOCK_EXCLUSIONS = (
    "融资融券", "沪股通", "深股通", "沪深股通", "富时", "msci", "标普", "昨日涨停",
    "昨日连板", "昨日触板", "预盈预增", "预增预盈", "机构重仓", "微盘股",
    "低价股", "次新股", "转债标的", "注册制次新",
    "自贸", "新区", "海峡", "含b股", "含h股", "ppp", "参股", "抖音概念", "互联金融", "创投",
)
REGIONS = (
    "北京 天津 上海 重庆 河北 山西 辽宁 吉林 黑龙江 江苏 浙江 安徽 福建 江西 山东 "
    "河南 湖北 湖南 广东 海南 四川 贵州 云南 陕西 甘肃 青海 台湾 宁夏 新疆 广西 西藏 内蒙古 "
    "深圳 广州 杭州 宁波 成都 武汉 厦门 青岛 大连 济南 南京 苏州 无锡 长沙 合肥 哈尔滨 "
    "呼和浩特 香港 澳门 京津冀 长三角 珠三角 粤港澳 成渝 海南自贸区"
).split()


def allow_concept(name):
    normalized = re.sub(r"\s+", "", name).casefold()
    if any(term in normalized for term in BLOCK_EXCLUSIONS):
        return False
    return all(normalized not in (place, f"{place}板块", f"{place}本地股") for place in REGIONS)


def build_groups(industry, concept_frame, active, full_industry=False):
    by_code = {symbol[2:]: symbol for symbol in active}
    members = defaultdict(set)
    for symbol, name in industry.items():
        if name and symbol in active:
            members["industry", name].add(symbol)
    if concept_frame is not None:
        column_name = next((k for k in ("blockname", "name", "block_name") if k in concept_frame), None)
        if column_name is None or "code" not in concept_frame:
            raise ValueError(f"无法识别通达信板块列：{list(concept_frame.columns)}")
        for name, code in concept_frame[[column_name, "code"]].itertuples(index=False, name=None):
            symbol = by_code.get(str(code).zfill(6))
            if symbol and allow_concept(str(name).strip()):
                members["concept", str(name).strip()].add(symbol)

    return [{"kind": kind, "name": name, "symbols": sorted(codes),
             "full": kind == "concept" or full_industry}
            for (kind, name), codes in sorted(members.items())]


def rank_groups(membership, stocks, quotes=None):
    quotes = quotes or {}
    hits = {row["symbol"]: row for row in stocks}
    entries = []
    for group in membership:
        kind, name = group["kind"], group["name"]
        codes = set(group["symbols"])
        matched = codes & hits.keys()
        full_group = group.get("full", kind == "concept")
        if not matched or (kind == "concept" and not allow_concept(name)):
            continue
        items = [hits[code] for code in sorted(matched)]
        lead = min(items, key=lambda row: (-row["streak"], row.get("firstSeal") or "99", -row["amount"], row["symbol"]))
        strength = group_strength(codes, quotes) if full_group else {"average": None, "median": None, "sample": 0, "pure": False}
        entries.append({"key": f"{kind}:{name}", "kind": kind, "name": name, "size": len(codes) if full_group else None,
                        "codes": [row["symbol"] for row in items], "count": len(items),
                        **strength, "pure": strength["pure"] and (kind != "concept" or len(codes) <= 250),
                        "ratio": len(items) / len(codes) if full_group else None,
                        "leader": {"name": lead["name"], "symbol": lead["symbol"], "streak": lead["streak"]},
                        "effective": sum(.5 if row["onePrice"] else 1 for row in items),
                        "height": max(row["streak"] for row in items)})
        for row in items:
            row["groups"].append(f"{kind}:{name}")
    entries.sort(key=lambda group: (group["kind"], not group["pure"], -group["effective"],
                                    -(group["ratio"] or 0), -group["height"], group["name"]))
    return entries
