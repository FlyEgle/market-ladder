"""Daily market activity and same-source, point-in-time attention samples."""
import datetime as dt
import re
from statistics import median

import requests

from market_ladder.feeds.market import SHANGHAI, api_rows
from market_ladder.review.rotation_history import finite as number, quote_rows

HOT_SOURCE = "同花顺日榜 · 收盘采样"
OUTSIDE_WINDOW = "非收盘采样窗，未计入跨日分位"
HOT_URL = "https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock"


def percentile(values):
    return sum(v <= values[-1] for v in values)/len(values)


def fetch_amounts(bs, start, day):
    markets = []
    for index in ("sh.000001","sz.399001"):
        rows = api_rows(bs.query_history_k_data_plus(index,"date,amount",start_date=start,end_date=day,
                                                     frequency="d",adjustflag="3"))
        markets.append({r["date"]:n for r in rows if start <= r["date"] <= day and (n:=number(r["amount"])) and n>0})
    sh,sz = markets
    return {d:sh[d]+sz[d] for d in sh.keys() & sz.keys()}


def cache_amounts(db, bs, day, quotes):
    today = list(quote_rows(day,quotes))
    cash_today = sum(row[4] for row in today)
    turns = [row[5] for row in today if row[5] is not None]
    count = db.execute("SELECT count(*) FROM market_attention WHERE day<? AND market_amount>0",(day,)).fetchone()[0]
    data = {}
    error = None
    if count<249:
        start = (dt.date.fromisoformat(day)-dt.timedelta(days=405)).isoformat()
        try:
            data = {d: amount for d, amount in fetch_amounts(bs,start,day).items() if d < day}
            if not data:
                error = ValueError("指数历史成交额缺少可比交易日")
        except (RuntimeError,OSError,ValueError) as exc:
            error = exc
    now = dt.datetime.now(SHANGHAI).isoformat(timespec="seconds")
    with db:
        db.executemany("""INSERT INTO market_attention(day,market_amount,updated_at) VALUES(?,?,?)
            ON CONFLICT(day) DO UPDATE SET market_amount=excluded.market_amount WHERE market_attention.market_amount IS NULL""",
                       ((d,cash,now) for d,cash in data.items()))
        if today:
            db.execute("""INSERT INTO market_attention(day,market_amount,median_turnover,updated_at) VALUES(?,?,?,?)
                ON CONFLICT(day) DO UPDATE SET market_amount=excluded.market_amount,median_turnover=excluded.median_turnover,
                updated_at=excluded.updated_at""",(day,cash_today,median(turns) if turns else None,now))
        series = db.execute("SELECT day,market_amount FROM market_attention WHERE market_amount>0 ORDER BY day").fetchall()
        changes = []
        window = []
        for d,cash in series:
            window.append(cash)
            if d>day or (d<day and d not in data):
                continue
            sample = window[-250:]
            changes.append((percentile(sample[-60:]) if len(sample)>=60 else None,
                            percentile(sample) if len(sample)==250 else None,cash/max(sample) if len(sample)==250 else None,d))
        db.executemany("UPDATE market_attention SET amount_pct60=?,amount_pct250=?,amount_peak_ratio=? WHERE day=?",changes)
    if error:
        raise error


def top_heat(rows):
    top = {}
    for row in rows:
        rank = number(row.get("order"))
        if rank not in range(1,21):
            continue
        value = number(row.get("rate"))
        code = str(row.get("code",""))
        if value is None or value <= 0 or rank in top or not re.fullmatch(r"\d{6}",code):
            raise ValueError("缺少可比的绝对热度")
        top[rank] = (code,value)
    if len({c for c,_ in top.values()}) != 20:
        raise ValueError("Top20 绝对热度覆盖不足")
    values = [v for _,v in top.values()]
    return sum(values),median(values)


def fetch_heat():
    response = requests.get(HOT_URL,params={"stock_type":"a","type":"day","list_type":"normal"},
                            headers={"Referer":"https://www.10jqka.com.cn/","User-Agent":"Mozilla/5.0"},timeout=(2,4))
    response.raise_for_status()
    result = response.json()
    if result.get("status_code") != 0:
        raise ValueError("同花顺日榜不可用")
    return top_heat(result["data"]["stock_list"])


def in_close_window(stamp, day):
    return (stamp.date().isoformat() == day
            and dt.time(15) <= stamp.time() <= dt.time(15, 35))


def comparable(row):
    if row.get("hot_source") != HOT_SOURCE or not row.get("hot_top20_sum"):
        return False
    try:
        stamp = dt.datetime.fromisoformat(row["hot_captured_at"])
        return stamp.tzinfo is not None and in_close_window(stamp.astimezone(SHANGHAI), row["day"])
    except (ValueError, TypeError, KeyError):
        return False


def previous_session(db, day):
    prior = db.execute("SELECT json_extract(payload,'$.previousDate') FROM session WHERE day=?", (day,)).fetchone()
    if prior and prior[0]:
        return prior[0]
    if db.execute("SELECT 1 FROM sprite_sessions WHERE day=?", (day,)).fetchone():
        return db.execute("SELECT MAX(day) FROM sprite_sessions WHERE day<?", (day,)).fetchone()[0]
    # With no calendar, only compare an adjacent weekday. Never bridge a missing weekday.
    date = dt.date.fromisoformat(day) - dt.timedelta(days=1)
    while date.weekday() >= 5:
        date -= dt.timedelta(days=1)
    return date.isoformat()


def attention_view(db, day, previous_day=None):
    cursor = db.execute("""SELECT day,market_amount,median_turnover,amount_pct60,amount_pct250,amount_peak_ratio,
        hot_top20_sum,hot_top20_median,hot_source,hot_captured_at,wechat_index,douyin_index,note FROM market_attention
        WHERE day<=? ORDER BY day""",(day,))
    fields = [c[0] for c in cursor.description]
    rows = {r[0]: dict(zip(fields,r)) for r in cursor}
    today = rows.get(day, {})
    prior = rows.get(previous_day or previous_session(db, day), {})
    heat = [r["hot_top20_sum"] for r in rows.values() if comparable(r)]
    valid = comparable(today)
    weeks = {}
    for r in rows.values():
        if r["wechat_index"] is not None:
            weeks[dt.date.fromisoformat(r["day"]).isocalendar()[:2]] = r
    weekly = list(weeks.values())
    amount, peak = today.get("amount_pct250"), today.get("amount_peak_ratio")
    hot_pct = percentile(heat[-250:]) if valid and len(heat)>=20 else None
    wx_pct = percentile([r["wechat_index"] for r in weekly[-52:]]) if len(weekly)>=8 else None
    low = amount is not None and amount<.15 and peak is not None and peak<.35
    cash_now, cash_before = today.get("market_amount"), prior.get("market_amount")
    cash_rises = bool(cash_now and cash_before and cash_now > cash_before)
    prior_heat = prior["hot_top20_sum"] if comparable(prior) else None
    volume = ("地量" if low else "低分位" if amount < .30 else "高分位" if amount > .85 else "常规分位") if amount is not None else None
    status = "沉淀中"
    if amount is not None and not valid:
        status = "成交额" + volume
    elif hot_pct is not None and amount is not None:
        if amount<.30 and hot_pct<=.25 and (cash_rises or (prior_heat is not None and heat[-1]>prior_heat)):
            status = "冰点试错"
        elif low:
            status = "地量磨底"
        elif .30<=hot_pct<=.70 and prior_heat is not None and heat[-1]<prior_heat and heat[-1]<=.8*max(heat[-10:]):
            status = "退潮初段"
        elif amount>.85 and hot_pct>.85:
            status = "情绪过热"
        else:
            status = "常规震荡"
    note = ""
    if not valid:
        source = today.get("hot_source") or ""
        note = "今日热度暂缺"
        if source == OUTSIDE_WINDOW:
            note += " · " + OUTSIDE_WINDOW
        elif "小时热股榜" in source:
            note += " · 旧小时榜未计入跨日分位"
    recent = [{k:r[k] for k in ("day","wechat_index","douyin_index","note")} for r in reversed(weekly[-6:])]
    return {**today,"hot_top20_sum":today.get("hot_top20_sum") if valid else None,
            "hot_top20_median":today.get("hot_top20_median") if valid else None,
            "day":day,"status":status,"hotDays":len(heat),"heatNote":note,"wechatWeeks":len(weekly),
            "wechatConfirmation":status=="冰点试错" and wx_pct is not None and wx_pct<=.25,
            "hotPct":hot_pct,"wechatPct":wx_pct,"latestWechat":weekly[-1]["wechat_index"] if weekly else None,
            "wechatDay":weekly[-1]["day"] if weekly else None,"recentWechat":recent,"amountSignal":volume}


def sample_close_heat(db, day, *, clock=None):
    clock = clock or (lambda: dt.datetime.now(SHANGHAI))
    now = clock()
    if day!=now.date().isoformat() or now.time()<dt.time(15):
        return
    columns = ("day","hot_source","hot_top20_sum","hot_captured_at")
    prior = db.execute("SELECT day,hot_source,hot_top20_sum,hot_captured_at FROM market_attention WHERE day=?", (day,)).fetchone()
    if prior and comparable(dict(zip(columns,prior))):
        return
    source, total, middle, captured = OUTSIDE_WINDOW, None, None, None
    if in_close_window(now, day):
        try:
            total,middle = fetch_heat()
            now = clock()
            if in_close_window(now, day):
                source, captured = HOT_SOURCE, now.isoformat(timespec="seconds")
            else:
                total, middle = None, None
        except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError) as error:
            source = f"今日热度暂缺（{type(error).__name__}）"
    with db:
        # A failed or late refresh must never overwrite a successful snapshot or a raw legacy sample.
        db.execute("""INSERT INTO market_attention(day,hot_source,hot_top20_sum,hot_top20_median,hot_captured_at)
            VALUES(?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET hot_source=excluded.hot_source,
            hot_top20_sum=excluded.hot_top20_sum,hot_top20_median=excluded.hot_top20_median,
            hot_captured_at=excluded.hot_captured_at WHERE market_attention.hot_captured_at IS NULL
            AND (market_attention.hot_top20_sum IS NULL OR excluded.hot_captured_at IS NOT NULL)""",
                   (day,source,total,middle,captured))


def collect_attention(db, session, bs):
    day = session["date"]
    try:
        cache_amounts(db,bs,day,session.get("marketQuotes",{}))
    except (RuntimeError,OSError,ValueError) as error:
        session["issues"].append({"label":f"注意力温度计指数成交额待补（{type(error).__name__}）","count":None})
    return attention_view(db, day, session.get("previousDate"))


def manual_entry(db, body):
    now = dt.datetime.now(SHANGHAI)
    with db:
        db.execute("BEGIN IMMEDIATE")
        valid_days = """SELECT day FROM session UNION SELECT day FROM market_attention WHERE market_amount>0"""
        day = body.get("day") or db.execute(f"SELECT MAX(day) FROM ({valid_days}) WHERE day<=?",(now.date().isoformat(),)).fetchone()[0]
        if not isinstance(day,str) or day>now.date().isoformat() or not db.execute(
                f"SELECT 1 FROM ({valid_days}) WHERE day=?",(day,)).fetchone():
            raise ValueError("请选择已有行情的交易日")
        values = {}
        for key in ("wechat_index","douyin_index"):
            if key not in body:
                continue
            raw = body.get(key)
            if raw is None:
                values[key] = None
                continue
            n = number(raw)
            if isinstance(raw,bool) or n is None or n<0:
                raise ValueError("指数必须为非负有限数值")
            values[key] = n
        if "note" in body:
            if not isinstance(body["note"],str) or len(body["note"])>240:
                raise ValueError("备注最多 240 字")
            values["note"] = body["note"].strip()
        if not values:
            raise ValueError("请填写至少一项指数或备注")
        values["updated_at"] = now.isoformat(timespec="seconds")
        fields = ",".join(values)
        updates = ",".join(f"{k}=excluded.{k}" for k in values)
        marks = ",".join("?" for _ in values)
        db.execute(f"INSERT INTO market_attention(day,{fields}) VALUES(?,{marks}) ON CONFLICT(day) DO UPDATE SET {updates}",(day,*values.values()))
    return attention_view(db,day)
