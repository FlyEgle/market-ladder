"""Private, dated predictions and reproducible settlement against local close archives."""
from datetime import date
from hashlib import sha256
import json
import math

from market_ladder.core.settings import security_code
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.review.ledger_history import LedgerMarket, ledger_config
from market_ladder.review.pulse import INDEX

AUTHORS = ("user", "ai")
SCOPES = ("market", "sector", "stock")
DIRECTIONS = {"up", "down", "flat"}
CONFIDENCES = {"high", "medium", "low"}
FIELDS = ("id", "day", "author", "scope", "target", "direction", "confidence", "timeframe_days",
          "band_pct", "criteria", "reasoning", "created_at", "result")


def text(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} 应为文本")
    return value.strip()


def choice(value, choices, label):
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"{label}无效")
    return value


def timeframe(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or value <= 0:
        raise ValueError("观察交易日数须为正整数")
    return value


def numeric(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def sector_catalog(db, day):
    """Get archived names and keys without mixing constituents from different days."""
    rows = db.execute("""SELECT group_key,json_extract(payload,'$.name') FROM rotation_day WHERE day=?1
        UNION ALL SELECT group_key,json_extract(payload,'$.name') FROM curated_rotation_day WHERE day=?1""", (day,))
    entries = {key: name or key for key, name in rows}
    return [{"key": k, "name": name} for k, name in sorted(entries.items(), key=lambda item:(item[1],item[0]))]


def target_key(db, day, scope, value, market_target):
    key = text(value, "目标")
    if scope == "market":
        if key and key != market_target:
            raise ValueError("大盘目标须使用工作台归档的指数")
        return market_target
    if scope == "sector":
        kind, sep, name = key.partition(":")
        if sep and kind in {"industry", "concept", "custom", "curated"} and name.strip():
            return key
        matches = [r["key"] for r in sector_catalog(db, day) if r["name"] == key]
        if len(matches) != 1:
            raise ValueError("请选择板块，或输入带分类前缀的完整轮动键")
        return matches[0]
    code = security_code(key[2:] if key.startswith(("sh","sz")) else key)
    symbol = ("sh" if code.startswith("6") else "sz") + code
    if key not in (code, symbol):
        raise ValueError("代码与交易所不一致")
    return symbol


def save(db, body, now):
    config = ledger_config()
    try:
        day = date.fromisoformat(body.get("day")).isoformat()
    except (ValueError, TypeError):
        raise ValueError("请填写合法判断交易日") from None
    if day != body["day"] or day > now.astimezone(SHANGHAI).date().isoformat():
        raise ValueError("判断日期须为当日或更早的交易日")
    if LedgerMarket(db, now).known_day(day) is False:
        raise ValueError("判断日期为非交易日")
    author = choice(body.get("author"), AUTHORS, "作者")
    scope = choice(body.get("scope"), SCOPES, "判断范围")
    target = target_key(db, day, scope, body.get("target",""), config["marketTarget"])
    direction = choice(body.get("direction"), DIRECTIONS, "方向")
    confidence = choice(body.get("confidence"), CONFIDENCES, "置信度")
    n = timeframe(body.get("timeframe_days"))
    band = numeric(body.get("band_pct", config["judgmentBandPct"]))
    if band is None or band < 0:
        raise ValueError("中性带须为有限的非负数")
    criteria = text(body.get("criteria",""), "验证标准")
    reasoning = text(body.get("reasoning",""), "推理说明")
    values = (day, author, scope, target, direction, confidence, str(n), band, criteria, reasoning)
    fingerprint = sha256(json.dumps(values,ensure_ascii=False).encode()).hexdigest()
    with db:
        db.execute("""INSERT INTO judgments(fingerprint,day,author,scope,target,direction,confidence,
                      timeframe_days,band_pct,criteria,reasoning,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(fingerprint) DO NOTHING""",
                   (fingerprint, *values, now.astimezone(SHANGHAI).isoformat(timespec="seconds")))
        return db.execute("SELECT id FROM judgments WHERE fingerprint=?", (fingerprint,)).fetchone()[0]


def remove(db, record_id):
    if type(record_id) is not int or record_id <= 0:
        raise ValueError("无效的判断记录编号")
    with db:
        db.execute("DELETE FROM judgments WHERE id=?", (record_id,))


class Prices:
    def __init__(self, db):
        self.db = db
        self.indices = {}
        self.sectors = {}

    def index_close(self, day):
        if day not in self.indices:
            row = self.db.execute("""SELECT json_extract(payload,'$.pulse.index.close'),
                json_extract(payload,'$.pulse.index.day[#-1]') FROM session WHERE day=?""", (day,)).fetchone()
            value = numeric(row[0]) if row else None
            candle = json.loads(row[1]) if row and row[1] else None
            if candle is not None:
                value = numeric(candle[4]) if isinstance(candle,list) and len(candle) > 4 and candle[0] == day else None
            self.indices[day] = value if value is not None and value > 0 else None
        return self.indices[day]

    def sector(self, key, day):
        if (key,day) not in self.sectors:
            table = "curated_rotation_day" if key.startswith("curated:") else "rotation_day"
            row = self.db.execute(f"""SELECT json_extract(payload,'$.ret'),json_extract(payload,'$.excess')
                FROM {table} WHERE day=? AND group_key=?""", (day,key)).fetchone()
            self.sectors[key,day] = tuple(map(numeric,row)) if row else None
        return self.sectors[key,day]

    def change(self, market, row, days):
        key, start = row["target"], row["day"]
        if row["scope"] == "stock":
            if market.stock_close(key, start) is None:
                return None
            factor = market.stock_factor(key,days)
            return (factor - 1) * 100 if factor is not None else None
        if row["scope"] == "market":
            if key != INDEX:
                return None
            closes = [self.index_close(d) for d in (start,*days)]
            return (closes[-1] / closes[0] - 1) * 100 if all(closes) else None
        # Rebalance at each archived close. Use the basket and benchmark paths,
        # not the sum or product of daily percentage-point spreads.
        if self.sector(key,start) is None:
            return None
        basket = benchmark = 1.0
        for day in days:
            pair = self.sector(key,day)
            if pair is None or None in pair:
                return None
            ret, excess = pair
            if min(ret, ret - excess) <= -100:
                return None
            basket *= 1 + ret / 100
            benchmark *= 1 + (ret - excess) / 100
        return (basket - benchmark) * 100


def evaluate(market, prices, row):
    status, days = market.path(row["day"], row["timeframe_days"])
    result = {"status":"unknown", "endDay":days[-1] if status == "ready" else None, "changePct":None, "reason":""}
    if status != "ready":
        pending = status == "pending"
        return {**result,"status":status, "reason":"观察期尚未结束" if pending else "交易日历不完整"}
    if row["criteria"]:
        return {**result, "reason":"自定义文字标准需人工核验"}
    measured = numeric(prices.change(market,row,days))
    if measured is None:
        return {**result, "reason":"基准日或观察期行情缺档"}
    # Compare the represented percentage at practical numerical precision;
    # round-off from compounding must not turn an equality into a breakout.
    change = round(measured, 10)
    band = row["band_pct"]
    actual = "up" if change > band else "down" if change < -band else "flat"
    if actual == row["direction"]:
        outcome = "hit"
    elif actual == "flat":
        outcome = "neutral"
    else:
        outcome = "miss"
    return {**result, "status":outcome, "changePct":change}


def settle(db, now):
    rows, updates = [], []
    records = db.execute(f"SELECT {','.join(FIELDS)} FROM judgments ORDER BY day DESC,id DESC").fetchall()
    if not records:
        return rows
    market, prices = LedgerMarket(db,now), Prices(db)
    for record in records:
        row = dict(zip(FIELDS,record))
        row["timeframe_days"] = int(row["timeframe_days"])
        row["backfilled"] = row["created_at"][:10] > row["day"]
        old = row["result"]
        row["result"] = evaluate(market,prices,row)
        row["rule"] = row["criteria"] or f'到期{"板块累计超额" if row["scope"]=="sector" else "累计涨跌幅"}，中性带 ±{row["band_pct"]:g}{" 个百分点" if row["scope"]=="sector" else "%"}'
        encoded = json.dumps(row["result"], ensure_ascii=False, separators=(",",":"), allow_nan=False)
        if old != encoded:
            updates.append((encoded,row["id"],old))
        rows.append(row)
    if updates:
        with db:
            db.executemany("UPDATE judgments SET result=? WHERE id=? AND result=?",updates)
    return rows


def summary(rows):
    counted = [row for row in rows if row["result"]["status"] in ("hit","miss","neutral")]
    same_day = [r for r in counted if not r["backfilled"]]
    hits = sum(r["result"]["status"] == "hit" for r in counted)
    return {"n":len(counted), "hit":hits, "miss":sum(r["result"]["status"] == "miss" for r in counted),
            "neutral":sum(r["result"]["status"] == "neutral" for r in counted),
            "hitRate":100 * hits / len(counted) if counted else None,
            "backfilledN":len(counted)-len(same_day), "sameDayN":len(same_day),
            "sameDayHitRate":100 * sum(r["result"]["status"] == "hit" for r in same_day) / len(same_day) if same_day else None}


def report(db, now):
    rows = settle(db,now)
    for row in rows:
        # JSON numbers beyond this boundary lose precision in the browser.
        if row["timeframe_days"] > (1 << 53) - 1:
            row["timeframe_days"] = str(row["timeframe_days"])
    config = ledger_config()
    today = now.astimezone(SHANGHAI).date().isoformat()
    day, = db.execute("SELECT max(day) FROM session WHERE day<=?", (today,)).fetchone()
    return {"rows":rows,"summary":{author:summary([r for r in rows if r["author"] == author]) for author in AUTHORS},
            "timeframes":config["judgmentTimeframes"],"bandPct":config["judgmentBandPct"],"minSamples":config["minSamples"],
            "asOf":day, "sectorTargets":sector_catalog(db,day) if day else [], "marketTarget":config["marketTarget"]}
