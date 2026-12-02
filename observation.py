"""Select and archive the next trading day's observation pool."""

from __future__ import annotations

import datetime as dt
import json
import logging
from contextlib import suppress
from statistics import median

from market_data import SHANGHAI, api_rows, bao_connection, connect_tdx, day_history, decimal, get_profit, limit_price, market_board, price_tick, risky_name

LOG = logging.getLogger("observation")
QUOTE_FIELDS = ("close", "previous", "high", "upper", "amount", "lots")
MIN_AMOUNT = 50_000_000


def archive_quotes(regular):
    return {symbol: {"name": row["name"], **{key: str(row[key]) if row[key] is not None else None for key in QUOTE_FIELDS}}
            for symbol, row in regular.items()}


def rank_sectors(membership, stocks):
    for kind, limit in (("concept", 3), ("industry", 2)):
        ranked = []
        for group in membership:
            if group["kind"] != kind or not group.get("full") or not 0 < len(group["symbols"]) <= 250:
                continue
            hits = [stocks[symbol] for symbol in group["symbols"] if symbol in stocks]
            if not hits:
                continue
            ranked.append({**group, "count": len(hits),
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


def strong_quote(symbol, row):
    close, high, upper, previous, amount = (decimal(row.get(key)) for key in ("close", "high", "upper", "previous", "amount"))
    if (None in (close, high, upper, previous) or not 0 < previous < close <= high < upper
            or upper != limit_price(previous, symbol) or (high - close) * 100 >= close * 3):
        return None
    return (high - close) / close, market_board(symbol) != "创业板", -(close / previous - 1), -(amount or 0), symbol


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
    if not all(slot in bars and None not in bars[slot] for slot in slots) or bars["15:00"][0] != upper:
        return None
    first, opens, sealed = None, 0, False
    for slot in slots:
        close, low = bars[slot]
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
    stocks = {row["symbol"]: dict(row) for row in session["stocks"] if row["code"] not in excluded_codes}
    issues = [item["label"] for item in session["issues"]]
    if imported and len(quotes) < session["coverage"]["quotes"] - session["coverage"].get("risky", 0):
        issues.append(f"历史有效收盘快照 {len(quotes):,} 只，部分强势跟踪候选可能缺漏")
    path = provider / f"bao-master-{day}.json"
    universe = set(stocks)
    if path.exists():
        for record in json.loads(path.read_text(encoding="utf-8")):
            symbol = record["code"].replace(".", "")
            name = quotes.get(symbol, {}).get("name") or record["code_name"]
            if (market_board(symbol) and symbol[2:] not in excluded_codes and record["type"] == "1" and
                record["status"] == "1" and record["ipoDate"] and record["ipoDate"] <= stamp and not record["outDate"]
                and not risky_name(name)):
                universe.add(symbol)
    else:
        universe.update(symbol for symbol in quotes if symbol[2:] not in excluded_codes)
        issues.append("缺少选股日股票主档，板块占比按已归档范围估算")
    membership = [{**group, "full": group.get("full", True), "symbols": sorted(set(group["symbols"]) & universe)}
                  for group in session["membership"] if group["kind"] == "concept"]
    bs = bao_connection()
    try:
        past, target = trading_dates(bs, day)
        try:
            industries = full_industries(provider, day, bs)
        except RuntimeError:
            industries = None
        if industries:
            members = {}
            for symbol in sorted(universe):
                if name := industries.get(symbol):
                    members.setdefault(name, []).append(symbol)
            membership.extend({"kind": "industry", "name": name, "symbols": symbols, "full": True}
                              for name, symbols in members.items())
        else:
            issues.append("缺少选股日的完整行业成分")

        ranks = list(rank_sectors(membership, stocks))
        filled, missing = fill_seals(stocks, ranks, stamp, provider, preferred)
        candidates = {symbol: key for symbol in (universe & quotes.keys()) - stocks.keys()
                      if (key := strong_quote(symbol, quotes[symbol])) is not None}
        evaluated = {}
        selected = {}
        sectors = []
        unavailable = set()

        def reconnect():
            nonlocal bs
            with suppress(Exception):
                bs.logout()
            bs = bao_connection()

        def qualify(symbol):
            if symbol in evaluated:
                return evaluated[symbol]
            try:
                info = verify_strong(db, bs, symbol, quotes[symbol], day, past, reconnect)
            except (RuntimeError, OSError) as error:
                LOG.warning("%s 强势股复核失败：%s", symbol, error)
                unavailable.add(symbol)
                with suppress(RuntimeError, OSError):
                    reconnect()
                info = None
            evaluated[symbol] = info
            return info

        for rank in ranks:
            key = f'{rank["kind"]}:{rank["name"]}'
            hits = [stocks[symbol] for symbol in rank["symbols"] if symbol in stocks]
            leads = sorted(hits, key=lambda row: (-row["streak"], row["firstSeal"] or "99", -row["amount"], row["symbol"]))[:2]
            lead_symbols = {row["symbol"] for row in leads}
            core = sorted((row for row in hits if row["symbol"] not in lead_symbols and
                           row.get("openTimes") is not None and row["openTimes"] <= 1),
                          key=lambda row: (-row["amount"], row["symbol"]))[:2]
            strong = []
            for symbol in sorted(set(rank["symbols"]) & candidates.keys(), key=candidates.__getitem__):
                if row := qualify(symbol):
                    strong.append(row)
                if len(strong) == 4:
                    break

            codes = []
            for role, rows in (("前排龙头", leads), ("容量核心", core), ("强势跟踪", strong)):
                for row in rows:
                    symbol = row["symbol"]
                    stock = selected.setdefault(symbol, {field: row[field] for field in
                        ("symbol", "code", "name", "market", "close", "upper", "change", "amount", "profit", "report", "published")})
                    stock.update({field: row[field] for field in
                                  ("streak", "firstSeal", "openTimes", "minuteSealEstimate", "medianAmount20", "wickPct") if field in row})
                    stock.setdefault("tags", []).append({"sector": key, "role": role})
                    codes.append(symbol)
            sectors.append({field: rank[field] for field in ("kind", "name", "count", "effective", "ratio", "height", "score")}
                           | {"key": key, "size": len(rank["symbols"]), "codes": codes})

        if unavailable:
            issues.append(f"{len(unavailable)} 只候选的行情或财报未能复核")
        if filled:
            issues.append(f"{filled} 只涨停股以通达信 1 分钟线估算首封或炸板，分钟内事件可能漏计")
        if missing:
            issues.append(f"{missing} 只涨停股首封或炸板待核验，炸板字段空缺的个股不入选容量核心")
        payload = {"version": 1, "sourceDate": stamp, "targetDate": target, "issues": issues,
                   "sectors": sectors, "stocks": list(selected.values())}
        with db:
            db.execute("INSERT OR REPLACE INTO observation_pool VALUES (?, ?, ?)",
                       (stamp, target, json.dumps(payload, ensure_ascii=False, separators=(",", ":"))))
        LOG.info("观察池 %s → %s：%s 个板块，%s 只去重股票，%s 项覆盖提示",
                 stamp, target, len(sectors), len(selected), len(issues))
        return payload
    finally:
        with suppress(Exception):
            bs.logout()


def verify_strong(db, bs, symbol, quote, day, dates, reconnect):
    history = day_history(bs, symbol, dt.date.fromisoformat(dates[0]), day)
    final = history.get(dates[-1])
    if not final or final.get("isST") not in ("0", "1"):
        raise RuntimeError("当日日线或 ST 字段暂缺")
    if final["isST"] == "1" or final.get("tradestatus") != "1":
        return None
    amounts = [decimal(history.get(date, {}).get("amount")) for date in dates]
    if any(amount is None or amount < 0 for amount in amounts) or median(amounts) < MIN_AMOUNT:
        return None
    close, high, previous = (price_tick(decimal(final.get(key))) for key in ("close", "high", "preclose"))
    upper = decimal(quote["upper"])
    if (None in (close, high, previous) or previous <= 0 or close != decimal(quote["close"]) or upper != limit_price(previous, symbol)
            or strong_quote(symbol, {**quote, "high": high, "previous": previous}) is None):
        return None

    report = db.execute("SELECT payload FROM fundamentals WHERE day=? AND symbol=?", (dates[-1], symbol)).fetchone()
    report = json.loads(report[0]) if report and report[0] else get_profit(bs, symbol, day, reconnect)
    profit = decimal(report.get("netProfit")) if report else None
    if profit is None:
        raise RuntimeError("净利润暂缺")
    with db:
        db.execute("INSERT OR REPLACE INTO fundamentals VALUES (?, ?, ?)", (dates[-1], symbol, json.dumps(report)))
    if profit < 0:
        return None
    return {"symbol": symbol, "code": symbol[2:], "name": quote["name"], "market": market_board(symbol),
            "close": float(close), "upper": float(upper), "change": float((close / previous - 1) * 100),
            "amount": float(amounts[-1]), "profit": float(profit), "report": report["statDate"], "published": report["pubDate"],
            "medianAmount20": float(median(amounts)), "wickPct": float((high - close) / close * 100)}


def read_pool(db, excluded_codes, *, source=None, target=None):
    if source:
        query, args = "SELECT payload FROM observation_pool WHERE source_day=?", (source,)
    elif target:
        query, args = "SELECT payload FROM observation_pool WHERE target_day=?", (target,)
    else:
        query, args = "SELECT payload FROM observation_pool ORDER BY source_day DESC LIMIT 1", ()
    row = db.execute(query, args).fetchone()
    if row is None:
        return None
    pool = json.loads(row[0])
    pool["stocks"] = [row for row in pool["stocks"] if row["code"] not in excluded_codes]
    for sector in pool["sectors"]:
        sector["codes"] = [symbol for symbol in sector["codes"] if symbol[2:] not in excluded_codes]
    return pool
