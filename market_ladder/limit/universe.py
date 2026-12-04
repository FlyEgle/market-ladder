"""Point-in-time trading universe and previous-session context."""
import datetime as dt
import json
from contextlib import suppress

from market_ladder.catalyst.manual import trading_day
from market_ladder.feeds.market import api_rows, bao_connection, market_board, risky_name
from market_ladder.review.universe import active, metadata, cached_rows, missing_boards, board_counts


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
    return names,groups,previous,note,data["verified"]


def download(db,directory,day):
    stamp = day.isoformat()
    bs = None
    dates,listed,master = [],[],{}
    try:
        bs = bao_connection()
        dates = [r["calendar_date"] for r in api_rows(bs.query_trade_dates(
            start_date=(day-dt.timedelta(days=40)).isoformat(),end_date=stamp)) if r["is_trading_day"]=="1"]
        if dates and dates[-1]!=stamp:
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
    if len(dates)<6:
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
