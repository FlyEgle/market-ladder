"""Point-in-time trading universe and previous-session context."""
import datetime as dt
import json
import re
from contextlib import suppress

from market_ladder.catalyst.manual import trading_day
from market_ladder.feeds.market import SHANGHAI, api_rows, bao_connection, market_board, number, risky_name
from market_ladder.watch.adjustments import read_pool
from market_ladder.review.universe import active, metadata, cached_rows, missing_boards, board_counts


def formal_floor_risks(db, asof):
    """Only issuer-linked official disclosures published and observed by this instant."""
    start = asof - dt.timedelta(days=15)
    rows = db.execute("""SELECT payload FROM catalyst_event WHERE source IN ('cninfo','sse','szse')
        AND julianday(published) BETWEEN julianday(?) AND julianday(?) AND julianday(seen)<=julianday(?)""",
                      (start.isoformat(), asof.isoformat(), asof.isoformat()))
    blocked = set()
    for raw, in rows:
        item = json.loads(raw)
        for clause in re.split(r"[，,。；;]", item.get("title") or ""):
            if not re.search(r"立案|退市风险|终止.{0,12}(?:重组|发行股份购买资产)|重组.{0,6}终止|重大诉讼|判赔", clause):
                continue
            if re.search(r"未被|未收到|未涉及|未触及|不予立案|调查终结|未予立案|不存在|不涉及|不构成|没有|无重大|撤销|解除", clause):
                continue
            blocked.update(item.get("stocks") or {})
            break
    return blocked


def floor_metadata(db, names, day, archive, watched=(), risks=()):
    heights = {}
    for raw, in db.execute("""SELECT json_extract(payload,'$.stocks') FROM session
            WHERE day<? ORDER BY day DESC LIMIT 10""", (day.isoformat(),)):
        for row in json.loads(raw or "[]"):
            symbol = row["symbol"]
            heights[symbol] = max(heights.get(symbol, 0), row.get("streak") or 0)
    cap = {row["symbol"] for row in archive.get("capacity", [])[:100]}
    amounts = archive.get("marketQuotes") or archive.get("observationQuotes", {})
    result = {}
    for symbol, name in names.items():
        amount = number(amounts.get(symbol, {}).get("amount"))
        labels = []
        if heights.get(symbol, 0) >= 2:
            labels.append(f"原{heights[symbol]}板")
        if symbol in cap:
            labels.append("容量Top100")
        if symbol[2:] in archive.get("lhb", {}) and amount and amount >= 300_000_000:
            labels.append("昨日龙虎榜")
        if symbol in watched:
            labels.append("观察池")
        archive_risk = risky_name(name) or bool(archive.get("risk", {}).get(symbol, {}).get("excluded"))
        result[symbol] = dict(labels=labels, prominent=bool(labels), previousAmount=amount,
                              archiveRisk=archive_risk, riskBlocked=archive_risk or symbol in risks)
    return result


def context(db, directory, day, excluded):
    directory.mkdir(parents=True, exist_ok=True)
    stamp = day.isoformat()
    cached = directory / f"radar-universe-{stamp}.json"
    if cached.exists():
        data = json.loads(cached.read_text(encoding="utf-8"))
    else:
        if trading_day(db,stamp) is False:
            return None
        data = download(db,directory,day)
        if data is None:
            return None
        if data["verified"]:
            temp = cached.with_suffix(".tmp")
            temp.write_text(json.dumps(data,ensure_ascii=False),encoding="utf-8")
            temp.replace(cached)
    archive = db.execute("SELECT payload FROM session WHERE day=?",(data["previousDay"],)).fetchone()
    archive = json.loads(archive[0]) if archive else {}
    names = {s:n for s,n in data["names"].items() if s[2:] not in excluded and not risky_name(n)}
    groups = [{**g,"fullSize":len(g["symbols"]),"symbols":[s for s in g["symbols"] if s in names]}
              for g in archive.get("membership",())]
    if not any(g["kind"]=="concept" for g in groups):
        from market_ladder.review.close_inputs import prior_concepts,read_concepts
        from market_ladder.review.sectors import build_groups
        with suppress(OSError,RuntimeError,ValueError):
            frame,_ = read_concepts(None,directory,None,day)
            if frame is None:
                frame,_ = prior_concepts(directory,day)
            groups.extend(build_groups({},frame,names))
    previous = {r["symbol"]:r["streak"] for r in archive.get("stocks",()) if r["symbol"] in names}
    note = data["source"] + ("" if archive else " · 上一交易日归档缺失")
    asof = min(dt.datetime.now(SHANGHAI), dt.datetime.combine(day, dt.time(15), SHANGHAI))
    pool = read_pool(db, excluded, target=stamp)
    watched = {row["symbol"] for row in (pool or {}).get("stocks", ())}
    meta = floor_metadata(db, names, day, archive, watched, formal_floor_risks(db, asof))
    from market_ladder.limit.rotation import previous_baskets, market_baselines
    return names,groups,previous,note,data["verified"],meta,previous_baskets(db,data["previousDay"]),market_baselines(db,data["previousDay"])


def download(db,directory,day):
    stamp = day.isoformat()
    bs = None
    dates,listed,master = [],[],{}
    try:
        bs = bao_connection()
        calendar = api_rows(bs.query_trade_dates(start_date=(day-dt.timedelta(days=40)).isoformat(),end_date=stamp))
        sessions = {r["calendar_date"]: r["is_trading_day"] for r in calendar}
        dates = sorted(d for d, trading in sessions.items() if trading == "1")
        if sessions.get(stamp) == "0":
            return None
        listed = api_rows(bs.query_all_stock(day=stamp))
        master = metadata(api_rows(bs.query_stock_basic()))
    except (RuntimeError,OSError,ValueError):
        pass
    finally:
        if bs:
            with suppress(Exception):
                bs.logout()
    for path in sorted(directory.glob("bao-master-*.json"),reverse=True):
        if path.stem.removeprefix("bao-master-")<=stamp:
            cached = metadata(cached_rows(path))
            if cached:
                if missing_boards(active(master,day),board_counts(active(cached,day)),day):
                    master = {**cached,**master}
                break
    reference = db.execute("SELECT json_extract(payload,'$.marketQuotes') FROM session WHERE day<? ORDER BY day DESC LIMIT 1",
                           (stamp,)).fetchone()
    counts = board_counts(json.loads(reference[0])) if reference and reference[0] else {}
    if missing_boards(active(master,day),counts,day):
        raise RuntimeError("股票主表分市场覆盖不足，等待重取")
    if len(dates)<6 or dates[-1] != stamp:
        prior = db.execute("SELECT source_day FROM observation_pool WHERE target_day=?",(stamp,)).fetchone()
        if not prior:
            raise RuntimeError("交易日历待核")
        dates = [r[0] for r in db.execute("SELECT day FROM sprite_sessions WHERE day<=? ORDER BY day DESC LIMIT 6",(stamp,))][::-1]
        if len(dates)<6 or dates[-1]!=stamp:
            dates = [(day-dt.timedelta(days=30)).isoformat(),prior[0],stamp]
    eligible = {s for s in active(master,day) if master[s]["ipoDate"]<dates[-min(5,len(dates))]}
    published = {r["code"].replace(".",""):r for r in listed if market_board(r["code"].replace(".",""))}
    verified = bool(eligible) and not missing_boards(published,board_counts(eligible),day)
    if not eligible:
        raise RuntimeError("BaoStock 股票名单待核")
    names = {s:published[s]["code_name"] if verified else master[s]["code_name"] for s in eligible
             if not verified or (s in published and str(published[s].get("tradeStatus"))=="1")}
    return {"names":names,"previousDay":dates[-2],"verified":verified,
            "source":"BaoStock 当日交易名单" if verified else "BaoStock 主表暂代，逐股核验腾讯当日名称与成交"}
