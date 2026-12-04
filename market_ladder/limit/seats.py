"""Day-scoped radar subscriptions, independent of the regular watch pool."""
from decimal import Decimal
import json

from market_ladder.feeds.market import decimal, limit_price, market_board, price_tick
from market_ladder.watch.adjustments import read_pool

CAPACITY = 8
ROLE = "盘中涨停临时席位"


def seats(db,day,excluded):
    return [json.loads(raw) for symbol,raw in db.execute(
        "SELECT symbol,payload FROM limit_radar_seat WHERE day=? ORDER BY symbol",(day,)) if symbol[2:] not in excluded]


def extend_pool(db,pool,day,excluded):
    extra = seats(db,day,excluded)
    if not extra:
        return pool
    pool = dict(pool or {"sourceDate":day,"targetDate":day,"sectors":[],"stocks":[],"issues":[]})
    regular = {r["symbol"] for r in pool["stocks"]}
    pool["stocks"] = [*pool["stocks"],*(r for r in extra if r["symbol"] not in regular)]
    return pool


def adjust(db,day,symbol,action,excluded):
    if not isinstance(symbol,str) or not market_board(symbol) or symbol[2:] in excluded:
        raise ValueError("该股票不在可监控范围")
    if action not in ("add","remove"):
        raise ValueError("未知临时席位操作")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if action=="remove":
            db.execute("DELETE FROM limit_radar_seat WHERE day=? AND symbol=?",(day,symbol))
            return {"message":"已移出临时席位"}
        regular = read_pool(db,excluded,target=day)
        if any(r["symbol"]==symbol for r in (regular or {}).get("stocks",())):
            return {"message":"已在原观察池，保留原监控规则"}
        current = seats(db,day,set())
        if any(r["symbol"]==symbol for r in current):
            return {"message":"已在临时席位"}
        if len(current)>=CAPACITY:
            raise ValueError("8 个盘中涨停临时席位已满，请先移出一只")
        found = db.execute("SELECT payload FROM intraday_limit WHERE day=? AND symbol=?",(day,symbol)).fetchone()
        if not found:
            raise ValueError("该股尚无当日触板实录")
        row=json.loads(found[0])
        ref = decimal(row.get("previous"))
        if not ref:
            last,change=decimal(row.get("close")),decimal(row.get("change"))
            if last and change is not None and change>-100:
                ref=price_tick(last/(1+change/Decimal(100)))
        if not ref or ref<=0:
            raise ValueError("等待有效前收盘价后可加入")
        tags=[{"role":ROLE,"sector":("concept:"+c)} for c in row.get("concepts",())] or [{"role":ROLE,"sector":"临时席位"}]
        stock={"symbol":symbol,"code":symbol[2:],"name":row["name"],"close":float(ref),
               "upper":float(limit_price(ref,symbol)),"market":market_board(symbol),"primaryRole":ROLE,
               "streak":max(0,row["board_level"]-1),"radarTemporary":True,"tags":tags,
               "amount":None,"pinned":True}
        db.execute("INSERT INTO limit_radar_seat VALUES(?,?,?)",(day,symbol,json.dumps(stock,ensure_ascii=False)))
        return {"message":"已加入盘中涨停临时席位","count":len(current)+1}
