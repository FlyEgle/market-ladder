"""Collect, archive, and render the after-close A-share limit-up dashboard."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import logging
import re
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import suppress
from pathlib import Path

from market_data import (
    SHANGHAI, api_rows, bao_connection, connect_tdx, day_history, decimal, fetch_quotes,
    get_profit, growth_board, limit_price, local_tdx, market_board, parse_concepts, price_tick, quote_records, risky_name,
)
from local_settings import read_settings
from observation import archive_quotes, full_industries, generate_pool, group_strength, read_pool

HERE = Path(__file__).resolve().parent
EXCLUDED_STOCKS = HERE / "excluded_stocks.txt"
LOG = logging.getLogger("dashboard")
RULE_CHANGE = "2026-07-06"
BLOCK_EXCLUSIONS = (
    "融资融券", "沪股通", "深股通", "沪深股通", "富时", "msci", "标普", "昨日涨停",
    "昨日连板", "昨日触板", "预盈预增", "预增预盈", "机构重仓", "微盘股",
    "低价股", "次新股", "转债标的", "注册制次新",
    "自贸", "新区", "海峡", "含b股", "含h股", "ppp", "参股", "抖音概念", "互联金融", "创投",
)
REGIONS = (
    "北京 天津 上海 重庆 河北 山西 辽宁 吉林 黑龙江 江苏 浙江 安徽 福建 江西 山东 "
    "河南 湖北 湖南 广东 海南 四川 贵州 云南 陕西 甘肃 青海 台湾 宁夏 新疆 广西 西藏 内蒙古 "
    "深圳 广州 杭州 宁波 成都 武汉 厦门 青岛 大连 济南 南京 苏州 无锡 长沙 合肥 哈尔滨 "
    "呼和浩特 香港 澳门 京津冀 长三角 珠三角 粤港澳 成渝 海南自贸区"
).split()


def allow_concept(name):
    normalized = re.sub(r"\s+", "", name).casefold()
    if any(term in normalized for term in BLOCK_EXCLUSIONS):
        return False
    return all(normalized not in (place, f"{place}板块", f"{place}本地股") for place in REGIONS)


def read_excluded_codes(path):
    codes = set()
    for lineno, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        code = line.partition("#")[0].strip()
        if not code:
            continue
        if not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError(f"{path.name} 第 {lineno} 行应为六位证券代码：{code!r}")
        codes.add(code)
    return frozenset(codes)


def read_concepts(path, directory, preferred, day):
    if path is not None:
        local_tdx(directory)
        frame = parse_concepts(path.read_bytes())
        return frame, "通达信本地文件（日期由导入者提供）"
    cache = directory / f"concept-verified-{day}.json"
    if cache.exists():
        import pandas as pd
        return pd.read_json(cache, dtype={"code": str}), "通达信 7709 当日快照"
    client, frame = connect_tdx(directory, preferred)
    if client is None:
        return None, "通达信 7709 未取得有效概念文件"
    frame.to_json(cache, orient="records", force_ascii=False)
    with suppress(Exception):
        client.close()
    return frame, "通达信 7709 当次快照"


def archive(db_path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS session (day TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS fundamentals
            (day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT, PRIMARY KEY(day, symbol));
        CREATE TABLE IF NOT EXISTS detail
            (day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(day, symbol));
        CREATE TABLE IF NOT EXISTS observation_pool
            (source_day TEXT PRIMARY KEY, target_day TEXT NOT NULL UNIQUE, payload TEXT NOT NULL);
    """)
    return db


def seal_value(number):
    if number is None:
        return None
    encoded = str(int(number)).zfill(6)
    if not re.fullmatch(r"(?:09|10|11|13|14|15)[0-5]\d[0-5]\d", encoded):
        return None
    return f"{encoded[:2]}:{encoded[2:4]}:{encoded[4:]}"


def snapshot_annotations(path, day):
    if path is None:
        return {}
    obj = json.loads(path.read_text(encoding="utf-8"))["data"]
    if str(obj.get("qdate")) != day.strftime("%Y%m%d"):
        LOG.warning("参考涨停池日期不符，已忽略")
        return {}
    return {row["c"]: row for row in obj.get("pool", [])}


def load_quote_folder(path):
    records = {}
    files = [*sorted(path.glob("tencent_all_*.raw")), *sorted(path.glob("qq_pool_current_*.raw"))]
    for file in files:
        for symbol, quote in quote_records(file.read_bytes()):
            if symbol not in records or quote["stamp"] >= records[symbol]["stamp"]:
                records[symbol] = quote
    return records


def valid_close_quote(row, date):
    return row is not None and row["stamp"].startswith(date) and row["stamp"][8:] >= "150000"


def preferred_tdx(value):
    if value is None:
        return None
    host, port = value.rsplit(":", 1)
    return host, int(port)


def historical_streak(history, days, day, symbol, ipo):
    # Today's limit-up has been confirmed by the end-of-day checks.
    count = 1
    for prior in reversed(days[:-1][-14:]):
        if prior <= ipo:
            return count, False
        row = history.get(prior)
        if not row or row.get("tradestatus") not in ("0", "1"):
            return count, True
        if row["tradestatus"] == "0":
            return count, False
        prev, close = decimal(row.get("preclose")), price_tick(decimal(row.get("close")))
        if prev is None or prev <= 0 or close is None or row.get("isST") not in ("0", "1"):
            return count, True
        if row["isST"] == "1" and not growth_board(symbol) and prior < RULE_CHANGE:
            from decimal import Decimal
            upper = price_tick(max(prev + Decimal(".01"), price_tick(prev * Decimal("1.05"))))
        else:
            upper = limit_price(prev, symbol)
        if close != upper:
            return count, False
        # Registration-era IPOs have five sessions without price limits. A
        # pre-listing date ends the streak. Use the full calendar for counting.
        if day.isoformat() >= ipo and sum(ipo <= item <= prior for item in days) <= 5 and ipo >= days[0]:
            return count, False
        count += 1
    return count, count >= 15


def build_groups(industry, concept_frame, active, full_industry=False):
    by_code = {symbol[2:]: symbol for symbol in active}
    members = defaultdict(set)
    for symbol, name in industry.items():
        if name and symbol in active:
            members["industry", name].add(symbol)
    if concept_frame is not None:
        column_name = next((k for k in ("blockname", "name", "block_name") if k in concept_frame), None)
        if column_name is None or "code" not in concept_frame:
            raise ValueError(f"无法识别通达信板块列：{list(concept_frame.columns)}")
        for name, code in concept_frame[[column_name, "code"]].itertuples(index=False, name=None):
            symbol = by_code.get(str(code).zfill(6))
            if symbol and allow_concept(str(name).strip()):
                members["concept", str(name).strip()].add(symbol)

    return [{"kind": kind, "name": name, "symbols": sorted(codes),
             "full": kind == "concept" or full_industry}
            for (kind, name), codes in sorted(members.items())]


def rank_groups(membership, stocks, quotes=None):
    quotes = quotes or {}
    hits = {row["symbol"]: row for row in stocks}
    entries = []
    for group in membership:
        kind, name = group["kind"], group["name"]
        codes = set(group["symbols"])
        matched = codes & hits.keys()
        full_group = group.get("full", kind == "concept")
        if not matched or (kind == "concept" and not allow_concept(name)):
            continue
        items = [hits[code] for code in sorted(matched)]
        lead = min(items, key=lambda row: (-row["streak"], row.get("firstSeal") or "99", -row["amount"], row["symbol"]))
        strength = group_strength(codes, quotes) if full_group else {"average": None, "median": None, "sample": 0, "pure": False}
        entries.append({"key": f"{kind}:{name}", "kind": kind, "name": name, "size": len(codes) if full_group else None,
                        "codes": [row["symbol"] for row in items], "count": len(items),
                        **strength, "pure": strength["pure"] and (kind != "concept" or len(codes) <= 250),
                        "ratio": len(items) / len(codes) if full_group else None,
                        "leader": {"name": lead["name"], "symbol": lead["symbol"], "streak": lead["streak"]},
                        "effective": sum(.5 if row["onePrice"] else 1 for row in items),
                        "height": max(row["streak"] for row in items)})
        for row in items:
            row["groups"].append(f"{kind}:{name}")
    entries.sort(key=lambda group: (group["kind"], not group["pure"], -group["effective"],
                                    -(group["ratio"] or 0), -group["height"], group["name"]))
    return entries


def collect(args, db, excluded_codes, *, historical=False):
    day = args.day or dt.datetime.now(SHANGHAI).date()
    now = dt.datetime.now(SHANGHAI)
    if historical and (day >= now.date() or args.quote_folder is None):
        raise RuntimeError("历史补档需要早于今天的交易日和同日原始快照目录")
    if not historical and day != now.date():
        raise RuntimeError("免费腾讯快照只能刷新当天。历史日期从既有归档查看。")
    if not historical and now.time() < dt.time(15, 15):
        raise RuntimeError("定榜从北京时间 15:15 开始。")

    def read_bao_data():
        nonlocal bs
        bs = bao_connection()
        window = day - dt.timedelta(days=48)
        dates = api_rows(bs.query_trade_dates(start_date=window.isoformat(), end_date=day.isoformat()))
        days = [row["calendar_date"] for row in dates if row["is_trading_day"] == "1"]
        if not days or day.isoformat() != days[-1]:
            raise RuntimeError("所选日期不是 BaoStock 交易日。")
        master = local_rows("master", bs.query_stock_basic)
        basics = {row["code"].replace(".", ""): row for row in master
                  if row["type"] == "1" and market_board(row["code"].replace(".", ""))}
        active = {symbol for symbol, row in basics.items()
                  if row["status"] == "1" and row["ipoDate"] <= day.isoformat() and not row["outDate"]}
        return days, basics, active

    def local_rows(label, query):
        directory = args.db.parent / "provider"
        directory.mkdir(parents=True, exist_ok=True)
        cache = directory / f"bao-{label}-{day}.json"
        if cache.exists():
            return json.loads(cache.read_text(encoding="utf-8"))
        rows = api_rows(query())
        if len(rows) < 5000:
            raise RuntimeError(f"BaoStock {label} 返回范围不足：{len(rows)} 行")
        cache.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return rows

    bs = None
    flags = Counter()
    states = []
    stats = []
    preferred = preferred_tdx(args.tdx)
    td_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    # Keep market data independent from the availability of the optional concept panel.
    td_future = td_executor.submit(read_concepts, args.block_file, args.db.parent / "provider", preferred, day)
    try:
        days, basics, active = read_bao_data()
        industries = {}
        if not active:
            raise RuntimeError("BaoStock 没有返回可交易股票清单。")
        eligible = {symbol for symbol in active if symbol[2:] not in excluded_codes}
        flags["user_excluded"] = len(active) - len(eligible)
        active = eligible
        LOG.info("收盘候选范围 %s 只，按自定义名单排除 %s 只", len(active), flags["user_excluded"])
        raw = fetch_quotes(active) if not args.quote_folder else load_quote_folder(args.quote_folder)
        if args.quote_folder and not historical and len(active - raw.keys()) > 0:
            raw.update(fetch_quotes(active - raw.keys()))
        stamps = day.strftime("%Y%m%d")
        regular = {}
        for symbol in sorted(active):
            row = raw.get(symbol)
            master = basics[symbol]
            if not valid_close_quote(row, stamps):
                flags["quote_missing"] += 1
                continue
            if risky_name(row["name"]):
                flags["risky"] += 1
                continue
            ipo = master.get("ipoDate")
            if not ipo or ipo > day.isoformat():
                flags["listing_unknown"] += 1
                continue
            if ipo >= days[0] and sum(item >= ipo for item in days) <= 5:
                flags["ipo"] += 1
                continue
            if not row["lots"] or row["lots"] <= 0:
                flags["no_trade"] += 1
                continue
            if row["close"] is None or row["upper"] is None or row["previous"] is None or row["previous"] <= 0:
                flags["quote_missing"] += 1
                continue
            if row["close"] > row["upper"]:
                flags["quote_above_limit"] += 1
                continue
            regular[symbol] = row

        annotations = snapshot_annotations(args.reference_pool, day)
        candidates = {symbol: row for symbol, row in regular.items()
                      if row["close"] == row["upper"] or row["close"] == limit_price(row["previous"], symbol)}
        prior_session = db.execute("SELECT payload FROM session WHERE day=?", (day.isoformat(),)).fetchone()
        prior = json.loads(prior_session[0]) if prior_session else {}
        prior_stocks = {item["symbol"]: item for item in prior.get("stocks", [])}
        if historical:
            for code, extra in annotations.items():
                symbol = ("sh" if code.startswith("6") else "sz") + code
                mark = decimal(extra.get("p"))
                if symbol not in candidates and symbol in active and symbol not in regular and mark and not risky_name(extra.get("n")):
                    candidates[symbol] = {"name": extra.get("n") or basics[symbol]["code_name"],
                                          "close": mark / 1000, "upper": mark / 1000, "supplement": True}
        LOG.info("盘后报价 %s 条，进入涨停复核 %s 只", len(raw), len(candidates))
        with suppress(RuntimeError, OSError):
            industries = full_industries(args.db.parent / "provider", day, bs) or {}
        history_start = dt.date.fromisoformat(days[-21])
        start = time.monotonic()

        def reconnect():
            nonlocal bs
            if bs is not None:
                with suppress(Exception):
                    bs.logout()
            bs = bao_connection()

        for index, (symbol, row) in enumerate(candidates.items(), 1):
            try:
                history = day_history(bs, symbol, history_start, day)
            except (RuntimeError, OSError) as error:
                flags["daily_missing"] += 1
                LOG.warning("%s BaoStock 日线暂缺 %s", symbol, str(error))
                try:
                    reconnect()
                except RuntimeError:
                    pass
                continue
            final = history.get(day.isoformat())
            if not final:
                flags["daily_missing"] += 1
                continue
            if final.get("isST") == "1" or final.get("tradestatus") == "0":
                flags["daily_excluded"] += 1
                continue
            if final.get("isST") != "0" or final.get("tradestatus") != "1":
                flags["daily_missing"] += 1
                continue
            ref = decimal(final.get("preclose"))
            close = price_tick(decimal(final.get("close")))
            daily_amount = decimal(final.get("amount"))
            if not ref or ref <= 0 or close is None or not daily_amount or daily_amount <= 0:
                flags["daily_missing"] += 1
                continue
            upper = limit_price(ref, symbol)
            if close != row["close"] or upper != row["upper"]:
                flags["price_disagreement"] += 1
                continue
            if close != upper:
                continue
            report = {}
            try:
                cached = db.execute("SELECT payload FROM fundamentals WHERE day=? AND symbol=?",
                                    (day.isoformat(), symbol)).fetchone()
                report = json.loads(cached[0]) if cached and cached[0] else get_profit(bs, symbol, day, reconnect) or {}
                if report and not cached:
                    with db:
                        db.execute("INSERT OR REPLACE INTO fundamentals VALUES (?,?,?)",
                                   (day.isoformat(), symbol, json.dumps(report, ensure_ascii=False)))
            except (RuntimeError, OSError):
                LOG.warning("%s 财报暂缺，保留已核验涨停", symbol)
                with suppress(RuntimeError, OSError):
                    reconnect()
            profit = decimal(report.get("netProfit"))
            flags["loss"] += int(profit is not None and profit < 0)
            streak, lower_bound = historical_streak(history, days, day, symbol, basics[symbol]["ipoDate"])
            cached_board = annotations.get(symbol[2:], {})
            prior_stock = prior_stocks.get(symbol, {})
            annotation_matches = (
                cached_board.get("p") is not None and price_tick(decimal(cached_board["p"]) / 1000) == close
            )
            hloc = [price_tick(decimal(final.get(field))) for field in ("high", "low", "open")]
            turn = decimal(final.get("turn")) or row.get("turnover")
            seal_amount = decimal(cached_board.get("fund")) if annotation_matches else None
            if seal_amount is None and not growth_board(symbol) and row.get("bid") == close and row.get("bidLots") is not None:
                seal_amount = row["bidLots"] * close * 100
            stats.append({
                "symbol": symbol, "code": symbol[2:], "name": row["name"],
                "market": market_board(symbol), "industry": industries.get(symbol, ""),
                "close": float(close), "upper": float(upper), "change": float((close / ref - 1) * 100),
                "amount": float(daily_amount), "profit": float(profit) if profit is not None else None,
                "report": report.get("statDate"), "published": report.get("pubDate"), "streak": streak, "streakLowerBound": lower_bound,
                "turnover": float(turn) if turn is not None else None,
                "sealAmount": float(seal_amount) if seal_amount is not None else None,
                "evidence": "东方财富同日涨停池 + BaoStock 日线" if row.get("supplement") else "腾讯收盘快照 + BaoStock 日线",
                "onePrice": all(value == upper for value in hloc),
                "firstSeal": seal_value(cached_board.get("fbt")) if annotation_matches else prior_stock.get("firstSeal"),
                "openTimes": cached_board.get("zbc") if annotation_matches else prior_stock.get("openTimes"),
                "groups": [],
            })
            if index % 12 == 0:
                LOG.info("已处理 %s/%s，耗时 %.0f 秒", index, len(candidates), time.monotonic() - start)

        try:
            concept_frame, concept_source = td_future.result(timeout=45)
        except Exception as error:
            concept_frame, concept_source = None, f"通达信板块读取失败（{type(error).__name__}）"
        if historical:
            rebuilt = {row["symbol"] for row in stats}
            preserved = [dict(row, groups=[]) for symbol, row in prior_stocks.items() if symbol not in rebuilt and symbol in active]
            stats.extend(preserved)
            if preserved:
                states.append({"label": "沿用同日旧档已经核验的涨停", "count": len(preserved)})
        active_groups = {symbol for symbol in active if not risky_name((raw.get(symbol) or {}).get("name") or basics[symbol]["code_name"])}
        membership = build_groups(industries, concept_frame, active_groups, full_industry=bool(industries))
        group_rows = rank_groups(membership, stats, regular)
        stats.sort(key=lambda row: (-row["streak"], row["firstSeal"] or "99", -row["amount"], row["code"]))
        expected = len(active)
        dated = sum(valid_close_quote(row, stamps) and code in active for code, row in raw.items())
        exceptions = {
            "quote_missing": "当日报价缺失或字段不全",
            "quote_above_limit": "报价异常高于涨停价",
            "listing_unknown": "上市日期待核验",
            "daily_missing": "候选股当日日线缺失",
            "price_disagreement": "收盘价或涨停价未通过双源核对",
        }
        for key, label in exceptions.items():
            if flags[key]:
                states.append({"label": label, "count": flags[key]})
        if not industries and stats:
            states.append({"label": "BaoStock 行业映射尚未取得", "count": None})
        if concept_frame is None:
            states.append({"label": concept_source, "count": None})
        missing_industry = sum(not row["industry"] for row in stats)
        if missing_industry:
            states.append({"label": "已确认涨停股缺少行业分类", "count": missing_industry})
        return {"schemaVersion": 2, "date": day.isoformat(), "captured": dt.datetime.now(SHANGHAI).isoformat(timespec="seconds"),
                "stocks": stats, "groups": group_rows, "membership": membership, "issues": states,
                "observationQuotes": archive_quotes(regular),
                "coverage": {"expected": expected, "quotes": dated, "candidates": len(candidates),
                             "loss": flags["loss"], "risky": flags["risky"], "ipo": flags["ipo"],
                             "universeExcluded": flags["user_excluded"]},
                "sources": {"quotes": "腾讯收盘快照", "daily": "BaoStock 未复权日线和净利润",
                            "industry": "BaoStock 行业分类", "concept": concept_source,
                            "seals": ("东方财富涨停池归档（补充字段）" if annotations else
                                      prior.get("sources", {}).get("seals", "首封与炸板字段缺少补充源"))}}
    finally:
        td_executor.shutdown(wait=False, cancel_futures=True)
        if bs is not None:
            bs.logout()


def public_session(session, excluded_codes):
    stocks = [dict(row, groups=[]) for row in session["stocks"] if row["code"] not in excluded_codes]
    membership = [dict(group, symbols=[symbol for symbol in group["symbols"] if symbol[2:] not in excluded_codes])
                  for group in session["membership"]]
    public = {key: item for key, item in session.items() if key not in ("membership", "observationQuotes")}
    public["stocks"] = stocks
    public["groups"] = rank_groups(membership, stocks, session.get("observationQuotes"))
    if session.get("schemaVersion", 1) < 2:
        public["issues"] = [*session["issues"], {"label": "旧版归档曾排除亏损股和科创板，覆盖待补", "count": None}]
    public["coverage"] = dict(session["coverage"], exclusionListSize=len(excluded_codes),
                              excludedArchivedHits=len(session["stocks"]) - len(stocks))
    return public


def render_page(db, excluded_codes, *, service=False):
    sessions = [json.loads(payload) for (payload,) in db.execute("SELECT payload FROM session ORDER BY day DESC")]
    public = [public_session(session, excluded_codes) for session in sessions]
    for session in public:
        session["observation"] = read_pool(db, excluded_codes, source=session["date"])
        symbols = {row["symbol"] for row in session["stocks"]}
        symbols.update(row["symbol"] for row in (session["observation"] or {}).get("stocks", []))
        session["details"] = {symbol: json.loads(payload) for symbol, payload in db.execute(
            "SELECT symbol,payload FROM detail WHERE day=?", (session["date"],)
        ) if symbol in symbols}
    payload = json.dumps(public, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    template = (HERE / "view.html").read_text(encoding="utf-8")
    template = template.replace("<!--STYLE-->", (HERE / "dashboard.css").read_text(encoding="utf-8"))
    template = template.replace("<!--CLOUD_SCRIPT-->", (HERE / "industry-cloud.js").read_text(encoding="utf-8"))
    template = template.replace("<!--CHART_SCRIPT-->", (HERE / "stock-chart.js").read_text(encoding="utf-8"))
    template = template.replace("<!--WATCH_SCRIPT-->", (HERE / "watch.js").read_text(encoding="utf-8"))
    template = template.replace("<!--WORKBENCH_SCRIPT-->", (HERE / "workbench.js").read_text(encoding="utf-8") if (HERE / "workbench.js").exists() else "")
    template = template.replace("<!--SPRITE_VIEW-->", (HERE / "sprite_view.html").read_text(encoding="utf-8") if service else "")
    return template.replace("<!--DATA-->", payload).replace("<!--SERVED-->", "true" if service else "false")


def render(db, output, excluded_codes):
    temporary = output.with_suffix(".html.tmp")
    temporary.write_text(render_page(db, excluded_codes), encoding="utf-8")
    temporary.replace(output)


def pool_quotes(session, quote_folder, provider):
    if quote_folder is None:
        return session.get("observationQuotes", {})
    date = session["date"]
    stamp = date.replace("-", "")
    path = provider / f"bao-master-{date}.json"
    if not path.exists():
        raise RuntimeError("还原历史观察池需要同日 BaoStock 股票主档")
    records = json.loads(path.read_text(encoding="utf-8"))
    listed = {row["code"].replace(".", "") for row in records if row["type"] == "1" and row["status"] == "1"
              and row["ipoDate"] and row["ipoDate"] <= date and not row["outDate"]}
    quotes = load_quote_folder(quote_folder)
    return archive_quotes({symbol: row for symbol, row in quotes.items() if symbol in listed and market_board(symbol)
                           and valid_close_quote(row, stamp) and row["lots"] and row["lots"] > 0 and not risky_name(row["name"])})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("refresh", "backfill", "render", "details", "push", "watch", "watch-export"))
    parser.add_argument("--db", type=Path, default=HERE / "data" / "market.sqlite3")
    parser.add_argument("--output", type=Path, default=HERE / "index.html")
    date_options = parser.add_mutually_exclusive_group()
    date_options.add_argument("--day", type=dt.date.fromisoformat)
    date_options.add_argument("--target-day", type=dt.date.fromisoformat, help="按盯盘交易日导出观察池")
    parser.add_argument("--block-file", type=Path)
    parser.add_argument("--tdx", help="指定已验证的通达信地址，例如 IP:7709")
    parser.add_argument("--reference-pool", type=Path, help="同日涨停池已归档的 JSON")
    parser.add_argument("--quote-folder", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--refresh-feeds", action="store_true", help="重新读取当日资讯")
    parser.add_argument("--skip-details", action="store_true", help="仅更新涨停榜")
    parser.add_argument("--exclude-loss", action=argparse.BooleanOptionalAction, default=None, help="仅在观察池剔除亏损股")
    parser.add_argument("--exclude-star", action=argparse.BooleanOptionalAction, default=None, help="仅在观察池剔除科创板")
    parser.add_argument("--dry-run", type=Path, help="将飞书卡片保存为 JSON 以便预览")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    excluded_codes = read_excluded_codes(EXCLUDED_STOCKS)
    db = archive(args.db)
    try:
        if args.command == "watch-export":
            pool = read_pool(db, excluded_codes, source=args.day.isoformat() if args.day else None,
                             target=args.target_day.isoformat() if args.target_day else None)
            if pool is None:
                raise RuntimeError("没有该交易日已归档的观察池")
            print(json.dumps(pool, ensure_ascii=False, indent=2))
            return
        if args.command in ("refresh", "backfill"):
            session = collect(args, db, excluded_codes, historical=args.command == "backfill")
            db.execute("INSERT OR REPLACE INTO session VALUES(?,?)",
                       (session["date"], json.dumps(session, ensure_ascii=False)))
            db.commit()
            LOG.info("归档 %s：核验涨停 %s 只、行业及概念 %s 个，%s 项覆盖提示",
                     session["date"], len(session["stocks"]), len(session["groups"]), len(session["issues"]))
        elif args.command in ("details", "push", "watch"):
            if args.day is None:
                record = db.execute("SELECT payload FROM session ORDER BY day DESC LIMIT 1").fetchone()
            else:
                record = db.execute("SELECT payload FROM session WHERE day=?", (args.day.isoformat(),)).fetchone()
            if record is None:
                raise RuntimeError("请先生成对应交易日的涨停归档。")
            session = json.loads(record[0])
        if args.command in ("refresh", "watch"):
            provider = args.db.parent / "provider"
            quotes = pool_quotes(session, args.quote_folder if args.command == "watch" else None, provider)
            if args.command == "watch" and not quotes:
                raise RuntimeError("缺少同日收盘快照。历史归档可通过 --quote-folder 导入")
            try:
                config = read_settings(args.db)
                session = dict(session, membership=[group for group in session["membership"]
                               if group["kind"] != "concept" or allow_concept(group["name"])])
                generate_pool(db, session, quotes, provider, excluded_codes,
                              imported=args.command == "watch" and args.quote_folder is not None,
                              preferred=preferred_tdx(args.tdx),
                              exclude_loss=args.exclude_loss if args.exclude_loss is not None else config.get("excludeLoss") is True,
                              exclude_star=args.exclude_star if args.exclude_star is not None else config.get("excludeStar") is True)
            except (RuntimeError, OSError) as error:
                if args.command == "watch":
                    raise
                LOG.warning("涨停榜已归档，观察池暂未生成：%s", error)
        if args.command in ("details", "refresh", "watch") and not args.skip_details:
            from stock_details import extend_details

            public = public_session(session, excluded_codes)
            public["observation"] = read_pool(db, excluded_codes, source=session["date"])
            extend_details(db, public, refresh_feeds=args.refresh_feeds)
        if (HERE / "view.html").exists():
            render(db, args.output, excluded_codes)
        if args.command in ("refresh", "push"):
            from notify import configuration, push_summary, sending_enabled

            config = configuration(args.db) if not args.dry_run else (None, "")
            if args.dry_run or (sending_enabled(args.db) and config[0]):
                push_summary(db, public_session(session, excluded_codes),
                             read_pool(db, excluded_codes, source=session["date"]), args.dry_run, config=config)
            elif args.command == "push":
                LOG.info("飞书实发关闭或未配置，使用 --dry-run 可生成预览")
    finally:
        db.close()


if __name__ == "__main__":
    main()
