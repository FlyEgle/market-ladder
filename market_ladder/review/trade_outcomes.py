"""Local sale timing ledger, settled against actual archived trading sessions."""
import datetime as dt
import math
from statistics import mean

from market_ladder.core.settings import security_code
from market_ladder.review.ledger_history import LedgerMarket, ledger_config


def _day(value, now):
    try:
        day = dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("卖出日须为 YYYY-MM-DD") from None
    today = now.date() if isinstance(now, dt.datetime) else now
    if value != day.isoformat() or day > today:
        raise ValueError("卖出日格式不正确或晚于今日")
    return day.isoformat()


def _price(value):
    if value is None:
        return None
    if type(value) not in (int, float) or value <= 0:
        raise ValueError("卖出价须为有限正数，未填写可留空")
    try:
        value = float(value)
    except OverflowError:
        raise ValueError("卖出价超出范围") from None
    if not math.isfinite(value):
        raise ValueError("卖出价须为有限正数")
    return value


def _archived_name(db, symbol, day):
    name = db.execute("""SELECT COALESCE(json_extract(payload,?),json_extract(payload,?))
        FROM session WHERE day<=? ORDER BY day DESC LIMIT 1""",
        (f"$.marketQuotes.{symbol}.name", f"$.observationQuotes.{symbol}.name", day)).fetchone()
    return name[0] if name and name[0] else symbol[2:]


def record(db, body, now, *, name=None):
    """Participate in caller's transaction. Return whether this intent added a sale."""
    code = security_code(body.get("code"))
    symbol = ("sh" if code.startswith("6") else "sz") + code
    day = _day(body.get("day"), now)
    price = _price(body.get("exit_price"))
    reason = body.get("exit_reason")
    if reason is not None and not isinstance(reason, str):
        raise ValueError("卖出理由须为文本")
    reason = (reason or "").strip()
    request_id = body.get("request_id")
    if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
        raise ValueError("无效的记录请求标识")
    if LedgerMarket(db, now).known_day(day) is False:
        raise ValueError("卖出日为非交易日，请填写实际卖出日期")
    facts = (day, symbol, price, reason)
    result = db.execute("""INSERT INTO trade_outcomes
        (day,symbol,exit_price,exit_reason,name,created_at,request_id) VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(request_id) DO NOTHING""",
        (*facts, name or _archived_name(db, symbol, day), now.isoformat(), request_id))
    if result.rowcount:
        return True
    prior = db.execute("SELECT day,symbol,exit_price,exit_reason FROM trade_outcomes WHERE request_id=?",
                       (request_id,)).fetchone()
    if tuple(prior) != facts:
        raise ValueError("这次请求已登记为另一条卖出记录，请重新提交")
    return False


def save(db, body, now):
    with db:
        record(db, body, now)


def remove(db, record_id):
    with db:
        db.execute("DELETE FROM trade_outcomes WHERE id=?", (record_id,))


def assessment(market, symbol, day, horizon, close, reference, band):
    status, dates = market.path(day, horizon)
    end = dates[-1] if len(dates) == horizon else None
    if status != "ready" or reference is None or close is None:
        return {"day": end, "status": status if status != "ready" else "unknown", "returnPct": None}
    factor = market.stock_factor(symbol, dates)
    if factor is None:
        return {"day": end, "status": "unknown", "returnPct": None}
    # From an intraday fill to that day's close, then chain each actual later
    # close / exchange reference close. Comparing absolute prices would break on ex-dates.
    change = (close / reference * factor - 1) * 100
    if not math.isfinite(change):
        return {"day": end, "status": "unknown", "returnPct": None}
    change = round(change, 8)
    if change != 0 and change <= -band:
        verdict = "avoided"
    elif change != 0 and change >= band:
        verdict = "opportunity"
    else:
        verdict = "neutral"
    return {"day": end, "status": verdict, "returnPct": change}


def _summary(results):
    counts = {s: 0 for s in ("avoided", "opportunity", "neutral", "unknown", "pending")}
    returns = []
    for result in results:
        counts[result["status"]] += 1
        if result["returnPct"] is not None:
            returns.append(result["returnPct"])
    n = len(returns)
    return {**counts, "n": n, "avoidRate": 100 * counts["avoided"] / n if n else None,
            "meanReturn": mean(returns) if n else None}


def report(db, now):
    policy = ledger_config()
    horizons, band = policy["horizons"], policy["saleBandPct"]
    market = LedgerMarket(db, now)
    rows = []
    for record_id, day, symbol, name, price, reason in db.execute("""SELECT id,day,symbol,name,exit_price,exit_reason
            FROM trade_outcomes ORDER BY day DESC,id DESC"""):
        close = market.stock_close(symbol, day)
        reference = close if price is None else price
        results = {str(n): assessment(market, symbol, day, n, close, reference, band) for n in horizons}
        rows.append({"id": record_id, "day": day, "symbol": symbol, "code": symbol[2:], "name": name,
                     "exitPrice": price, "referencePrice": reference, "exitReason": reason, "results": results,
                     "basis": "day_close" if price is None else "exit_price"})
    return {"horizons": horizons, "minSamples": policy["minSamples"], "neutralBandPct": band, "rows": rows,
            "summary": {str(n): _summary(row["results"][str(n)] for row in rows) for n in horizons}}
