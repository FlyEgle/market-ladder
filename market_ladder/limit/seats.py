"""Day-scoped radar subscriptions, independent of the regular watch pool."""
from decimal import Decimal
import json
import time

from market_ladder.feeds.market import decimal, limit_price, market_board, price_tick
from market_ladder.watch.adjustments import read_pool

CAPACITY = 8
ROLE = "盘中涨停临时席位"


def seats(db,day,excluded):
    rows = db.execute("""SELECT s.symbol,s.payload,json_extract(f.payload,'$.held'),
        json_extract(f.payload,'$.unseal_time'),json_extract(f.payload,'$.failureAt'),
        json_extract(f.payload,'$.riskBlocked') FROM limit_radar_seat s
        LEFT JOIN intraday_floor f USING(day,symbol) WHERE s.day=? ORDER BY s.symbol""", (day,))
    result = []
    for symbol, raw, held, since, failure, blocked in rows:
        if symbol[2:] in excluded:
            continue
        stock = json.loads(raw)
        if stock.get("radarFloor"):
            stock.update(floorHeld=bool(held), floorSince=since, floorFailureAt=failure, riskBlocked=bool(blocked))
        result.append(stock)
    return result


def extend_pool(db,pool,day,excluded):
    extra = seats(db,day,excluded)
    if not extra:
        return pool
    pool = dict(pool or {"sourceDate":day,"targetDate":day,"sectors":[],"stocks":[],"issues":[]})
    regular = {r["symbol"]: r for r in pool["stocks"]}
    for row in extra:
        symbol = row["symbol"]
        if symbol in regular and row.get("radarFloor"):
            # Select the right-side policy without duplicating or removing the underlying position.
            fields = ("radarFloor","floorHeld","floorJoined","floorSince","floorFailureAt","riskBlocked")
            regular[symbol] = {**regular[symbol], **{key:row.get(key) for key in fields}}
        elif symbol not in regular and not row.get("riskBlocked"):
            regular[symbol] = row
    groups = {g["key"]:dict(g,codes=list(g["codes"])) for g in pool.get("sectors",())}
    for row in extra:
        key = row.get("clusterKey")
        if key and row["symbol"] in regular and not row.get("riskBlocked"):
            group = groups.setdefault(key,dict(key=key,name=row["clusterName"],kind="cluster",count=0,codes=[]))
            if row["symbol"] not in group["codes"]:
                group["codes"].append(row["symbol"])
    pool["sectors"] = list(groups.values())
    pool["stocks"] = list(regular.values())
    return pool


def rotation_member(db,day,symbol,key):
    saved = db.execute("SELECT payload FROM limit_radar_day WHERE day=?",(day,)).fetchone()
    frame = json.loads(saved[0]) if saved else {}
    if not 0 <= time.time()-frame.get("updated",0) <= 60:
        raise ValueError("实时轮动快照已过期，请等待下一帧")
    for group in frame.get("liveSectors",()):
        if group["key"] == key:
            for member in group["members"]:
                if member["symbol"] == symbol:
                    return member,group["name"]
    raise ValueError("该股已不在实时走强篮子中")


def adjust(db,day,symbol,action,excluded,*,group_key=None):
    if not isinstance(symbol,str) or not market_board(symbol) or symbol[2:] in excluded:
        raise ValueError("该股票不在可监控范围")
    if action not in ("add","remove"):
        raise ValueError("未知临时席位操作")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if action=="remove":
            db.execute("DELETE FROM limit_radar_seat WHERE day=? AND symbol=?",(day,symbol))
            return {"message":"已移出临时席位"}
        found_floor = db.execute("SELECT payload FROM intraday_floor WHERE day=? AND symbol=?", (day,symbol)).fetchone()
        floor = json.loads(found_floor[0]) if found_floor else {}
        if floor.get("riskBlocked"):
            raise ValueError("已命中基本面排雷，无法加入临时席位")
        regular = read_pool(db,excluded,target=day)
        if not floor.get("visible") and any(r["symbol"]==symbol for r in (regular or {}).get("stocks",())):
            return {"message":"已在原观察池，保留原监控规则"}
        current = seats(db,day,set())
        if any(r["symbol"]==symbol for r in current):
            return {"message":"已在临时席位"}
        if len(current)>=CAPACITY:
            raise ValueError("8 个盘中涨停临时席位已满，请先移出一只")
        found = db.execute("SELECT payload FROM intraday_limit WHERE day=? AND symbol=?",(day,symbol)).fetchone()
        is_floor = bool(floor.get("visible"))
        rotation_row, group_name = rotation_member(db,day,symbol,group_key) if group_key else (None,None)
        if not found and not is_floor and not rotation_row:
            raise ValueError("该股尚无当日触板实录")
        row = floor if is_floor else rotation_row or json.loads(found[0])
        ref = decimal(row.get("previous"))
        if not ref:
            last,change=decimal(row.get("close")),decimal(row.get("change"))
            if last and change is not None and change>-100:
                ref=price_tick(last/(1+change/Decimal(100)))
        if not ref or ref<=0:
            raise ValueError("等待有效前收盘价后可加入")
        role = "跌停撬板临时席位" if is_floor else ROLE
        tags=[{"role":role,"sector":("concept:"+c)} for c in row.get("concepts",())] or [{"role":role,"sector":"临时席位"}]
        stock={"symbol":symbol,"code":symbol[2:],"name":row["name"],"close":float(ref),
               "upper":float(limit_price(ref,symbol)),"market":market_board(symbol),"primaryRole":role,
               "streak":max(0,row.get("board_level", 1)-1),"radarTemporary":True,"tags":tags,
               "amount":None,"pinned":True}
        if group_key:
            stock.update(clusterKey="cluster:"+group_key, clusterName=group_name)
            stock["tags"].append({"sector":stock["clusterKey"],"role":role})
        if is_floor:
            stock.update(radarFloor=True, floorJoined=time.time())
        db.execute("INSERT INTO limit_radar_seat VALUES(?,?,?)",(day,symbol,json.dumps(stock,ensure_ascii=False)))
        return {"message":f"已加入{role}","count":len(current)+1}
