"""Select and archive the next trading day's observation pool."""

from __future__ import annotations

import datetime as dt
import json
import logging
from contextlib import suppress
from math import log2
from statistics import median

from market_data import SHANGHAI, api_rows, bao_connection, connect_tdx, day_history, decimal, growth_board, limit_price, market_board, price_tick, risky_name
from research import risks

LOG = logging.getLogger("observation")
QUOTE_FIELDS = ("stamp", "open", "high", "low", "close", "previous", "upper", "amount", "lots", "turnover", "activity", "bid", "bidLots", "floatCap", "lower")
MIN_AMOUNT = 50_000_000
WATCH_POOL_LIMIT = 46
MANUAL_SECTOR = "focus:手动自选"
MANUAL_ROLE = "手动自选"


def archive_quotes(regular):
    return {symbol: {"name": row["name"], **{key: str(row[key]) if row.get(key) is not None else None for key in QUOTE_FIELDS}}
            for symbol, row in regular.items()}


def quote_change(row):
    last, previous = decimal(row.get("close")), decimal(row.get("previous"))
    return float((last / previous - 1) * 100) if last and last > 0 and previous and previous > 0 else None


def group_strength(symbols, quotes):
    changes = [change for symbol in symbols if (change := quote_change(quotes.get(symbol, {}))) is not None]
    return {"average": round(sum(changes) / len(changes), 4) if changes else None,
            "median": round(median(changes), 4) if changes else None,
            "sample": len(changes), "pure": bool(changes and len(changes) * 2 >= len(symbols) and median(changes) > .5)}


def rank_sectors(membership, stocks, quotes):
    for kind, limit in (("concept", 3), ("industry", 2)):
        ranked = []
        for group in membership:
            if group["kind"] != kind or not group.get("full") or not 0 < len(group["symbols"]) <= 250:
                continue
            hits = [stocks[symbol] for symbol in group["symbols"] if symbol in stocks]
            if not hits:
                continue
            strength = group_strength(group["symbols"], quotes)
            if not strength["pure"]:
                continue
            ranked.append({**group, **strength, "count": len(hits),
                           "effective": sum(.5 if row["onePrice"] else 1 for row in hits),
                           "ratio": len(hits) / len(group["symbols"]), "height": max(row["streak"] for row in hits)})
        if not ranked:
            continue
        scale = {key: max(row[key] for row in ranked) for key in ("effective", "ratio", "height")}
        for row in ranked:
            row["score"] = round(100 * (.5 * row["effective"] / scale["effective"] +
                                        .3 * row["ratio"] / scale["ratio"] + .2 * row["height"] / scale["height"]), 6)
        ranked.sort(key=lambda row: (-row["score"], -row["effective"], -row["ratio"], -row["height"], row["name"]))
        yield from ranked[:limit]


ROLES = ("前排连板", "主线容量核心", "龙虎榜资金", "主线弹性跟踪")


def strong_quote(symbol, row):
    close, high, upper, previous = (decimal(row.get(key)) for key in ("close", "high", "upper", "previous"))
    turn = decimal(row.get("turnover"))
    if (None in (close, high, upper, previous) or not 0 < previous < close <= high <= upper
            or (high == upper and close != upper) or upper != limit_price(previous, symbol)
            or (high - close) * 100 >= close * 3 or turn is None or turn < 3
            or (close - previous) * 100 < previous * (7 if growth_board(symbol) else 5)):
        return None
    ratio = decimal(row.get("activity"))
    return float((close / previous - 1) * 100), float(ratio) if ratio is not None and ratio > 0 else None


def seat_bonus(row):
    entry = row.get("lhb") or {}
    signals = entry.get("signals")
    if signals is None:
        return 2.5 if (decimal(entry.get("institutionNet")) or 0) > 30_000_000 else 0
    return 2.5 if any(signal.get("style") == "positive" for signal in signals) else 0


def strong_score(row, sector):
    relative = row["change"] - (sector.get("median") or 0)
    return (.65 * relative + 1.4 * log2(1 + (row.get("activity") or 0))
            + .12 * min(row.get("turnover") or 0, 30) + seat_bonus(row))


def trading_dates(bs, day):
    start, end = day - dt.timedelta(days=60), day + dt.timedelta(days=25)
    dates = sorted({row['calendar_date'] for row in api_rows(bs.query_trade_dates(
        start_date=start.isoformat(), end_date=end.isoformat())) if row['is_trading_day'] == '1'})
    stamp = day.isoformat()
    past = [date for date in dates if date <= stamp]
    future = next((date for date in dates if date > stamp), None)
    if len(past) < 20 or past[-1] != stamp or not future:
        raise RuntimeError("BaoStock 暂未确认选股日与下一交易日")
    return past[-20:], future


def full_industries(provider, day, bs):
    path = provider / f"bao-industry-{day}.json"
    if path.exists():
        rows = json.loads(path.read_text(encoding="utf-8"))
    elif day == dt.datetime.now(SHANGHAI).date():
        rows = api_rows(bs.query_stock_industry())
        if len(rows) < 5000:
            raise RuntimeError("BaoStock 全市场行业成分覆盖不足")
        provider.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    else:
        return None
    return {row["code"].replace(".", ""): row["industry"] for row in rows if row.get("industry")}


def minute_seals(client, stock, stamp):
    frame = client.bars(stock["code"], frequency="1m", offset=800)
    if frame is None or not {"datetime", "close", "low"} <= set(frame.columns):
        return None
    bars = {str(item.datetime)[11:16]: (price_tick(decimal(item.close)), price_tick(decimal(item.low)))
            for item in frame.itertuples() if str(item.datetime).startswith(stamp)}
    slots = [f"{minute // 60:02d}:{minute % 60:02d}" for start,end in ((571,690),(781,900))
             for minute in range(start,end + 1)]
    upper = decimal(stock["upper"])
    if upper is None:
        return None
    valid = [(slot, (close, low)) for slot in slots if (pair := bars.get(slot))
             and (close := pair[0]) is not None and (low := pair[1]) is not None and 0 < low <= close <= upper]
    if len(valid) < 230 or valid[-1][0] != "15:00" or valid[-1][1][0] != upper:
        return None
    first, opens, sealed = None, 0, False
    for slot, (close, low) in valid:
        if sealed and low < upper:
            opens += 1
        sealed = close == upper
        if sealed and first is None:
            first = slot
    return first, opens


def fill_seals(stocks, ranks, stamp, provider, preferred):
    ranked_symbols = {symbol for rank in ranks for symbol in rank["symbols"]}
    incomplete = [stocks[symbol] for symbol in sorted(ranked_symbols & stocks.keys())
                  if stocks[symbol]["firstSeal"] is None or stocks[symbol]["openTimes"] is None]
    if not incomplete:
        return 0, 0
    client, _ = connect_tdx(provider, preferred, quotes_only=True)
    if client is None:
        return 0, len(incomplete)
    filled = 0
    try:
        for stock in incomplete:
            try:
                result = minute_seals(client, stock, stamp)
            except Exception as error:
                LOG.warning("%s 通达信封板分钟暂缺：%s", stock["symbol"], type(error).__name__)
                continue
            if result is None:
                continue
            first, opens = result
            if stock["firstSeal"] is None:
                stock["firstSeal"] = first
            if stock["openTimes"] is None:
                stock["openTimes"] = opens
            stock["minuteSealEstimate"] = True
            filled += 1
    finally:
        with suppress(Exception):
            client.close()
    return filled, len(incomplete) - filled


def generate_pool(db, session, quotes, provider, excluded_codes, *, imported=False, preferred=None):
    stamp = session["date"]
    day = dt.date.fromisoformat(stamp)
    blocked = {symbol for symbol, info in session.get("risk", {}).items() if info["excluded"]}
    banned = lambda symbol: symbol in blocked or symbol[2:] in excluded_codes
    stocks = {row["symbol"]: dict(row) for row in session["stocks"] if not banned(row["symbol"])}
    issues = [item["label"] for item in session["issues"]]
    if imported and len(quotes) < session["coverage"]["quotes"] - session["coverage"].get("risky", 0):
        issues.append(f"有效收盘快照 {len(quotes):,} 只，观察池可能存在漏选")
    membership = [{**group, "full": group.get("full", group["kind"] == "concept"),
                   "symbols": [symbol for symbol in group["symbols"] if not banned(symbol)]}
                  for group in session["membership"]]
    quotes = {symbol: row for symbol, row in quotes.items() if not banned(symbol) and not risky_name(row.get("name"))}
    ranks = list(rank_sectors(membership, stocks, quotes))
    if len(ranks) < 5:
        issues.append("满足中位涨幅 >0.5% 与有效覆盖条件的主线不足五个")
    rank_map = {f'{item["kind"]}:{item["name"]}':item for item in ranks}
    by_symbol = {}
    for key, sector in rank_map.items():
        for symbol in sector["symbols"]:
            by_symbol.setdefault(symbol, []).append(key)
    top100 = {row["symbol"] for row in session.get("capacity", [])}
    seats = session.get("lhb", {})
    for row in stocks.values():
        row["lhb"] = seats.get(row["code"], row.get("lhb"))
    bs = bao_connection()
    try:
        past, target = trading_dates(bs, day)
        seal_ranks = ranks + [{"symbols":list(stocks)}]
        filled, missing = fill_seals(stocks, seal_ranks, stamp, provider, preferred)
        if filled:
            issues.append(f"{filled} 只涨停股封板信息来自分钟估算")
        if missing:
            issues.append(f"{missing} 只涨停股封板信息待核验")
        def front_key(row):
            swapped = not row.get("onePrice") and row.get("openTimes") is not None
            leading = row["streak"] >= 3 or (row["streak"] == 2 and swapped)
            theme_first = row["streak"] == 1 and swapped and row["symbol"] in by_symbol
            tier = 0 if leading else 1 if theme_first else 2
            return tier, -row["streak"], -seat_bonus(row), row.get("firstSeal") or "99", -row["amount"], row["symbol"]

        front = sorted((row for row in stocks.values() if row.get("openTimes") is None or row["openTimes"] <= 5), key=front_key)
        bonuses = {symbol: seat_bonus({"lhb": entry}) for symbol in quotes if (entry := seats.get(symbol[2:]))}
        market_shortlist = top100 | by_symbol.keys() | {symbol for symbol, bonus in bonuses.items() if bonus}
        candidates = [(symbol, signal) for symbol in market_shortlist if symbol in quotes
                      and (signal := strong_quote(symbol, quotes[symbol])) is not None]
        candidates.sort(key=lambda item: (-item[1][0] - bonuses.get(item[0], 0),
                                          -float(decimal(quotes[item[0]].get("turnover")) or 0), item[0]))
        eligible = []
        rejected = 0
        for symbol, _ in candidates:
            if symbol in stocks and (stocks[symbol].get("openTimes") or 0) <= 5:
                row = dict(stocks[symbol])
                row["activity"] = float(decimal(quotes[symbol].get("activity")) or 0)
            elif symbol in stocks:
                continue
            else:
                try:
                    row = verify_strong(bs, symbol, quotes[symbol], day, past, provisional=session.get("provisional", False))
                except (RuntimeError, OSError) as error:
                    rejected += 1
                    LOG.warning("%s 容量复核暂缺：%s", symbol, type(error).__name__)
                    try:
                        with suppress(Exception):
                            bs.logout()
                        bs = bao_connection()
                    except (RuntimeError, OSError) as reconnect_error:
                        raise RuntimeError("观察池容量候选的 BaoStock 连接待恢复") from reconnect_error
                    continue
            if row:
                row["lhb"] = seats.get(row["code"], row.get("lhb"))
                row["top100"] = symbol in top100
                row["floatCap"] = float(cap) if (cap := decimal(quotes[symbol].get("floatCap"))) is not None else row.get("floatCap")
                row["score"] = round(max(strong_score(row, rank_map[key]) for key in by_symbol[symbol]),4) if symbol in by_symbol else round(strong_score(row, {}),4)
                eligible.append(row)
        if rejected:
            issues.append(f"{rejected} 只容量候选的日线或风险状态待核验")
        strength = sorted(eligible, key=lambda row: (-row["score"], -row["change"], -row["amount"], row["symbol"]))
        selected = {}

        def add(role, rows, limit):
            count = 0
            for row in rows:
                if row["symbol"] in selected:
                    continue
                symbol = row["symbol"]
                seat = seats.get(row["code"], row.get("lhb"))
                keys = by_symbol.get(symbol) or ["focus:市场容量与连板"]
                tags = [{"sector": key, "role": role} for key in keys]
                item = {**row, "primaryRole":role, "tags":tags, "isST":False, "lhb":seat,
                        "top100":symbol in top100}
                if row.get("streak"):
                    item["advance"] = f'{row["streak"]}进{row["streak"]+1}'
                    item["swapSurvivor"] = (row["streak"] in (1, 2) and not row.get("onePrice")
                                            and row.get("openTimes") is not None and row["openTimes"] <= 5)
                selected[symbol] = item
                count += 1
                if count >= limit:
                    break

        add(ROLES[0], front, 12)
        funded = {row["symbol"]:row for row in [*front,*strength] if seat_bonus(row)}
        add(ROLES[2], sorted(funded.values(), key=lambda row: (-(row.get("score") or row["change"]),
                                                              -row["amount"],row["symbol"])), 8)
        add(ROLES[1], [row for row in strength if row["top100"] or row["symbol"] in by_symbol], 12)
        add(ROLES[3], sorted((row for row in strength if row["symbol"] in by_symbol),
                             key=lambda row: (not growth_board(row["symbol"]), -row["score"], row["symbol"])), 8)
        known_risks = session.get("risk", {})
        unchecked = [row for symbol, row in selected.items() if not known_risks.get(symbol, {}).get("checked")]
        extra_risks = risks(db, day, unchecked) if unchecked else {}
        for symbol, evidence in extra_risks.items():
            if evidence["excluded"]:
                del selected[symbol]
        if unchecked:
            missing_risk = sum(not evidence["checked"] for evidence in extra_risks.values())
            confirmed_risk = sum(evidence["excluded"] for evidence in extra_risks.values())
            if missing_risk:
                issues.append(f"{missing_risk} 只入池候选的扫雷数据暂缺")
            if confirmed_risk:
                issues.append(f"追加扫雷排除 {confirmed_risk} 只候选")
        ordered = sorted(selected.values(), key=lambda row: ROLES.index(row["primaryRole"]))
        codes = {}
        for symbol,row in selected.items():
            for tag in row["tags"]:
                codes.setdefault(tag["sector"], []).append(symbol)
        sectors = [{field: rank[field] for field in ("kind","name","count","effective","ratio","height","score","average","median","sample")}
                   | {"key":key, "size":len(rank["symbols"]), "codes":codes.get(key, [])}
                   for key,rank in rank_map.items() if key in codes]
        if extra := codes.get("focus:市场容量与连板"):
            sectors.append({"key":"focus:市场容量与连板","kind":"focus","name":"市场容量与连板",
                            "count":sum(symbol in stocks for symbol in extra),"codes":extra})
        payload = {"version":3, "sourceDate":stamp, "targetDate":target, "issues":issues,
                   "roles":list(ROLES), "sectors":sectors, "stocks":ordered}
        if filled:
            for row in session["stocks"]:
                estimate = stocks.get(row["symbol"], {})
                if estimate.get("minuteSealEstimate"):
                    row.update({key: estimate[key] for key in ("firstSeal", "openTimes", "minuteSealEstimate")})
        return payload
    finally:
        with suppress(Exception):
            bs.logout()


def verify_strong(bs, symbol, quote, day, dates, *, provisional=False):
    end = dt.date.fromisoformat(dates[-2]) if provisional else day
    history = day_history(bs, symbol, dt.date.fromisoformat(dates[0]), end)
    final = history.get(dates[-1])
    if not final:
        stamp = str(quote.get("stamp", ""))
        if stamp.startswith(day.strftime("%Y%m%d")) and len(stamp) == 14 and stamp[8:] >= "150000":
            final = {"isST": "1" if risky_name(quote.get("name")) else "0", "tradestatus": "1",
                     "preclose": quote.get("previous"), "close": quote.get("close"), "high": quote.get("high"),
                     "turn": quote.get("turnover"), "amount": quote.get("amount")}
            history[dates[-1]] = final
    if not final or final.get("isST") not in ("0", "1"):
        raise RuntimeError("当日日线或 ST 字段暂缺")
    if final["isST"] == "1" or final.get("tradestatus") != "1":
        return None
    amounts = [amount for key, row in history.items() if key in dates
               and (amount := decimal(row.get("amount"))) is not None and amount >= 0]
    typical = median(amounts) if len(amounts) >= 12 else None
    if not typical or typical < MIN_AMOUNT:
        return None
    close, high, previous = (price_tick(decimal(final.get(key))) for key in ("close","high","preclose"))
    turnover, daily_amount = decimal(final.get("turn")), decimal(final.get("amount"))
    values = strong_quote(symbol, {**quote,"high":high,"previous":previous,"turnover":turnover})
    if values is None or not daily_amount or close != decimal(quote["close"]):
        return None
    change, ratio = values
    return {"symbol":symbol, "code":symbol[2:], "name":quote["name"], "market":market_board(symbol),
            "close":float(close), "upper":float(decimal(quote["upper"])), "change":change, "amount":float(daily_amount),
            "turnover":float(turnover), "activity":ratio if ratio is not None else float(daily_amount/typical),
            "medianAmount20":float(typical), "wickPct":float((high-close)/close*100)}


def read_pool(db, excluded_codes, *, source=None, target=None, adjusted=True):
    if source:
        query, args = "SELECT source_day,target_day,payload FROM observation_pool WHERE source_day=?", (source,)
    elif target:
        query, args = "SELECT source_day,target_day,payload FROM observation_pool WHERE target_day=?", (target,)
    else:
        query, args = "SELECT source_day,target_day,payload FROM observation_pool ORDER BY source_day DESC LIMIT 1", ()
    row = db.execute(query, args).fetchone()
    if row is None:
        return None
    source_day, target_day, payload = row
    pool = json.loads(payload)
    pool.setdefault("sourceDate", source_day)
    pool.setdefault("targetDate", target_day)
    pool["stocks"] = [row for row in pool["stocks"] if row["code"] not in excluded_codes]
    if adjusted and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_adjustment'").fetchone():
        edits = {symbol: (action, payload) for symbol, action, payload in db.execute(
            "SELECT symbol,action,payload FROM watch_adjustment WHERE target_day=? ORDER BY symbol", (pool["targetDate"],))
            if symbol[2:] not in excluded_codes}
        automatic = {row["symbol"]: row for row in pool["stocks"]}
        manual = [dict(json.loads(payload), pinned=True) for symbol, (action, payload) in edits.items()
                  if action == "add" and symbol not in automatic]
        ordered = manual + [
            dict(row, pinned=True) if edits.get(symbol, (None,))[0] in ("pin", "add") else row
            for symbol, row in automatic.items() if edits.get(symbol, (None,))[0] != "remove"]
        ordered.sort(key=lambda row: not row.get("pinned", False))
        if len(ordered) > WATCH_POOL_LIMIT:
            pool["issues"].append(f"手动自选优先，观察池已按 {WATCH_POOL_LIMIT} 只上限截取")
        pool["stocks"] = ordered[:WATCH_POOL_LIMIT]
        if manual:
            pool["roles"] = list(dict.fromkeys([*(pool.get("roles") or
                                   [tag["role"] for stock in automatic.values() for tag in stock["tags"]]), MANUAL_ROLE]))
            pool["sectors"].append({"key": MANUAL_SECTOR, "name": MANUAL_ROLE, "kind": "focus",
                                    "count":0, "codes":[row["symbol"] for row in manual]})
    present = {row["symbol"] for row in pool["stocks"]}
    for sector in pool["sectors"]:
        sector["codes"] = [symbol for symbol in sector["codes"] if symbol in present]
    return pool


def adjust_watch_pool(db, excluded, target, code, action, *, live_quote=None):
    symbol = ("sh" if code.startswith("6") else "sz") + code
    if not market_board(symbol) or code in excluded or action not in {"add", "pin", "unpin", "remove"}:
        raise ValueError("股票代码或观察池操作无效")
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = read_pool(db, excluded, target=target)
        if not current:
            raise ValueError("该日暂无观察池")
        present = next((row for row in current["stocks"] if row["symbol"] == symbol), None)
        existing = db.execute("SELECT action,payload FROM watch_adjustment WHERE target_day=? AND symbol=?",
                              (target,symbol)).fetchone()
        if action == "unpin":
            db.execute("DELETE FROM watch_adjustment WHERE target_day=? AND symbol=? AND action='pin'", (target,symbol))
        else:
            payload = None
            if action == "add":
                original = read_pool(db, excluded, target=target, adjusted=False)
                if not present and len(current["stocks"]) >= WATCH_POOL_LIMIT:
                    raise ValueError(f"观察池已满 {WATCH_POOL_LIMIT} 只，请先移出一只")
                if any(row["symbol"] == symbol for row in original["stocks"]):
                    action = "pin"
                else:
                    entry = db.execute("SELECT payload FROM session WHERE day=?", (current["sourceDate"],)).fetchone()
                    session = json.loads(entry[0]) if entry else {}
                    quote = (session.get("observationQuotes") or {}).get(symbol) or {}
                    if not quote and live_quote and target == dt.datetime.now(SHANGHAI).date().isoformat():
                        date_stamp = target.replace("-", "")
                        reference = decimal(live_quote.get("previous"))
                        if (str(live_quote.get("stamp") or "").startswith(date_stamp) and reference and reference > 0
                                and decimal(live_quote.get("upper")) == limit_price(reference, symbol)):
                            quote = live_quote
                    close, upper = (decimal(quote.get(key)) for key in ("close", "upper"))
                    if (not quote or not close or not upper or not 0 < close <= upper or risky_name(quote.get("name")) or
                            (session.get("risk") or {}).get(symbol, {}).get("excluded")):
                        raise ValueError("该代码缺少当日有效报价或属于已排除股票")
                    payload = json.dumps({
                        "symbol":symbol, "code":code, "name":quote["name"], "market":market_board(symbol), "isST":False,
                        "close":float(close), "upper":float(upper),
                        "amount":float(decimal(quote.get("amount")) or 0), "change":quote_change(quote),
                        "turnover":float(value) if (value := decimal(quote.get("turnover"))) is not None else None,
                        "lhb":(session.get("lhb") or {}).get(code), "primaryRole":MANUAL_ROLE,
                        "tags":[{"sector":MANUAL_SECTOR, "role":MANUAL_ROLE}],
                    }, ensure_ascii=False)
            elif not present:
                raise ValueError("该股票当前未入池")
            elif action == "pin" and existing and existing[0] == "add":
                action, payload = existing
            db.execute("""INSERT INTO watch_adjustment VALUES(?,?,?,?)
                          ON CONFLICT(target_day,symbol) DO UPDATE SET action=excluded.action,payload=excluded.payload""",
                       (target,symbol,action,payload))
        return read_pool(db, excluded, target=target)
