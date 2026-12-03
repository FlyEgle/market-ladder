"""Collect, archive, and render the after-close A-share limit-up dashboard."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import fcntl
import json
import logging
import re
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, nullcontext, suppress
from pathlib import Path

import requests
from db_config import connect_sqlite

from market_data import (
    SHANGHAI, api_rows, bao_connection, connect_tdx, day_history, decimal, fetch_quotes,
    growth_board, limit_price, local_tdx, market_board, parse_concepts, price_tick, quote_records, risky_name, snapshot_bar,
)
from observation import archive_quotes, full_industries, generate_pool, group_strength, read_pool, strong_quote
from research import cap_rows, index_archive, leaderboard, market_pulse, matching_quotes, pct_change, risks, seat_flow_labels
from seat_registry import KIND_LABELS, alias_styles, aliases_by_key, annotated_stocks, catalogue, init_seats, record_seats, sync_aliases

HERE = Path(__file__).resolve().parent
EXCLUDED_STOCKS = HERE / "excluded_stocks.txt"
LOG = logging.getLogger("dashboard")
RULE_CHANGE = "2026-07-06"
MIN_CLOSE_COVERAGE = .95
CLOSE_PROBE_TIMEOUT = 12


class ArchiveDeferred(RuntimeError):
    pass


class NonTradingDay(RuntimeError):
    pass


def close_disagreements_exceeded(count, candidates):
    return count >= 5 or count * 20 > candidates


def report_refresh(args, message):
    path = getattr(args, "progress_file", None)
    if path is None:
        return
    try:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"message": message}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        LOG.debug("无法写入刷新进度")


@contextmanager
def archive_lock(path):
    with path.with_suffix(".archive.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ArchiveDeferred("已有归档任务运行") from None
        yield


def close_snapshot(directory, universe, day):
    cache = directory / f"tencent-close-{day}.json"
    stamp = day.strftime("%Y%m%d")
    try:
        modified = cache.stat().st_mtime
        archived = json.loads(cache.read_text(encoding="utf-8"))
        quotes = {symbol: {key: value if key in ("stamp", "name") else decimal(value)
                          for key, value in row.items()} for symbol, row in archived.items()
                  if symbol in universe and valid_close_quote(row, stamp)}
    except (OSError, AttributeError, TypeError, ValueError, KeyError):
        quotes = {}
        modified = 0
    if len(quotes) == len(universe) or (len(quotes) >= len(universe) * MIN_CLOSE_COVERAGE
            and time.time() - modified < 600):
        return quotes
    quotes.update({symbol: row for symbol, row in fetch_quotes(universe - quotes.keys()).items()
                   if symbol in universe and valid_close_quote(row, stamp)})
    if quotes:
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps(quotes, ensure_ascii=False, default=str), encoding="utf-8")
        tmp.replace(cache)
    return quotes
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


def prior_concepts(directory, day):
    import pandas as pd

    for cache in sorted(directory.glob("concept-verified-*.json"), reverse=True):
        try:
            observed = dt.date.fromisoformat(cache.stem.removeprefix("concept-verified-"))
            if observed >= day:
                continue
            frame = pd.read_json(cache, dtype={"code": str})
            if not frame.empty and {"blockname", "code"} <= set(frame.columns) and frame["code"].str.fullmatch(r"[0-9]{6}").all():
                return frame, observed.isoformat()
        except (OSError, ValueError, AttributeError):
            continue
    return None, None


def archive(db_path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = connect_sqlite(db_path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS session (day TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS fundamentals
            (day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT, PRIMARY KEY(day, symbol));
        CREATE TABLE IF NOT EXISTS detail
            (day TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(day, symbol));
        CREATE TABLE IF NOT EXISTS observation_pool
            (source_day TEXT PRIMARY KEY, target_day TEXT NOT NULL UNIQUE, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS watch_adjustment (
            target_day TEXT NOT NULL, symbol TEXT NOT NULL, action TEXT NOT NULL, payload TEXT,
            PRIMARY KEY(target_day,symbol)
        );
    """)
    init_seats(db)
    return db


def seal_value(number):
    if number is None:
        return None
    encoded = str(int(number)).zfill(6)
    if not re.fullmatch(r"(?:09|10|11|13|14|15)[0-5]\d[0-5]\d", encoded):
        return None
    return f"{encoded[:2]}:{encoded[2:4]}:{encoded[4:]}"


def pool_annotations(payload, day):
    obj = payload.get("data")
    if not isinstance(obj, dict) or str(obj.get("qdate")) != day.strftime("%Y%m%d"):
        LOG.warning("参考涨停池日期不符，已忽略")
        return {}
    rows = obj.get("pool")
    return {row["c"]: row for row in rows if isinstance(row, dict) and "c" in row} if isinstance(rows, list) else {}


def snapshot_annotations(path, day):
    return pool_annotations(json.loads(path.read_text(encoding="utf-8")), day) if path is not None else {}


def current_annotations(directory, day):
    cache = directory / f"east-pool-{day}.json"
    try:
        if cache.exists():
            return snapshot_annotations(cache, day)
        response = requests.get("https://push2ex.eastmoney.com/getTopicZTPool",
            params={"ut":"7eea3edcaed734bea9cbfc24409ed989", "dpt":"wz.ztzt", "Pageindex":0,
                    "pagesize":1000, "sort":"fbt:asc", "date":day.strftime("%Y%m%d")},
            headers={"Referer":"https://quote.eastmoney.com/ztb/detail"}, timeout=(2, 4))
        response.raise_for_status()
        payload = response.json()
        notes = pool_annotations(payload, day)
        if notes:
            cache.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return notes
    except (OSError, AttributeError, ValueError, TypeError, requests.RequestException) as error:
        LOG.info("盘后参考涨停池暂缺，继续核验主榜：%s", type(error).__name__)
        return {}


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
            raise NonTradingDay("所选日期不是 BaoStock 交易日。")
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
    td_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    # Keep market data independent from the availability of the optional concept panel.
    td_future = td_executor.submit(read_concepts, args.block_file, args.db.parent / "provider", preferred, day)
    try:
        report_refresh(args, "正在读取交易日历和股票名单")
        days, basics, active = read_bao_data()
        industries = {}
        if not active:
            raise RuntimeError("BaoStock 没有返回可交易股票清单。")
        market_universe = active
        eligible = {symbol for symbol in active if symbol[2:] not in excluded_codes}
        flags["user_excluded"] = len(active) - len(eligible)
        active = eligible
        LOG.info("收盘候选范围 %s 只，按自定义名单排除 %s 只", len(active), flags["user_excluded"])
        report_refresh(args, "正在读取当日腾讯收盘快照")
        raw = (close_snapshot(args.db.parent / "provider", market_universe, day)
               if not args.quote_folder else load_quote_folder(args.quote_folder))
        if args.quote_folder and not historical and len(market_universe - raw.keys()) > 0:
            raw.update(fetch_quotes(market_universe - raw.keys()))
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
            if row["lots"] is None or row["lots"] < 0:
                flags["quote_invalid"] += 1
                continue
            if row["lots"] == 0:
                flags["no_trade"] += 1
                continue
            if row["close"] is None or row["upper"] is None or row["previous"] is None or row["previous"] <= 0:
                flags["quote_invalid"] += 1
                continue
            if row["close"] > row["upper"]:
                flags["quote_above_limit"] += 1
                continue
            regular[symbol] = row

        expected = len(active)
        dated = sum(valid_close_quote(raw.get(symbol), stamps) for symbol in active)
        usable = dated - flags["quote_invalid"] - flags["quote_above_limit"] - flags["listing_unknown"]
        if not historical and (not expected or usable < MIN_CLOSE_COVERAGE * expected):
            raise ArchiveDeferred(f"有效收盘报价仅 {usable}/{expected}，不足 {MIN_CLOSE_COVERAGE:.0%}，等待数据补齐")

        annotations = snapshot_annotations(args.reference_pool, day)
        if not annotations and not historical and args.reference_pool is None:
            annotations = current_annotations(args.db.parent / "provider", day)
        candidates = {symbol: row for symbol, row in regular.items()
                      if row["close"] == row["upper"] or row["close"] == limit_price(row["previous"], symbol)}
        prior_session = db.execute("SELECT payload FROM session WHERE day=?", (day.isoformat(),)).fetchone()
        prior = json.loads(prior_session[0]) if prior_session else {}
        prior_stocks = {item["symbol"]: item for item in prior.get("stocks", [])}
        if not historical:
            missing_prior = {symbol for symbol in prior_stocks.keys() & active
                             if symbol not in regular and not (valid_close_quote(raw.get(symbol), stamps)
                                     and risky_name(raw[symbol].get("name")))}
            if missing_prior:
                raise ArchiveDeferred(f"{len(missing_prior)} 只同日已核验涨停缺少新报价，保留上一版归档")
        if historical:
            for code, extra in annotations.items():
                symbol = ("sh" if code.startswith("6") else "sz") + code
                mark = decimal(extra.get("p"))
                if symbol not in candidates and symbol in active and symbol not in regular and mark and not risky_name(extra.get("n")):
                    candidates[symbol] = {"name": extra.get("n") or basics[symbol]["code_name"],
                                          "close": mark / 1000, "upper": mark / 1000, "supplement": True}
        LOG.info("盘后报价 %s 条，进入涨停复核 %s 只", len(raw), len(candidates))
        report_refresh(args, f"已获取 {len(raw):,} 条收盘快照，正在核验 {len(candidates)} 只涨停候选")
        with suppress(RuntimeError, OSError):
            industries = full_industries(args.db.parent / "provider", day, bs) or {}
        history_start = dt.date.fromisoformat(days[-21])
        start = time.monotonic()
        close_probe = None
        fallback_stocks = set()
        price_conflicts = {}
        verifying = getattr(args, "verify_close", False) or (prior.get("publishComplete") and not prior.get("provisional"))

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
                LOG.warning("%s BaoStock 日线暂缺 %s", symbol, str(error))
                history = {}
                with suppress(RuntimeError, OSError):
                    reconnect()
            final = history.get(day.isoformat())
            from_snapshot = not final and not historical and not verifying
            if from_snapshot:
                final = snapshot_bar(row, day)
                if final and close_probe is None:
                    from sprite_feeds import tdx_close_quotes
                    close_probe = td_executor.submit(tdx_close_quotes, args.db.parent / "provider", preferred, set(candidates))
            if not final:
                flags["daily_missing"] += 1
                if not historical and flags["daily_missing"] >= 3 and not stats:
                    raise ArchiveDeferred(f"已收 {len(raw):,} 条腾讯快照，BaoStock 当日日线尚未齐备，继续显示上一版")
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
                price_conflicts[symbol] = "腾讯与 BaoStock 或本地涨停价不符"
                continue
            if close != upper:
                continue
            cached = db.execute("SELECT payload FROM fundamentals WHERE day=? AND symbol=?",
                                (day.isoformat(), symbol)).fetchone()
            report = json.loads(cached[0]) if cached and cached[0] else {}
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
            if seal_amount is None and not symbol.startswith("sh688") and row.get("bid") == close and row.get("bidLots") is not None:
                seal_amount = row["bidLots"] * close * 100
            stats.append({
                "symbol": symbol, "code": symbol[2:], "name": row["name"],
                "market": market_board(symbol), "industry": industries.get(symbol, ""),
                "close": float(close), "upper": float(upper), "change": float((close / ref - 1) * 100),
                "amount": float(daily_amount), "profit": float(profit) if profit is not None else None,
                "report": report.get("statDate"), "published": report.get("pubDate"), "streak": streak, "streakLowerBound": lower_bound,
                "turnover": float(turn) if turn is not None else None,
                "sealAmount": float(seal_amount) if seal_amount is not None else None,
                "floatCap": float(value) if (value := (row.get("floatCap") or
                           (decimal(cached_board.get("ltsz")) if annotation_matches else None))) is not None else None,
                "evidence": "腾讯单源初版，17:30 后可复核" if from_snapshot else
                            "东方财富同日涨停池 + BaoStock 日线" if row.get("supplement") else "腾讯收盘快照 + BaoStock 日线",
                "onePrice": all(value == upper for value in hloc),
                "firstSeal": seal_value(cached_board.get("fbt")) if annotation_matches else prior_stock.get("firstSeal"),
                "openTimes": cached_board.get("zbc") if annotation_matches else prior_stock.get("openTimes"),
                "groups": [],
            })
            if from_snapshot:
                fallback_stocks.add(symbol)
            if index % 12 == 0:
                LOG.info("已处理 %s/%s，耗时 %.0f 秒", index, len(candidates), time.monotonic() - start)
                report_refresh(args, f"正在复核涨停候选，已处理 {index}/{len(candidates)} 只")

        if close_probe is not None:
            try:
                compared = close_probe.result(timeout=CLOSE_PROBE_TIMEOUT)
            except (TimeoutError, OSError, RuntimeError):
                compared = {}
            for stock in stats:
                symbol = stock["symbol"]
                if symbol not in fallback_stocks or symbol not in compared:
                    continue
                close, reference = compared[symbol]
                if price_tick(close) == raw[symbol]["close"] and price_tick(reference) == raw[symbol]["previous"]:
                    stock["evidence"] = "腾讯收盘快照 + 通达信收盘快照"
                    flags["tdx_verified"] += 1
                else:
                    price_conflicts[symbol] = "通达信与腾讯收盘价或前收不符"
        try:
            concept_frame, concept_source = td_future.result(timeout=45)
        except Exception as error:
            concept_frame, concept_source = None, f"通达信板块读取失败（{type(error).__name__}）"
        if concept_frame is None:
            concept_frame, observed = prior_concepts(args.db.parent / "provider", day)
            if observed:
                concept_source = f"{concept_source}，暂用 {observed} 成分快照"
            states.append({"label": concept_source, "count": None})
        if historical:
            rebuilt = {row["symbol"] for row in stats}
            preserved = [dict(row, groups=[]) for symbol, row in prior_stocks.items() if symbol not in rebuilt and symbol in active]
            stats.extend(preserved)
            if preserved:
                states.append({"label": "沿用同日旧档已经核验的涨停", "count": len(preserved)})
            if prior_stocks and dated < prior.get("coverage", {}).get("quotes", 0):
                raise ArchiveDeferred("本次历史补档的报价覆盖低于已有归档")
        else:
            unresolved = len(price_conflicts)
            if flags["daily_missing"] or (unresolved and (verifying or close_disagreements_exceeded(unresolved, len(candidates)))):
                raise ArchiveDeferred(f"{flags['daily_missing'] + unresolved} 只涨停候选的收盘数据仍待双源核验")
            if price_conflicts:
                stats = [stock for stock in stats if stock["symbol"] not in price_conflicts]
                if not stats:
                    raise ArchiveDeferred("存在收盘价分歧且没有可定榜个股，保留上一版归档")
                states.append({"label": "初版个股待复核 " + "、".join(
                    f"{symbol[2:]} {candidates[symbol]['name']}" for symbol in sorted(price_conflicts)),
                    "count": unresolved})
        if fallback_stocks:
            sources = f"{len(fallback_stocks)} 只使用腾讯当日快照，通达信交叉核对 {flags['tdx_verified']} 只"
            states.append({"label": f"收盘初版：{sources}，17:30 后使用 BaoStock 复核", "count": None})
        active_groups = {symbol for symbol in active if not risky_name((raw.get(symbol) or {}).get("name") or basics[symbol]["code_name"])}
        membership = build_groups(industries, concept_frame, active_groups, full_industry=bool(industries))
        group_rows = rank_groups(membership, stats, regular)
        stats.sort(key=lambda row: (-row["streak"], row["firstSeal"] or "99", -row["amount"], row["code"]))
        exceptions = {
            "quote_missing": "当日报价缺失",
            "quote_invalid": "当日报价字段不全",
            "quote_above_limit": "报价异常高于涨停价",
            "listing_unknown": "上市日期待核验",
            "daily_missing": "候选股当日日线缺失",
        }
        for key, label in exceptions.items():
            if flags[key]:
                states.append({"label": label, "count": flags[key]})
        if not industries and stats:
            states.append({"label": "BaoStock 行业映射尚未取得", "count": None})
        missing_industry = sum(not row["industry"] for row in stats)
        if missing_industry:
            states.append({"label": "已确认涨停股缺少行业分类", "count": missing_industry})
        session = {"schemaVersion": 3, "date": day.isoformat(), "captured": dt.datetime.now(SHANGHAI).isoformat(timespec="seconds"),
                "provisional": bool(fallback_stocks or (price_conflicts and not historical)),
                "pendingClose": [{"symbol": symbol, "name": candidates[symbol]["name"], "reason": reason}
                                 for symbol, reason in sorted(price_conflicts.items())],
                "stocks": stats, "groups": group_rows, "membership": membership, "issues": states,
                "observationQuotes": archive_quotes({symbol: row for symbol, row in regular.items() if symbol not in price_conflicts}),
                "coverage": {"expected": expected, "quotes": dated, "usableQuotes": usable,
                             "candidates": len(candidates), "snapshotDaily": len(fallback_stocks), "tdxVerified": flags["tdx_verified"],
                             "loss": flags["loss"], "risky": flags["risky"], "ipo": flags["ipo"],
                             "universeExcluded": flags["user_excluded"]},
                "sources": {"quotes": "腾讯收盘快照", "daily": "历史 BaoStock / 当日腾讯快照" if fallback_stocks else "BaoStock 未复权日线及 ST 状态",
                            "industry": "BaoStock 行业分类", "concept": concept_source,
                            "seals": ("东方财富同日涨停池（补充字段）" if annotations else
                                      prior.get("sources", {}).get("seals", "首封与炸板字段缺少补充源"))}}
        if len(days) >= 2:
            session["previousDate"] = days[-2]
        session["marketQuotes"] = matching_quotes(raw, market_universe, day.isoformat())
        session["marketExpected"] = len(market_universe)
        report_refresh(args, "涨停价已复核，正在汇总板块、龙虎榜和风险信息")
        return enrich_review(db, session, bs, args.previous_pool, excluded_codes)
    finally:
        td_executor.shutdown(wait=False, cancel_futures=True)
        if bs is not None:
            with suppress(OSError, RuntimeError):
                bs.logout()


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
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
        seatwork = workers.submit(leaderboard, day, [stock["code"] for stock in [*eligible.values(), *caps]])
        risk_check = risks(db, day, eligible.values())
        seat_info, missing = seatwork.result()
    previous_seats = db.execute("SELECT payload FROM session WHERE day=?", (session["date"],)).fetchone()
    archived_seats = json.loads(previous_seats[0]).get("lhb", {}) if previous_seats else {}
    if not seat_info:
        seat_info = archived_seats
        if seat_info and missing:
            missing += "，沿用同日归档"
    else:
        for code, entry in seat_info.items():
            previous_entry = archived_seats.get(code, {})
            if not entry.get("seatChecked") and previous_entry.get("seatChecked"):
                seat_info[code] = {**previous_entry, **entry, **{field: previous_entry[field]
                                   for field in ("seatChecked", "institutionNet", "signals", "tags", "seatReports") if field in previous_entry}}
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
    if response["riskExpected"] > response["riskChecked"]:
        session["issues"].append({"label":"扫雷公告/通达信覆盖缺口", "count":response["riskExpected"]-response["riskChecked"]})
    if session["pulse"]["change"] is None:
        session["issues"].append({"label":"沪深成交额缺少可比全市场样本，较前日变化暂缺", "count":None})
    session["sources"] = {**session["sources"], "seats":"adata 龙虎榜与活跃营业部名单",
                          "risk":"公司公告 / adata 通达信扫雷按日期核验"}
    return session


def public_seat_board(session, excluded_codes):
    market = session.get("marketQuotes") or session.get("observationQuotes", {})
    blocked = {symbol for symbol, evidence in session.get("risk", {}).items() if evidence["excluded"]}
    rows = []
    for code, entry in session.get("lhb", {}).items():
        symbol = ("sh" if code.startswith("6") else "sz") + code
        quote = market.get(symbol, {})
        name = quote.get("name") or entry.get("name") or code
        if not market_board(symbol) or code in excluded_codes or symbol in blocked or risky_name(name):
            continue
        report = (entry.get("reports") or [{}])[0]
        rows.append({"symbol": symbol, "code": code, "name": name, "market": market_board(symbol),
                     "close": float(value) if (value := decimal(quote.get("close"))) is not None else report.get("close"),
                     "change": pct_change(quote) if quote else report.get("change"),
                     "net": report.get("net"), "lhb": entry})
    return sorted(rows, key=lambda row: (row["net"] is None, -(row["net"] or 0), row["code"]))


def public_session(session, excluded_codes):
    stocks = [dict(row, groups=[]) for row in session["stocks"] if row["code"] not in excluded_codes]
    blocked = {symbol for symbol,evidence in session.get("risk", {}).items() if evidence["excluded"]}
    membership = [dict(group, symbols=[symbol for symbol in group["symbols"] if symbol[2:] not in excluded_codes and symbol not in blocked])
                  for group in session["membership"]]
    public = {key: item for key, item in session.items() if key not in ("membership", "observationQuotes", "marketQuotes", "lhb", "risk")}
    public["stocks"] = stocks
    public["seatBoard"] = public_seat_board(session, excluded_codes)
    public["groups"] = rank_groups(membership, stocks, {symbol: row for symbol,row in session.get("observationQuotes", {}).items() if symbol not in blocked})
    if session.get("schemaVersion", 1) < 2:
        public["issues"] = [*session["issues"], {"label": "旧版归档曾排除亏损股和科创板，覆盖待补", "count": None}]
    public["coverage"] = dict(session["coverage"], exclusionListSize=len(excluded_codes),
                              excludedArchivedHits=len(session["stocks"]) - len(stocks))
    return public


def render_page(db, excluded_codes, *, service=False):
    from stock_details import detail_candidates

    sessions = [json.loads(payload) for (payload,) in db.execute("SELECT payload FROM session ORDER BY day DESC")]
    public = [public_session(session, excluded_codes) for session in sessions]
    aliases = aliases_by_key(db)
    for session in public:
        annotated_stocks(session["seatBoard"], aliases)
        session["observation"] = read_pool(db, excluded_codes, source=session["date"])
        symbols = detail_candidates(session).keys()
        session["details"] = {symbol: json.loads(payload) for symbol, payload in db.execute(
            "SELECT symbol,payload FROM detail WHERE day=?", (session["date"],)
        ) if symbol in symbols}
    payload = json.dumps(public, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    seats = json.dumps({"kinds": KIND_LABELS, "rows": catalogue(db, excluded_codes)}, ensure_ascii=False,
                       separators=(",", ":")).replace("<", "\\u003c")
    template = (HERE / "view.html").read_text(encoding="utf-8")
    template = template.replace("<!--STYLE-->", (HERE / "dashboard.css").read_text(encoding="utf-8"))
    template = template.replace("<!--CLOUD_SCRIPT-->", (HERE / "industry-cloud.js").read_text(encoding="utf-8"))
    template = template.replace("<!--CHART_SCRIPT-->", (HERE / "stock-chart.js").read_text(encoding="utf-8"))
    template = template.replace("<!--WATCH_SCRIPT-->", (HERE / "watch.js").read_text(encoding="utf-8"))
    template = template.replace("<!--RESEARCH_SCRIPT-->", (HERE / "review.js").read_text(encoding="utf-8"))
    template = template.replace("<!--WORKBENCH_SCRIPT-->", (HERE / "workbench.js").read_text(encoding="utf-8") if (HERE / "workbench.js").exists() else "")
    template = template.replace("<!--CATALYST_SCRIPT-->", (HERE / "catalyst.js").read_text(encoding="utf-8"))
    template = template.replace("<!--SPRITE_VIEW-->", (HERE / "sprite_view.html").read_text(encoding="utf-8") if service else "")
    return template.replace("<!--DATA-->", payload).replace("<!--SEAT_DATA-->", seats).replace("<!--SERVED-->", "true" if service else "false")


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
    parser.add_argument("command", choices=("refresh", "backfill", "render", "details", "push", "watch", "watch-export", "seats-rebuild"))
    parser.add_argument("--db", type=Path, default=HERE / "data" / "market.sqlite3")
    parser.add_argument("--output", type=Path, default=HERE / "index.html")
    date_options = parser.add_mutually_exclusive_group()
    date_options.add_argument("--day", type=dt.date.fromisoformat)
    date_options.add_argument("--target-day", type=dt.date.fromisoformat, help="按盯盘交易日导出观察池")
    parser.add_argument("--block-file", type=Path)
    parser.add_argument("--tdx", help="指定已验证的通达信地址，例如 IP:7709")
    parser.add_argument("--reference-pool", type=Path, help="同日涨停池已归档的 JSON")
    parser.add_argument("--previous-pool", type=Path, help="补档时用于溢价对比的前一交易日同源涨停池 JSON")
    parser.add_argument("--quote-folder", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--refresh-feeds", action="store_true", help="重新读取当日资讯")
    parser.add_argument("--skip-details", action="store_true", help="仅更新涨停榜")
    parser.add_argument("--dry-run", type=Path, help="将飞书卡片保存为 JSON 以便预览")
    parser.add_argument("--progress-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--verify-close", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    excluded_codes = read_excluded_codes(EXCLUDED_STOCKS)
    args.db.parent.mkdir(parents=True, exist_ok=True)
    writes_archive = args.command in ("refresh", "backfill", "watch", "push", "render", "seats-rebuild")
    try:
        with archive_lock(args.db) if writes_archive else nullcontext():
            detail_job = run_command(args, excluded_codes)
        if detail_job:
            from stock_details import extend_details

            public, quotes = detail_job
            try:
                with archive_lock(args.db.with_suffix(".details.sqlite3")), closing(archive(args.db)) as db:
                    extend_details(db, public, refresh_feeds=args.refresh_feeds, close_quotes=quotes)
                with suppress(ArchiveDeferred), archive_lock(args.db), closing(archive(args.db)) as db:
                    if (HERE / "view.html").exists():
                        render(db, args.output, excluded_codes)
            except (RuntimeError, OSError, sqlite3.Error, ValueError) as error:
                if args.command == "details":
                    raise
                LOG.warning("个股详情补档失败：%s", type(error).__name__)
    except (ArchiveDeferred, NonTradingDay) as error:
        report_refresh(args, str(error))
        raise


def run_command(args, excluded_codes):
    db = archive(args.db)
    try:
        if args.command in ("refresh", "backfill", "seats-rebuild"):
            sync_aliases(db)
        if args.command == "seats-rebuild":
            styles = alias_styles()
            with db:
                for day, payload in db.execute("SELECT day,payload FROM session ORDER BY day").fetchall():
                    saved = json.loads(payload)
                    seats = saved.get("lhb", {})
                    for entry in seats.values():
                        if entry.get("seatReports"):
                            entry.update(seat_flow_labels(entry["seatReports"], styles))
                    for row in [*saved["stocks"], *saved.get("capacity", [])]:
                        if row["code"] in seats:
                            row["lhb"] = seats[row["code"]]
                    db.execute("UPDATE session SET payload=? WHERE day=?", (json.dumps(saved, ensure_ascii=False), day))
                    old_pool = db.execute("SELECT payload FROM observation_pool WHERE source_day=?", (day,)).fetchone()
                    if old_pool:
                        saved_pool = json.loads(old_pool[0])
                        for row in saved_pool["stocks"]:
                            row["lhb"] = seats.get(row["code"], row.get("lhb"))
                        db.execute("UPDATE observation_pool SET payload=? WHERE source_day=?",
                                   (json.dumps(saved_pool, ensure_ascii=False), day))
                    record_seats(db, day, public_seat_board(saved, excluded_codes))
            render(db, args.output, excluded_codes)
            return
        if args.command == "watch-export":
            pool = read_pool(db, excluded_codes, source=args.day.isoformat() if args.day else None,
                             target=args.target_day.isoformat() if args.target_day else None)
            if pool is None:
                raise RuntimeError("没有该交易日已归档的观察池")
            print(json.dumps(pool, ensure_ascii=False, indent=2))
            return
        if args.command in ("refresh", "backfill"):
            session = collect(args, db, excluded_codes, historical=args.command == "backfill")
        elif args.command in ("details", "push", "watch"):
            if args.day is None:
                record = db.execute("SELECT payload FROM session ORDER BY day DESC LIMIT 1").fetchone()
            else:
                record = db.execute("SELECT payload FROM session WHERE day=?", (args.day.isoformat(),)).fetchone()
            if record is None:
                raise RuntimeError("请先生成对应交易日的涨停归档。")
            session = json.loads(record[0])
        pool = None
        if args.command in ("refresh", "watch"):
            report_refresh(args, "正在生成次日观察池")
            provider = args.db.parent / "provider"
            quotes = pool_quotes(session, args.quote_folder if args.command == "watch" else None, provider)
            if args.command == "watch" and not quotes:
                raise RuntimeError("缺少同日收盘快照。历史归档可通过 --quote-folder 导入")
            try:
                session = dict(session, membership=[group for group in session["membership"]
                               if group["kind"] != "concept" or allow_concept(group["name"])])
                pool = generate_pool(db, session, quotes, provider, excluded_codes,
                                     imported=args.command == "watch" and args.quote_folder is not None,
                                     preferred=preferred_tdx(args.tdx))
            except (RuntimeError, OSError) as error:
                if args.command == "watch":
                    raise
                raise ArchiveDeferred(f"次日观察池生成暂未完成：{error}") from error
            if args.command == "refresh" and session["stocks"] and not pool["stocks"]:
                raise ArchiveDeferred("涨停榜已有数据，次日观察池为空，等待复核")
        if args.command in ("refresh", "backfill", "watch"):
            if args.command == "refresh":
                session["publishComplete"] = True
            with db:
                db.execute("INSERT INTO session VALUES(?,?) ON CONFLICT(day) DO UPDATE SET payload=excluded.payload",
                           (session["date"], json.dumps(session, ensure_ascii=False)))
                if args.command in ("refresh", "backfill"):
                    record_seats(db, session["date"], public_seat_board(session, excluded_codes))
                if pool is not None:
                    db.execute("INSERT INTO observation_pool VALUES(?,?,?) ON CONFLICT(source_day) DO UPDATE SET "
                               "target_day=excluded.target_day,payload=excluded.payload",
                               (pool["sourceDate"], pool["targetDate"], json.dumps(pool, ensure_ascii=False)))
            LOG.info("归档 %s：已核验涨停 %s 只，次日观察池 %s 只", session["date"], len(session["stocks"]),
                     len(pool["stocks"]) if pool is not None else "未更新")
            report_refresh(args, f"已归档 {len(session['stocks'])} 只涨停股，正在发布看板与飞书摘要")
        delivery_error = None
        if args.command in ("refresh", "push"):
            from notify import configuration, push_summary, sending_enabled

            config = configuration(args.db) if not args.dry_run else (None, "")
            if args.dry_run or (sending_enabled(args.db) and config[0]):
                try:
                    push_summary(db, public_session(session, excluded_codes),
                                 read_pool(db, excluded_codes, source=session["date"]), args.dry_run, config=config)
                except (RuntimeError, OSError, ValueError) as error:
                    if args.command == "push":
                        raise
                    delivery_error = error
                    LOG.warning("收盘归档已提交，飞书发送待处理：%s", error)
            elif args.command == "push":
                LOG.info("飞书实发关闭或未配置，使用 --dry-run 可生成预览")
        if args.command != "details" and (HERE / "view.html").exists():
            render(db, args.output, excluded_codes)
        if delivery_error:
            report_refresh(args, f"收盘数据已归档，飞书待处理：{delivery_error}")
            raise delivery_error
        if args.command == "refresh":
            edition = "已发布收盘初版" if session.get("provisional") else "已更新"
            report_refresh(args, f"{edition}，{len(session['stocks'])} 只涨停股及 {len(pool['stocks'])} 只次日观察股")
        if args.command in ("details", "refresh", "watch") and not args.skip_details:
            public = public_session(session, excluded_codes)
            public["observation"] = pool if pool is not None else read_pool(db, excluded_codes, source=session["date"])
            return public, session.get("observationQuotes")
    finally:
        db.close()


if __name__ == "__main__":
    try:
        main()
    except ArchiveDeferred as error:
        LOG.warning("%s", error)
        raise SystemExit(75) from None
    except NonTradingDay as error:
        LOG.info("%s", error)
        raise SystemExit(76) from None
