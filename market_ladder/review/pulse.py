"""After-close market breadth, disclosure and seat evidence."""

import concurrent.futures
import datetime as dt
import json
import logging
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from statistics import mean

import requests

from market_ladder.feeds.market import SHANGHAI, api_rows, decimal, fetch_quotes, market_board, risky_name, snapshot_bar
from market_ladder.review.lhb import DISCLOSURE_PENDING, archive_lhb, leaderboard, merge_lhb, risks, seat_coverage
from market_ladder.feeds.eastmoney import snapshot_annotations
from market_ladder.review.sectors import rank_groups
from market_ladder.watch.selector import strong_quote

LOG = logging.getLogger("research")
INDEX = "sz399001"
def matching_quotes(raw, universe, stamp):
    return {symbol: {field: str(row[field]) if row.get(field) is not None else None
                     for field in ("close", "previous", "open", "high", "low", "upper", "lower", "amount", "turnover", "floatCap")}
            | {"name": row["name"]} for symbol, row in raw.items() if symbol in universe
            and row["stamp"][:8] == stamp.replace("-", "") and row["stamp"][8:] >= "150000"
            and row["close"] is not None and row["close"] > 0 and row["previous"] is not None and row["previous"] > 0
            and row["amount"] is not None and row["amount"] >= 0}


def pct_change(row):
    price, reference = decimal(row.get("close")), decimal(row.get("previous"))
    return float((price / reference - 1) * 100) if price and reference and reference > 0 else None


def cap_rows(quotes, membership, excluded):
    codes = sorted((symbol for symbol,row in quotes.items()
                    if symbol not in excluded and not risky_name(row["name"]) and (decimal(row["amount"]) or 0) > 0),
                   key=lambda symbol: (-decimal(quotes[symbol]["amount"]), symbol))[:100]
    chosen = set(codes)
    groups = defaultdict(list)
    for group in membership:
        if group["kind"] == "concept":
            for symbol in chosen.intersection(group["symbols"]):
                groups[symbol].append(group["name"])
    return [{"symbol":symbol, "code":symbol[2:], "name":quotes[symbol]["name"],
             "market":market_board(symbol), "change":pct_change(quotes[symbol]), "themes":groups[symbol],
             **{key:float(value) if (value := decimal(quotes[symbol].get(key))) is not None else None
                for key in ("amount","turnover","floatCap")}} for symbol in codes]


def market_pulse(quotes, expected, previous, previous_stocks, stocks, index, excluded=()):
    changes = {key:pct_change(value) for key,value in quotes.items()}
    amounts = {key:decimal(value.get("amount")) for key,value in quotes.items()}
    full = bool(expected and len(quotes) >= expected)
    common = [key for key in amounts.keys() & previous.keys()
              if amounts[key] is not None and decimal(previous[key].get("amount")) is not None]
    before = sum(decimal(previous[key]["amount"]) for key in common)
    now = sum(amounts[key] for key in common)
    delta = float((now / before - 1) * 100) if before and len(common) >= .95 * expected else None
    prev_members = {row["symbol"] for row in previous_stocks if row.get("streak") and row["symbol"] not in excluded
                    and not risky_name(quotes.get(row["symbol"], {}).get("name"))}
    priced = {key for key in prev_members if changes.get(key) is not None}
    premium = mean(changes[key] for key in priced) if priced else None
    current_members = {row["symbol"] for row in stocks}
    promoted = len(prev_members & current_members)
    confirmed_not_promoted = set()
    for key in priced - current_members:
        quote = quotes[key]
        close, upper, cash = (decimal(quote.get(field)) for field in ("close", "upper", "amount"))
        if upper and close is not None and 0 < close < upper and cash and cash > 0:
            confirmed_not_promoted.add(key)
    promotion_pending = len(prev_members) - promoted - len(confirmed_not_promoted)
    touched, opened, down, unverified = 0, 0, 0, 0
    for key, row in quotes.items():
        if key in excluded or risky_name(row["name"]):
            continue
        close, upper, lower, high, cash = (decimal(row.get(field)) for field in ("close","upper","lower","high","amount"))
        if not cash:
            continue
        if upper and high == upper and close <= upper:
            touched += 1
            opened += close < upper
            unverified += close == upper and key not in current_members
        if lower and close == lower:
            down += 1
    cpt = index.get("change") if index else None
    up_count = sum(value is not None and value > 0 for value in changes.values())
    down_count = sum(value is not None and value < 0 for value in changes.values())
    complete = bool(delta is not None and cpt is not None and premium is not None and len(priced)*4 >= len(prev_members)*3)
    weak_breadth = cpt is not None and cpt <= -.6 and up_count*2 < down_count and len(quotes) >= .7*expected
    if weak_breadth or (complete and (cpt <= -.6 or (premium<-.5 and len(stocks)<=down))):
        cycle, position = "退潮防守", "策略参考仓位 0–20%，优先控制回撤"
    elif not complete:
        cycle, position = "样本待核", "关键数据不足，观察为主"
    elif delta > 5 and cpt > 0 and premium > 0 and len(stocks) > down:
        cycle, position = "增量主升", "策略参考仓位 50–70%，优先关注共振主线"
    else:
        cycle, position = "存量抱团", "策略参考仓位 20–40%，聚焦容量核心与换手前排"
    return {"cycle":cycle, "position":position, "index":index, "amount":float(sum(value for value in amounts.values() if value is not None)),
            "coverage":len(quotes), "expected":expected, "full":full, "change":delta, "comparisonCount":len(common),
            "complete":complete, "basis":"深成指及已覆盖样本普跌" if weak_breadth and not complete else None,
            "up":up_count, "down":down_count, "limitUp":len(stocks),
            "limitDown":down, "touched":touched, "opened":opened, "unverifiedTouch":unverified,
            "blowRate":opened / touched if touched else None, "premium":premium, "promoted":promoted,
            "promotion": promoted / len(prev_members) if prev_members and not promotion_pending else None,
            "promotionPending": promotion_pending, "previousCount":len(prev_members), "premiumCount":len(priced)}


def index_archive(bs, day):
    index = {}
    with suppress(RuntimeError, OSError, ValueError, KeyError):
        start = (day - dt.timedelta(days=45)).isoformat()
        rows = api_rows(bs.query_history_k_data_plus("sz.399001", "date,open,high,low,close,preclose,amount",
            start_date=start, end_date=day.isoformat(), frequency="d", adjustflag="3"))
        index["day"] = [[row["date"], *(float(v) for field in ("open","high","low","close") if (v := decimal(row.get(field))) is not None)]
                        for row in rows if all(decimal(row.get(field)) for field in ("open","high","low","close"))]
        if rows and rows[-1]["date"] == day.isoformat() and decimal(rows[-1].get("preclose")) and decimal(rows[-1].get("close")):
            latest = rows[-1]
            index.update({"previous":float(decimal(latest["preclose"])), "close":float(decimal(latest["close"])),
                          "change":pct_change({"close":latest["close"], "previous":latest["preclose"]}), "source":"BaoStock"})
    if day == dt.datetime.now(SHANGHAI).date() and "close" not in index:
        with suppress(OSError, RuntimeError, ValueError, KeyError):
            quote = fetch_quotes([INDEX]).get(INDEX, {})
            if bar := snapshot_bar(quote, day):
                index.setdefault("day", []).append([day.isoformat(), *(float(bar[key]) for key in ("open", "high", "low", "close"))])
                index.update(previous=float(bar["previous"]), close=float(bar["close"]), change=pct_change(bar), source="腾讯收盘快照")
    from market_ladder.review.details import intraday
    with suppress(ValueError, KeyError, TypeError, requests.RequestException):
        index["minute"] = [[stamp,price] for stamp,price,_,_ in intraday(INDEX, day)]
    return index


def enrich_review(db, session, bs, previous_reference, excluded_codes):
    day = dt.date.fromisoformat(session["date"])
    before = session.get("previousDate")
    row = db.execute("SELECT payload FROM session WHERE day=?", (before,)).fetchone() if before else None
    previous = json.loads(row[0]) if row else {}
    prev_stocks = previous.get("stocks", []) if previous.get("schemaVersion", 1) >= 2 else []
    if not prev_stocks and previous_reference and before:
        annotations = snapshot_annotations(previous_reference, dt.date.fromisoformat(before))
        prev_stocks = [{"symbol":symbol, "streak":mark.get("lbc")}
                       for code,mark in annotations.items() if code not in excluded_codes and not risky_name(mark.get("n"))
                       and market_board(symbol := ("sh" if code.startswith("6") else "sz") + code)]
    active = session.get("marketQuotes") or session.get("observationQuotes", {})
    previously_excluded = session.get("excludedRisk", [])
    all_stocks = list({row["symbol"]: row for row in [*previously_excluded, *session["stocks"]]}.values())
    manual_exclusions = {symbol for symbol in active if symbol[2:] in excluded_codes}
    caps = cap_rows(active, session["membership"], manual_exclusions)
    eligible = {item["symbol"]: item for item in all_stocks}
    candidates = sorted((symbol for symbol, quote in session["observationQuotes"].items()
                         if market_board(symbol) and symbol not in eligible and strong_quote(symbol, quote)),
                        key=lambda symbol: -(decimal(active.get(symbol, {}).get("amount")) or 0))
    for symbol in candidates[:60]:
        eligible[symbol] = {"symbol":symbol, "code":symbol[2:], "name":session["observationQuotes"][symbol]["name"]}
    previous_seats = db.execute("SELECT payload FROM session WHERE day=?", (session["date"],)).fetchone()
    archived_seats = json.loads(previous_seats[0]).get("lhb", {}) if previous_seats else {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
        seatwork = workers.submit(leaderboard, day, [stock["code"] for stock in [*eligible.values(), *caps]],
                                  excluded=excluded_codes, market=active, previous=archived_seats)
        risk_check = risks(db, day, eligible.values())
        seat_info, missing = seatwork.result()
    if not seat_info and archived_seats and missing:
        missing += "，沿用同日归档"
    seat_info = merge_lhb(archived_seats, seat_info)
    blocked = {symbol for symbol, info in risk_check.items() if info["excluded"]}
    session["excludedRisk"] = [item for item in all_stocks if item["symbol"] in blocked]
    session["stocks"] = [dict(item, groups=[], lhb=seat_info.get(item["code"]))
                         for item in all_stocks if item["symbol"] not in blocked]
    session["risk"] = risk_check
    session["lhb"] = seat_info
    filtered_quotes = {symbol: quote for symbol,quote in session["observationQuotes"].items() if symbol not in blocked}
    membership = [dict(group, symbols=[symbol for symbol in group["symbols"] if symbol not in blocked])
                  for group in session["membership"]]
    session["groups"] = rank_groups(membership, session["stocks"], filtered_quotes)
    session["capacity"] = [dict(row, lhb=seat_info.get(row["code"]))
                           for row in cap_rows(active, membership, blocked | manual_exclusions)]
    session["pulse"] = market_pulse(active, session.get("marketExpected", session["coverage"]["expected"]),
                                    previous.get("marketQuotes", {}), prev_stocks, session["stocks"], index_archive(bs, day),
                                    blocked | manual_exclusions)
    response = session["coverage"]
    response["loss"] = sum(stock.get("profit") is not None and stock["profit"] < 0 for stock in session["stocks"])
    response["riskExcluded"] = len(session["excludedRisk"])
    response["riskChecked"] = sum(item["checked"] for item in risk_check.values())
    response["riskExpected"] = len(risk_check)
    session["issues"] = [item for item in session["issues"] if not item["label"].startswith(("龙虎榜", "扫雷", "沪深成交额"))]
    if missing:
        session["issues"].append({"label":missing, "count":None})
    seats = seat_coverage(archive_lhb(session, excluded_codes))
    if not seats["complete"]:
        session["issues"].append({"label":DISCLOSURE_PENDING, "count":None})
    if seats["checked"] < seats["expected"]:
        session["issues"].append({"label":f"龙虎榜席位已核 {seats['checked']}/{seats['expected']}", "count":None})
    if response["riskExpected"] > response["riskChecked"]:
        session["issues"].append({"label":"扫雷公告/通达信覆盖缺口", "count":response["riskExpected"]-response["riskChecked"]})
    if session["pulse"]["change"] is None:
        session["issues"].append({"label":"沪深成交额缺少可比全市场样本，较前日变化暂缺", "count":None})
    session["sources"] = {**session["sources"], "seats":"adata 龙虎榜与活跃营业部名单",
                          "risk":"公司公告 / adata 通达信扫雷按日期核验"}
    from market_ladder.review.attention import collect_attention
    from market_ladder.review.rotation import attach_matrix, matrix_history, rotation
    for field, label, calculate in (("clusterRotation","产业轮动",rotation),("marketAttention","注意力温度计",collect_attention)):
        try:
            if field == "clusterRotation":
                historical = day < dt.datetime.now(SHANGHAI).date()
                result = calculate(db, session, bs, excluded_codes, publish=False, historical=historical)
                if historical:
                    # A current local rule must neither create nor erase a historical custom basket.
                    frozen = db.execute("SELECT payload FROM rotation_day WHERE day=? AND group_key LIKE 'custom:%'",
                                        (session["date"],))
                    custom = [json.loads(raw) for raw, in frozen]
                    if custom:
                        result["clusters"].extend(custom)
                        attach_matrix(result, matrix_history(db, result["dates"]))
                session[field] = result
            else:
                session[field] = calculate(db,session,bs)
        except Exception as error:
            LOG.warning("%s暂缺：%s",label,type(error).__name__)
            session["issues"].append({"label":f"{label}暂缺（{type(error).__name__}）","count":None})
    try:
        from market_ladder.review.discovery import discover
        session["directionDiscovery"] = discover(db, session, excluded_codes,
                                                 historical=day < dt.datetime.now(SHANGHAI).date())
    except Exception as error:
        LOG.warning("未归类方向研究暂缺：%s", type(error).__name__)
        session["issues"].append({"label": "未归类方向研究暂缺", "count": None})
    return session
