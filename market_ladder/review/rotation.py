"""Daily liquidity-selected baskets and their as-of-date cross-sectional rotation."""
import json
import math
from pathlib import Path
from statistics import median

from market_ladder.review.curated import ROTATION_POLICY, eligible_group_size, load_baskets
from market_ladder.review.rotation_history import (cached, eligible_universe, fill_core, profiles, recent_dates,
                                                   seed_local_history, store_closes, top_share, quote_rows)
from market_ladder.review.sectors import allow_concept

WATCH, CONFIRMED, UNKNOWN = "潜伏异动","承接确认","UNKNOWN"
METRICS = ("ret","excess","upRatio","volRatio","relVolRatio","ma20Breadth","topShare")


def groups_for(session, local=None, *, curated=None):
    groups = {}
    for row in session.get("membership",()):
        kind,name = row["kind"],row["name"]
        symbols = set(row["symbols"])
        if kind in ("industry","concept") and eligible_group_size(len(symbols)) and (kind!="concept" or allow_concept(name)):
            groups[kind+":"+name] = (name,symbols)
    if local and local.is_file():
        standard_groups = tuple(groups.values())
        try:
            custom = json.loads(local.read_text())
            for rule in custom["clusters"]:
                name = rule["name"].strip()
                keywords = rule.get("keywords", [])
                codes = rule.get("symbols", [])
                if not isinstance(keywords,list) or not isinstance(codes,list) or not all(isinstance(w,str) for w in keywords):
                    raise ValueError("keywords 和 symbols 应为列表")
                symbols = cluster_symbols(session, standard_groups, keywords, codes)
                if name and eligible_group_size(len(symbols)):
                    groups["custom:"+name] = (name,symbols)
        except (ValueError,TypeError,KeyError,AttributeError,OSError) as error:
            session["issues"].append({"label":f"自定义题材配置无效（{type(error).__name__}）","count":None})
    if curated is None:
        curated = load_baskets(day=session.get("date"))
    for key, basket in curated.items():
        symbols = {m["symbol"] for m in basket["members"] if m["role"] in basket["aggregation_roles"]}
        groups["curated:"+key] = (basket["display_name"], symbols)
    return groups


def cluster_symbols(session, standard_groups, keywords, codes):
    symbols = set()
    for raw in codes:
        symbol = str(raw).strip().lower()
        if len(symbol)==6 and symbol.isdigit():
            symbol = ("sh" if symbol.startswith("6") else "sz") + symbol
        if symbol in session.get("marketQuotes", {}):
            symbols.add(symbol)
    for name, members in standard_groups:
        if any(word and word in name for word in keywords):
            symbols.update(members)
    return symbols


def choose(groups, stocks, allowed):
    chosen = {}
    for key,(name,symbols) in groups.items():
        eligible = (stocks[s] for s in symbols if s in stocks and s in allowed and stocks[s]["meanAmount20"]>=ROTATION_POLICY["minMeanAmount"])
        members = sorted(eligible,key=lambda m:(-m["meanAmount20"],m["symbol"]))[:ROTATION_POLICY["maxCore"]]
        # Keep the missing group visible in history without publishing an undersized core basket.
        if len(members)<ROTATION_POLICY["minCore"]:
            members = []
        chosen[key] = dict(key=key,name=name,members=members,size=len(members))
    return chosen


def measure(row, base_ret, base_vol):
    members = row["members"]
    valid = [m for m in members if m["historyDays"]>=ROTATION_POLICY["minHistory"] and m["ma20"] is not None]
    row.update(dict.fromkeys(METRICS), covered=len(valid), watchHit=None)
    if len(members)<ROTATION_POLICY["minCore"] or len(valid)<len(members)*ROTATION_POLICY["minCoverage"] or base_ret is None:
        return
    changes = [m["change"] for m in members]
    extra_amounts = [m["amount"] - m["medianAmount20"] for m in valid]
    ret = sum(changes)/len(changes)
    volume = sum(m["amount"] for m in valid)/sum(m["medianAmount20"] for m in valid)
    row.update(ret=ret,excess=ret-base_ret,volRatio=volume,
               relVolRatio=volume/max(ROTATION_POLICY["marketVolumeFloor"],base_vol) if base_vol is not None else None,
               upRatio=sum(c>0 for c in changes)/len(changes), ma20Breadth=sum(m["aboveMA20"] for m in valid)/len(valid),
               topShare=top_share(changes, extra_amounts))


def rank_hits(rows):
    p = ROTATION_POLICY
    ranked = sorted((r for r in rows if r["relVolRatio"] is not None),
                    key=lambda r:(-r["excess"],-r["relVolRatio"],r["key"]))
    for i,r in enumerate(ranked):
        r["rank"] = i+1
        r["watchHit"] = (i < math.ceil(len(ranked)*p["topFraction"]) and r["excess"]>0 and r["upRatio"]>p["minBreadth"]
                         and r["relVolRatio"]>=p["minRelativeVolume"] and r["volRatio"]>=p["minVolumeRatio"]
                         and r["topShare"] is not None and r["topShare"]<=p["maxTopShare"])


def advance(row, prior):
    p = ROTATION_POLICY
    prev = prior[-1] if prior else {}
    confirmed, misses = prev.get("confirmed",False),prev.get("misses",0)
    recent = [*prior, row][-p["confirmationWindow"]:]
    last_three = [*prior, row][-3:]
    row["excess3"] = sum(r["excess"] for r in last_three) if len(last_three)==3 and all(r.get("excess") is not None for r in last_three) else None
    if row["watchHit"] is None:
        row.update(state=UNKNOWN,confirmed=confirmed,misses=0)
        return
    if confirmed:
        misses = misses+1 if row["excess"]<0 or row["upRatio"]<p["minBreadth"] else 0
        confirmed = misses < p["exitMisses"]
    elif sum(r.get("watchHit") is True for r in recent)>=p["requiredHits"]:
        older = prior[-p["confirmationWindow"]].get("ma20Breadth") if len(prior)>=p["confirmationWindow"] else None
        confirmed = row["ma20Breadth"]>=p["minBreadth"] or (older is not None and row["ma20Breadth"]>older and row["excess"]>=0)
    row.update(confirmed=confirmed,misses=misses if confirmed else 0,state=CONFIRMED if confirmed else WATCH if row["watchHit"] else "观察")


def publish_rotation(db, session, result):
    """Join the caller's archive transaction, so an abandoned refresh cannot change tomorrow's baskets."""
    day = session["date"]
    quotes = session.get("marketQuotes")
    store_closes(db, day, quotes, session.get("observationQuotes"))
    if not quotes or not result or not result.get("clusters"):
        return
    write_rotation_rows(db, day, result)


def write_rotation_rows(db, day, result):
    rows = result["clusters"]
    write_curated_rows(db, day, (r for r in rows if r.get("researchOnly")))
    _replace_rows(db, day, (r for r in rows if not r.get("researchOnly")), "rotation_day")


def write_curated_rows(db, day, rows):
    _replace_rows(db, day, rows, "curated_rotation_day")


def _replace_rows(db, day, rows, table):
    db.execute(f"DELETE FROM {table} WHERE day=?", (day,))
    db.executemany(f"INSERT INTO {table} VALUES(?,?,?)", (
        (day, row["key"], json.dumps({k:v for k,v in row.items() if k!="history"},ensure_ascii=False,allow_nan=False))
        for row in rows))


HISTORY_FIELDS = ("excess", "relVolRatio", "ma20Breadth")


def matrix_history(db, days):
    if not days:
        return {}
    # Load only the fields needed for the chart and inter-day state transitions.
    fields = (*HISTORY_FIELDS, "watchHit", "confirmed", "misses")
    columns = ", ".join(f"json_extract(payload,'$.{field}')" for field in fields)
    rows = db.execute(f"""SELECT day,group_key,{columns} FROM rotation_day WHERE day BETWEEN ?1 AND ?2
                          UNION ALL SELECT day,group_key,{columns} FROM curated_rotation_day WHERE day BETWEEN ?1 AND ?2""",
                      (days[0], days[-1]))
    history = {}
    for day, key, *values in rows:
        row = dict(zip(fields, values))
        # SQLite JSON booleans are returned as integers. Missing hits remain unknown.
        if row["watchHit"] is not None:
            row["watchHit"] = bool(row["watchHit"])
        row["confirmed"] = bool(row["confirmed"])
        row["misses"] = row["misses"] or 0
        history[day, key] = row
    return history


def attach_matrix(result, cells):
    days, current = result["dates"], result["day"]
    available = {day for day, _ in cells}
    if result["clusters"]:
        available.add(current)
    result["archivedDates"] = [day for day in days if day in available]
    for group in result["clusters"]:
        history = []
        for day in days:
            row = group if day == current else cells.get((day, group["key"]), {})
            history.append({"day": day, **{field: row.get(field) for field in HISTORY_FIELDS}})
        group["history"] = history


def advance_matrix(db, result):
    days = result["dates"]
    prior_days = [d for d in days if d < result["day"]]
    prior = matrix_history(db, prior_days)
    for group in result["clusters"]:
        depth = max(3, ROTATION_POLICY["confirmationWindow"])
        advance(group, [prior.get((d, group["key"]), {}) for d in prior_days[-depth:]])
    attach_matrix(result, prior)


def rotation(db, session, bs, excluded=(), *, publish=True, historical=False):
    day = session["date"]
    quotes = session.get("marketQuotes") or {}
    archived_days = seed_local_history(db,day)
    closes = {s:(c,p,a) for _,s,c,p,a,*_ in quote_rows(day,quotes)}
    path = db.execute("PRAGMA database_list").fetchone()[2]
    catalog = {} if historical else load_baskets(day=day)
    groups = groups_for(session, Path(path).parent/"custom_clusters.local.json" if path and not historical else None,
                        curated={})
    allowed = eligible_universe(session,excluded)
    attempted,errors = set(),[]
    while True:
        dates = sorted(set(recent_dates(db,day)) | {day})[-26:]
        history = cached(db,dates)
        for symbol,bar in closes.items():
            history[symbol][day] = bar
        stocks = profiles(day,dates,history,{s:quotes[s] for s in closes})
        baskets = choose(groups,stocks,allowed)
        if len(dates)>=21 and set(dates[-21:-1]).issubset(archived_days):
            break
        missing = {m["symbol"] for g in baskets.values() for m in g["members"] if m["historyDays"]<20}
        if not missing-attempted or len(errors)>=3 or not fill_core(db,bs,day,missing,attempted,errors):
            break
    rates = [m["change"] for m in stocks.values()]
    ratios = [m["volRatio"] for m in stocks.values() if m["volRatio"] is not None]
    base = median(rates) if rates else None
    vol = median(ratios) if ratios else None
    for row in baskets.values():
        measure(row,base,vol)
    rank_hits(baskets.values())
    history_dates = dates[-15:]
    if not quotes or not groups:
        session["issues"].append({"label":"动态轮动缺少当日成分或全市场快照","count":None})
    if errors:
        session["issues"].append({"label":"核心股历史日线部分待补","count":len(errors)})
    result = dict(day=day,dates=history_dates,clusters=sorted(baskets.values(),key=lambda r:(r.get("rank",1e8),r["key"])),
                  marketMedianRet=base,marketMedianVolRatio=vol,marketSample=len(rates),volumeSample=len(ratios),
                  fullVolumeSample=sum(m["historyDays"]==20 for m in stocks.values()))
    result["clusters"].extend(curated_rows(catalog, stocks, allowed, base, vol))
    if historical:
        result["clusters"].extend(json.loads(r[0]) for r in db.execute(
            "SELECT payload FROM curated_rotation_day WHERE day=? ORDER BY group_key", (day,)))
    advance_matrix(db, result)
    if publish:
        with db:
            publish_rotation(db, session, result)
    return result

def curated_rows(catalog, stocks, allowed, base, volume):
    groups = groups_for({}, curated=catalog)
    chosen = choose(groups, stocks, allowed)
    for raw_key, entry in catalog.items():
        row = chosen["curated:"+raw_key]
        registry = {m["symbol"]:m for m in entry["members"]}
        aggregation_count = len(groups[row["key"]][1])
        if not eligible_group_size(aggregation_count):
            row.update(members=[], size=0, coverageNote=f"可参与聚合的登记成分共 {aggregation_count} 只，不在轮动计算范围内")
        elif not row["members"]:
            row["coverageNote"] = f'符合当日风险及流动性条件的核心股不足 {ROTATION_POLICY["minCore"]} 只'
        row["members"] = [registry[m["symbol"]] | m for m in row["members"]]
        row.update(registryMembers=entry["members"], membersVersion=entry["members_version"], researchOnly=True)
        measure(row, base, volume)
        if row["members"] and row["excess"] is None:
            row["coverageNote"] = "有效历史样本或全市场比较基准不足"
    rank_hits(chosen.values())
    return list(chosen.values())


def curated_overlay(db, session, excluded=()):
    """Read an existing session and local closes; never fetch history or mutate the archive."""
    day = session["date"]
    rotation = session.get("clusterRotation") or {}
    if not rotation.get("dates"):
        return []
    catalog = load_baskets(day=day)
    symbols = {m["symbol"] for basket in catalog.values() for m in basket["members"]}
    quotes = {s:q for s,q in (session.get("marketQuotes") or {}).items() if s in symbols}
    dates = sorted(set(recent_dates(db, day)) | {day})
    history = cached(db, dates)
    for _,symbol,close,previous,amount,*_ in quote_rows(day, quotes):
        history[symbol][day] = (close, previous, amount)
    rows = curated_rows(catalog, profiles(day, dates, history, quotes), eligible_universe(session, excluded),
                        rotation.get("marketMedianRet"), rotation.get("marketMedianVolRatio"))
    advance_matrix(db, dict(day=day, dates=rotation["dates"], clusters=rows))
    return rows
