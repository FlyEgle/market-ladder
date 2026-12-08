"""Evaluate yesterday's baskets on the radar's existing quote cache."""
import datetime as dt
import json
import math
from collections import defaultdict
from statistics import median

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.review.rotation_history import top_share


def previous_baskets(db, day):
    return [json.loads(raw) for raw, in db.execute(
        "SELECT payload FROM rotation_day WHERE day=? ORDER BY group_key",(day,))]


def market_baselines(db, day):
    amounts = defaultdict(list)
    for symbol, amount in db.execute("""SELECT symbol,amount FROM market_daily_quotes WHERE day IN
        (SELECT DISTINCT day FROM market_daily_quotes WHERE day<=? ORDER BY day DESC LIMIT 20)
        AND amount>0""",(day,)):
        amounts[symbol].append(amount)
    return {symbol: median(values) for symbol, values in amounts.items()}


def progress(stamp):
    t = dt.datetime.fromtimestamp(stamp,SHANGHAI)
    minutes = t.hour*60+t.minute+t.second/60
    if 575<=minutes<=690:
        return (minutes-570)/240
    if 780<=minutes<897:
        return (minutes-780+120)/240
    return None


def live_sectors(radar, now):
    fraction = progress(now)
    if not radar.baskets or fraction is None:
        return []
    wall = dt.datetime.fromtimestamp(now,SHANGHAI)
    start = wall.replace(hour=9 if wall.hour<12 else 13,minute=30 if wall.hour<12 else 0,second=0,microsecond=0).timestamp()
    quotes = {s:q for s,q in radar.quotes.items() if s in radar.universe and max(start,now-180)<=q["received"]<=now
              and q.get("previous") and q.get("close") and q.get("amount",0)>0}
    if not quotes or len(quotes)*2<len(radar.universe):
        return []
    base = median(q["change"] for q in quotes.values())
    market_fractions = [q["amount"]/radar.market_medians[s] for s,q in quotes.items() if radar.market_medians.get(s)]
    if not market_fractions or len(market_fractions)*2<len(quotes):
        return []
    market_fraction = median(market_fractions)
    groups = []
    for basket in radar.baskets:
        members = []
        for m in basket["members"]:
            s = m["symbol"]
            q = quotes.get(s)
            # Same historical window for the member and market, ending at yesterday's close.
            typical = radar.market_medians.get(s)
            if not q or not typical or s in radar.floor_risks or radar.floor_meta.get(s,{}).get("archiveRisk"):
                continue
            ratio = q["amount"]/(fraction*typical)
            members.append(dict(symbol=s,name=radar.universe[s],change=q["change"],previous=q["previous"],
                                close=q["close"],amount=q["amount"],meanAmount20=m.get("meanAmount20"),medianAmount20=typical,volRatio=ratio,
                                aboveMA20=q["close"]>=m["ma20"] if m.get("ma20") else None))
        if len(basket["members"])<5 or len(members)*5<len(basket["members"])*4:
            continue
        returns = [m["change"] for m in members]
        ret = sum(returns)/len(returns)
        extra_amounts = [m["amount"] - market_fraction * m["medianAmount20"] for m in members]
        basket_fraction = sum(m["amount"] for m in members)/sum(m["medianAmount20"] for m in members)
        groups.append(dict(key=basket["key"],name=basket["name"],previousState=basket["state"],
                           ret=ret,excess=ret-base,upRatio=sum(c>0 for c in returns)/len(returns),
                           liveVolRatio=basket_fraction/fraction, liveRelVolRatio=basket_fraction/market_fraction,
                           topShare=top_share(returns, extra_amounts),members=members))
    ordered = sorted(groups,key=lambda r:(-r["excess"],-r["liveRelVolRatio"],r["key"]))
    return [r for r in ordered[:math.ceil(.15*len(ordered))] if r["excess"]>0 and r["upRatio"]>.5
            and r["liveRelVolRatio"]>=1.2 and r["topShare"] is not None and r["topShare"]<=.55][:10]
