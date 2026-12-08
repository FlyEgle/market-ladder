"""Read-only outcome review of archived watch pools and confirmation-day baskets."""
import json
from collections import defaultdict
from math import prod
from statistics import mean, median

from market_ladder.core.retention import decode_archive
from market_ladder.review.rotation_history import finite
from market_ladder.watch.adjustments import read_pool

HORIZONS = (1, 3, 5)
ROLES = ("前排连板", "主线容量核心", "龙虎榜资金", "主线弹性跟踪", "产业潜伏核心", "盘前催化", "DS研判", "手动自选")


def average(values):
    return round(mean(values), 4) if values else None


def summary(rows):
    valid = [r for r in rows if r["change"] is not None]
    changes = [r["change"] for r in valid]
    return {"samples": len(rows), "covered": len(valid), "change": average(changes),
            "excess": average([r["excess"] for r in valid]),
            "openPremium": average([r["openPremium"] for r in valid if r["openPremium"] is not None]),
            "tradableReturn": average([r["tradableReturn"] for r in valid if r["tradableReturn"] is not None]),
            "unbuyableCount": sum(r["unbuyable"] is True for r in valid),
            "tradableCount": sum(r["tradableReturn"] is not None for r in valid),
            "winRate": average([100 * (v > 0) for v in changes]),
            "lossRate": average([100 * (v <= -5) for v in changes]),
            "limitRate": average([100 * r["limitUp"] for r in valid])}


def entry_outcomes(db, day, symbols):
    bars = db.execute("""SELECT symbol,close,previous,open,low,upper FROM market_daily_quotes
        WHERE day=? AND symbol IN (SELECT value FROM json_each(?)) AND close>0 AND previous>0 AND amount>0""",
        (day,json.dumps(symbols))).fetchall()
    old = {}
    if any(not all(row[3:]) for row in bars):
        raw, = db.execute("SELECT payload FROM session WHERE day=?", (day,)).fetchone()
        archive = decode_archive(db,raw)
        market, observed = archive.get("marketQuotes",{}), archive.get("observationQuotes",{})
        for symbol in symbols:
            old[symbol] = {k:finite(observed.get(symbol,{}).get(k)) or finite(market.get(symbol,{}).get(k))
                           for k in ("open","low","upper")}
    result = {}
    for symbol,close,prev,opened,low,upper in bars:
        fallback = old.get(symbol,{})
        opened,low,upper = (v or fallback.get(k) for v,k in zip((opened,low,upper),("open","low","upper")))
        if not opened or opened<=0:
            continue
        locked = None
        if upper and upper>0 and opened!=upper:
            locked = False
        elif low and 0<low<=opened:
            if upper and upper>0:
                locked = opened==low==upper
            elif low<opened:
                locked = False
        result[symbol] = {"openPremium":round((opened/prev-1)*100,6),"unbuyable":locked,
                          "tradableReturn":round((close/opened-1)*100,6) if locked is False else None}
    return result


def horizon(days, returns, benchmarks, symbols, n):
    dates = days[:n]
    result = {"return": None, "excess": None, "covered": 0, "remaining": n - len(dates)}
    if len(dates) < n:
        return result
    paths = [prod(returns[d][s] for d in dates) for s in symbols if all(s in returns.get(d, {}) for d in dates)]
    result["covered"] = len(paths)
    if not paths or len(paths)*5 < len(symbols)*4 or any(d not in benchmarks for d in dates):
        return result
    basket, market = mean(paths), prod(benchmarks[d] for d in dates)
    return dict(result, **{"return": round((basket-1)*100, 4), "excess": round((basket-market)*100, 4)})


def strategy_replay(db, days=20):
    archived = db.execute("""SELECT day,json_extract(payload,'$.previousDate'),json_extract(payload,'$.stocks')
        FROM session ORDER BY day DESC LIMIT ?""", (days,)).fetchall()
    evaluations, signals = [], []
    roles = defaultdict(list)
    if archived:
        start, end = archived[-1][0], archived[0][0]
        returns = defaultdict(dict)
        for day, symbol, close, previous in db.execute("""SELECT day,symbol,close,previous FROM market_daily_quotes
                WHERE day BETWEEN ? AND ? AND close>0 AND previous>0 AND amount>0""", (start,end)):
            returns[day][symbol] = close / previous
        benchmarks = {d: median(batch.values()) for d,batch in returns.items()}
        trade_days = sorted(set(returns) | {d for d,_,_ in archived}
                            | {prev for _,prev,_ in archived if prev and start<=prev<=end}
                            | {d for d, in db.execute("SELECT target_day FROM observation_pool WHERE target_day BETWEEN ? AND ?",(start,end))})
        sessions = {d for d,_,_ in archived}
        benchmarks = {d:ratio for d,ratio in benchmarks.items() if d in sessions}
        for day, _, raw in archived:
            if day not in benchmarks:
                continue
            pool = read_pool(db, (), target=day, adjusted=True)
            if pool is None:
                continue
            limits = {s["symbol"] for s in json.loads(raw or "[]")}
            entries = entry_outcomes(db,day,[s["symbol"] for s in pool["stocks"]])
            details = []
            base = benchmarks[day]
            for stock in pool["stocks"]:
                symbol = stock["symbol"]
                value = returns[day].get(symbol)
                row = {"symbol":symbol,"name":stock.get("name") or symbol,"role":stock.get("primaryRole") or "手动自选",
                       "change":round((value-1)*100, 6) if value else None,
                       "excess":round((value-base)*100, 6) if value else None,"limitUp":symbol in limits if value else None}
                row.update(entries.get(symbol, {"openPremium":None,"tradableReturn":None,"unbuyable":None}))
                details.append(row)
                roles[row["role"]].append(row)
            if len(evaluations)<5:
                evaluations.append({"day":day,"marketMedian":round((base-1)*100,4),"stocks":details,**summary(details)})

        # Seed each cluster with its last recorded state before the reporting window.
        previous = {k:bool(c or s=="承接确认") for k,_,c,s in db.execute("""SELECT group_key,MAX(day),
            json_extract(payload,'$.confirmed'),json_extract(payload,'$.state') FROM rotation_day WHERE day<? GROUP BY group_key""",(start,))}
        for day,key,raw in db.execute("SELECT day,group_key,payload FROM rotation_day WHERE day BETWEEN ? AND ? ORDER BY day,group_key",(start,end)):
            group = json.loads(raw)
            confirmed = group.get("state") == "承接确认"
            prior = previous.get(key,False)
            previous[key] = confirmed or bool(group.get("confirmed"))
            if not confirmed or prior or day not in sessions:
                continue
            members = {m["symbol"]: m.get("name") or m["symbol"] for m in group.get("members",[]) if m.get("symbol")}
            later = [d for d in trade_days if d>day]
            signals.append({"day":day,"key":key,"name":group.get("name",key),"members":[{"symbol":s,"name":v} for s,v in members.items()],
                            "horizons":{str(n):horizon(later,returns,benchmarks,members,n) for n in HORIZONS}})
    overview = {}
    for n in HORIZONS:
        excess = [s["horizons"][str(n)]["excess"] for s in signals if s["horizons"][str(n)]["excess"] is not None]
        overview[str(n)] = {"samples":len(excess),"excess":average(excess),"winRate":average([100*(e>0) for e in excess])}
    return {"days":len(archived),"through":archived[0][0] if archived else None,
            "roles":[{"role":r,**summary(roles[r])} for r in dict.fromkeys([*ROLES,*roles])],
            "daily":evaluations,"signals":sorted(signals,key=lambda s:s["day"],reverse=True),"horizons":overview}
