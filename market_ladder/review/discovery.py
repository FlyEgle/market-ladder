"""Read-only after-close research proposals from as-of-date, uncovered memberships."""
import json
import re
from collections import defaultdict
from pathlib import Path
from statistics import median

from market_ladder.core.settings import cluster_rule
from market_ladder.paths import CONFIG_DIR
from market_ladder.review.curated import load_baskets
from market_ladder.review.rotation import cluster_symbols, groups_for
from market_ladder.review.rotation_history import eligible_universe, finite
from market_ladder.review.sectors import allow_concept


def discovery_policy():
    return json.loads((CONFIG_DIR / "discovery.json").read_text(encoding="utf-8"))


def display_name(name):
    return re.sub(r"^[A-Z]\d{2}(?=[\u3400-\u9fff])", "", name.strip())


def board_members(rows, policy):
    return {(row["kind"], row["name"]): set(row["symbols"]) for row in rows
            if row.get("kind") in policy["kinds"] and row.get("full", True)
            and (row["kind"] != "concept" or allow_concept(row["name"]))}


def covered_universe(db, session, standard):
    curated = load_baskets(day=session["date"], strict=True)
    covered = {m["symbol"] for group in curated.values() for m in group["members"]}
    names = {display_name(group["display_name"]) for group in curated.values()}
    filename = db.execute("PRAGMA database_list").fetchone()[2]
    if filename:
        path = Path(filename).with_name("custom_clusters.local.json")
        if path.is_file():
            rules = json.loads(path.read_text(encoding="utf-8"))["clusters"]
            if not isinstance(rules, list):
                raise ValueError("本地产业簇应为列表")
            for raw in rules:
                rule = cluster_rule({**raw, "keywords": raw.get("keywords", []), "symbols": [
                    str(s).lower().removeprefix("sh").removeprefix("sz") for s in raw.get("symbols", [])]})
                names.add(display_name(rule["name"]))
                covered.update(cluster_symbols(session, standard, rule["keywords"], rule["symbols"]))
    return covered, names


def prices(rows):
    result = {}
    for symbol, close, prev, cash in rows:
        close, prev, cash = finite(close), finite(prev), finite(cash)
        if close and prev and cash and min(close, prev, cash) > 0:
            result[symbol] = ((close / prev - 1) * 100, cash)
    return result


def prior_history(db, day, policy):
    """Each past close is paired with membership from that same archive."""
    past = []
    amounts = defaultdict(list)
    days = max(policy["baselineDays"], policy["continuityDays"])
    records = db.execute("""SELECT day, json_extract(payload,'$.membership'),json_extract(payload,'$.marketExpected')
        FROM session WHERE day < ? ORDER BY day DESC LIMIT ?""", (day, days))
    for i, (date, raw, expected) in enumerate(records):
        daily = prices(db.execute("SELECT symbol,close,previous,amount FROM market_daily_quotes WHERE day=?", (date,)))
        if not daily or expected and len(daily) < expected * policy["minimumMarketCoverage"]:
            continue
        if i < policy["baselineDays"]:
            for symbol, (_, amount) in daily.items():
                amounts[symbol].append(amount)
        if i < policy["continuityDays"] and raw:
            market = median(ret for ret, _ in daily.values())
            past.append((board_members(json.loads(raw), policy), daily, market))
    return past, {s: median(cash) for s, cash in amounts.items() if len(cash) >= policy["minimumBaselineDays"]}


def continuity(key, symbols, history, policy):
    positive = valid = 0
    for boards, prices_by_symbol, market in history:
        # A stock added to this theme today supplies no retrospective theme evidence.
        changes = [prices_by_symbol[s][0] for s in symbols.intersection(boards.get(key, ()), prices_by_symbol)]
        if len(changes) < max(policy["minimumMembers"], len(symbols) * policy["minimumQuoteCoverage"]):
            continue
        valid += 1
        ret = median(changes)
        positive += ret > policy["minimumPriorChange"] and ret - market > policy["minimumPriorExcess"]
    return positive, valid


def same_family_parent(parent, child, board, other, policy):
    """Use observed constituent containment or declared industry taxonomy, never a loose name prefix."""
    if parent["kind"] != "industry" or child["kind"] != "industry":
        return False
    name, leaf = parent["name"], child["name"]
    if leaf in policy["parentChildren"].get(name, ()):
        return True
    if name in policy["parentChildren"].get(leaf, ()):
        return False
    if board > other:
        return True
    return name != leaf and (leaf == "其他" + name or re.fullmatch(re.escape(name) + r"[ⅠⅡⅢⅣⅤIVX]+", leaf))


def reduce_hierarchy(candidates, groups, policy):
    leaves = []
    for key, proposal in candidates.items():
        if not any(key != other and same_family_parent(proposal, child, groups[key], groups[other], policy)
                   for other, child in candidates.items()):
            leaves.append(proposal)
    leaves.sort(key=lambda r: (-r["score"], -r["excess"], -r["limitCount"], r["key"]))
    def family_name(name):
        return re.sub(r"(?<=[\u3400-\u9fff])[ⅠⅡⅢⅣⅤIVX]+$", "", name)

    families = {family_name(r["name"]) for r in candidates.values() if r["kind"] == "industry"}
    distinct, seen, seen_families = [], set(), set()
    for leaf in leaves:
        identity = frozenset(leaf["symbols"])
        if identity in seen:
            continue
        if leaf["kind"] == "industry":
            family = family_name(leaf["name"])
            if family.startswith("其他") and family[2:] in families:
                family = family[2:]
            if family in seen_families:
                continue
            seen_families.add(family)
        distinct.append(leaf)
        seen.add(identity)
    return distinct


def discover(db, session, excluded_codes=(), *, policy=None, historical=False):
    policy = discovery_policy() if policy is None else policy
    day = session["date"]
    result = {"day": day, "status": "MISSING", "previewLimit": policy["previewLimit"], "proposals": []}
    if historical:
        # A modern local cluster rule would introduce hindsight into a repaired prior session.
        prior = db.execute("SELECT json_extract(payload,'$.directionDiscovery') FROM session WHERE day=?", (day,)).fetchone()
        if prior and prior[0]:
            return json.loads(prior[0])
        return {**result, "reason": "历史归档未冻结当日产业簇覆盖范围"}

    quotes = eligible_universe(session, excluded_codes)
    today = prices((s, q.get("close"), q.get("previous"), q.get("amount")) for s, q in quotes.items())
    groups = board_members(session.get("membership", ()), policy)
    expected = session.get("marketExpected") or 0
    if (not today or not groups or len(today) < len(quotes) * policy["minimumQuoteCoverage"]
            or len(session.get("marketQuotes", {})) < expected * policy["minimumMarketCoverage"]):
        return {**result, "reason": "全市场收盘行情或完整板块成分暂缺"}
    try:
        standard = tuple(groups_for(session, curated={}).values())
        covered, names = covered_universe(db, session, standard)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {**result, "reason": "精选或自定义产业簇配置暂不可核验"}
    market = median(ret for ret, _ in today.values())
    sealed = {stock["symbol"] for stock in session.get("stocks", ())}
    history, baselines = prior_history(db, day, policy)
    proposals = {}
    for key, board in groups.items():
        kind, raw = key
        name = display_name(raw)
        if name in names or not policy["minimumMembers"] <= len(board) <= policy["maximumMembers"]:
            continue
        available = board.intersection(today)
        members = available - covered
        if (len(available) < len(board) * policy["minimumQuoteCoverage"] or len(members) < policy["minimumMembers"]
                or len(available - members) > len(available) * policy["maximumCoveredShare"]):
            continue
        changes = [today[s][0] for s in members]
        change = median(changes)
        excess = change - market
        if (change < policy["minimumChange"] or excess < policy["minimumExcess"]
                or sum(r > 0 for r in changes) < len(members) * policy["minimumRisingShare"]):
            continue
        sampled = sorted(members.intersection(baselines))
        ratio = (sum(today[s][1] for s in sampled) / sum(baselines[s] for s in sampled)
                 if sampled and len(sampled) >= len(members) * policy["minimumVolumeCoverage"] else None)
        hits = len(members & sealed)
        if hits < policy["minimumLimitCount"] and (ratio is None or ratio < policy["minimumVolumeRatio"]):
            continue
        positive, valid = continuity(key, members, history, policy)
        factors = {"change": change, "excess": excess, "volumeRatio": (ratio - 1 if ratio is not None else 0),
                   "limitShare": hits / len(members), "continuityShare": positive / valid if valid else 0}
        score = sum(weight * factors[field] for field, weight in policy["scoreWeights"].items())
        # The form's keywords match *substrings*. Only prefill a keyword if it
        # reproduces these members; otherwise the verified code list is sufficient.
        matched = cluster_symbols(session, standard, [name], [])
        proposals[key] = {"key": f"{kind}:{raw}", "kind": kind, "name": name, "score": score,
                          "change": change, "excess": excess, "volumeRatio": ratio, "limitCount": hits,
                          "memberCount": len(members), "priorPositiveDays": positive, "historyDays": valid,
                          "keywords": [name] if matched == members else [], "symbols": sorted(s[2:] for s in members)}
    return {**result, "status": "READY", "proposals": reduce_hierarchy(proposals, groups, policy)}
