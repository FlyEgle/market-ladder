"""Persistent personal risk subscriptions, separate from dated strategy pools."""
import datetime as dt
import sys

from market_ladder.core.settings import security_code
from market_ladder.catalyst.manual import trading_day
from market_ladder.feeds.market import fetch_quotes

LIMIT = 12
ROLE = "持仓风控"


def optional_price(value):
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 < value <= sys.float_info.max:
        raise ValueError("成本价和止损价须为有限正数，未设置可留空")
    return float(value)


def rows(db, through):
    result = []
    for symbol,code,name,cost,stop,note,created,day,price in db.execute("""
        SELECT h.*,q.day,q.close FROM holdings h LEFT JOIN market_daily_quotes q
        ON q.symbol=h.symbol AND q.day=(SELECT MAX(d.day) FROM market_daily_quotes d
          WHERE d.symbol=h.symbol AND d.day<=? AND d.close>0)
        ORDER BY h.created_at,h.code""", (through,)):
        result.append(dict(symbol=symbol,code=code,name=name,cost=cost,stopLoss=stop,note=note,
                           createdAt=created,quoteDay=day,lastClose=price))
    return result


def change(db, body, now):
    code = security_code(body.get("code"))
    symbol = ("sh" if code.startswith("6") else "sz") + code
    action = body.get("action")
    if action == "remove":
        price, reason = body.get("exit_price"), body.get("exit_reason")
        if price is None and (reason is None or isinstance(reason, str) and not reason.strip()):
            with db:
                db.execute("DELETE FROM holdings WHERE symbol=?", (symbol,))
            return
        from market_ladder.review import trade_outcomes
        with db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            held = db.execute("SELECT name FROM holdings WHERE symbol=?", (symbol,)).fetchone()
            if held:
                sale = dict(body, day=body.get("exit_day", now.date().isoformat()))
                if trade_outcomes.record(db, sale, now, name=held[0]):
                    db.execute("DELETE FROM holdings WHERE symbol=?", (symbol,))
        return
    if action != "save":
        raise ValueError("请选择保存或移除持仓")
    cost, stop = (optional_price(body.get(key)) for key in ("cost","stop_loss"))
    note = body.get("note", "")
    if note is None:
        note = ""
    if not isinstance(note,str) or len(note)>240:
        raise ValueError("备注最多 240 字")
    price_path = f"$.marketQuotes.{symbol}.name"
    other_path = f"$.observationQuotes.{symbol}.name"
    row = db.execute("""SELECT COALESCE(json_extract(payload,?),json_extract(payload,?))
        FROM session WHERE day<=? ORDER BY day DESC LIMIT 1""",(price_path,other_path,now.date().isoformat())).fetchone()
    name = row and row[0]
    if not name:
        saved = db.execute("SELECT name FROM holdings WHERE symbol=?", (symbol,)).fetchone()
        name = saved and saved[0]
    if not name:
        name = fetch_quotes([symbol]).get(symbol,{}).get("name")
    if not name:
        raise ValueError("归档与行情均未查到该证券，请核对代码")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if (not db.execute("SELECT 1 FROM holdings WHERE symbol=?", (symbol,)).fetchone()
                and db.execute("SELECT count(*) FROM holdings").fetchone()[0] >= LIMIT):
            raise ValueError("持仓风控最多 12 只，请先移除已清仓股票")
        db.execute("""INSERT INTO holdings(symbol,code,name,cost,stop_loss,note,created_at) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(symbol) DO UPDATE SET name=excluded.name,cost=excluded.cost,
            stop_loss=excluded.stop_loss,note=excluded.note""",
            (symbol,code,name,cost,stop,note.strip(),now.isoformat(timespec="seconds")))


def merge(db, pool, day):
    prior = (day-dt.timedelta(days=1)).isoformat()
    positions = [h for h in rows(db, prior) if h["createdAt"][:10] <= day.isoformat()]
    if not positions or (not pool and (day.weekday()>=5 or trading_day(db,day.isoformat()) is False)):
        return pool
    result = dict(pool or {"sourceDate":prior,"targetDate":day.isoformat(),"sectors":[],"issues":[],"stocks":[]})
    stocks = {s["symbol"]:s for s in result["stocks"]}
    for row in positions:
        symbol = row["symbol"]
        base = stocks.get(symbol) or dict(symbol=symbol,code=row["code"],name=row["name"],close=row["lastClose"],
                                          primaryRole=ROLE,tags=[{"sector":"holdings","role":ROLE}],holdingOnly=True)
        stocks[symbol] = dict(base, holding=True, cost=row["cost"],stopLoss=row["stopLoss"])
    result["stocks"] = list(stocks.values())
    return result
