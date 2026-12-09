"""Collect, archive, and render the after-close A-share limit-up dashboard."""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import logging
import time
from collections import Counter
from contextlib import ExitStack, contextmanager, suppress

from market_ladder.review.attention import sample_close_heat
from market_ladder.core.locks import database_lock

from market_ladder.feeds.eastmoney import current_annotations, snapshot_annotations
from market_ladder.feeds.market import (
    BOOK_LOT_SHARES,
    SHANGHAI,
    api_rows,
    bao_connection,
    day_history,
    decimal,
    fetch_quotes,
    limit_price,
    market_board,
    price_tick,
    risky_name,
    snapshot_bar,
)
from market_ladder.watch.selector import archive_quotes, full_industries
from market_ladder.review.pulse import enrich_review, matching_quotes
from market_ladder.review.close_inputs import (
    MIN_CLOSE_COVERAGE, close_snapshot, historical_streak, load_quote_folder, preferred_tdx, prior_concepts,
    read_concepts, seal_value, valid_close_quote,
)
from market_ladder.review.sectors import build_groups, rank_groups
from market_ladder.review.universe import UniverseIncomplete, active as active_master, quote_gaps, verified_master

LOG = logging.getLogger("dashboard")
CLOSE_PROBE_TIMEOUT = 12


class ArchiveDeferred(RuntimeError):
    pass


class ArchiveBusy(ArchiveDeferred):
    pass


class NonTradingDay(RuntimeError):
    pass


def close_disagreements_exceeded(count, candidates):
    return count >= 5 or count * 20 > candidates


def report_refresh(args, message, *, reason=None):
    path = getattr(args, "progress_file", None)
    if path is None:
        return
    try:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"message": message, "reason": reason}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        LOG.debug("无法写入刷新进度")


@contextmanager
def archive_lock(path):
    with ExitStack() as stack:
        try:
            stack.enter_context(database_lock(path, "archive"))
        except BlockingIOError:
            raise ArchiveBusy("已有归档任务运行") from None
        yield


def collect(args, db, excluded_codes, *, historical=False):
    day = args.day or dt.datetime.now(SHANGHAI).date()
    now = dt.datetime.now(SHANGHAI)
    if historical and (day >= now.date() or args.quote_folder is None):
        raise RuntimeError("历史补档需要早于今天的交易日和同日原始快照目录")
    repair = day < now.date() and getattr(args, "verify_close", False)
    if not (historical or repair) and day != now.date():
        raise RuntimeError("免费腾讯快照只能刷新当天。历史日期从既有归档查看。")
    if not (historical or repair) and now.time() < dt.time(15):
        raise RuntimeError("定榜从北京时间 15:00 收盘后开始。")

    def read_bao_data():
        nonlocal bs
        bs = bao_connection()
        window = day - dt.timedelta(days=48)
        dates = api_rows(bs.query_trade_dates(start_date=window.isoformat(), end_date=day.isoformat()))
        days = [row["calendar_date"] for row in dates if row["is_trading_day"] == "1"]
        if not days or day.isoformat() != days[-1]:
            raise NonTradingDay("所选日期不是 BaoStock 交易日。")
        if not historical and not repair:
            sample_close_heat(db, day.isoformat())
        reference = db.execute("SELECT json_extract(payload,'$.marketQuotes') FROM session WHERE day<? ORDER BY day DESC LIMIT 1",
                               (day.isoformat(),)).fetchone()
        try:
            basics, universe_note = verified_master(bs, args.db.parent / "provider", day,
                                                    json.loads(reference[0]) if reference and reference[0] else {},
                                                    preferred, historical=historical or repair)
        except UniverseIncomplete as error:
            raise ArchiveDeferred(str(error)) from None
        return days, basics, active_master(basics, day), universe_note

    bs = None
    flags = Counter()
    states = []
    stats = []
    preferred = preferred_tdx(args.tdx)
    td_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    # Keep market data independent from the availability of the optional concept panel.
    provider = args.db.parent / "provider"
    archived_concepts = repair and not (provider / f"concept-verified-{day}.json").exists()
    td_future = None if archived_concepts else td_executor.submit(read_concepts, args.block_file, provider, preferred, day)
    try:
        report_refresh(args, "正在读取交易日历和股票名单")
        days, basics, active, universe_note = read_bao_data()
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
        dated_symbols = {symbol for symbol in market_universe if valid_close_quote(raw.get(symbol), stamps)}
        if gaps := quote_gaps(market_universe, dated_symbols, MIN_CLOSE_COVERAGE):
            raise ArchiveDeferred("分板收盘报价覆盖不足（" + "、".join(gaps) + "），保留已有归档")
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
            industries = full_industries(provider, day, bs) or {}
            if repair and not industries:
                dated_industries = api_rows(bs.query_stock_industry(date=day.isoformat()))
                industries = {row["code"].replace(".", ""): row["industry"] for row in dated_industries if row.get("industry")}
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
                    from market_ladder.feeds.live import tdx_close_quotes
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
            if seal_amount is None and row.get("bid") == close and row.get("bidLots") is not None:
                seal_amount = row["bidLots"] * close * BOOK_LOT_SHARES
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
                "evidence": "腾讯单源初版，等待 BaoStock 当日日线复核" if from_snapshot else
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
            concept_frame, concept_source = td_future.result(timeout=45) if td_future else (None, "缺少同日概念快照")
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
            states.append({"label": f"收盘初版：{sources}，BaoStock 当日日线发布后复核", "count": None})
        active_groups = {symbol for symbol in active if not risky_name((raw.get(symbol) or {}).get("name") or basics[symbol]["code_name"])}
        membership = build_groups(industries, concept_frame, active_groups, full_industry=bool(industries))
        if repair and prior.get("membership"):
            membership = prior["membership"]
            concept_source = prior.get("sources", {}).get("concept", "同日归档成分")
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
                "sources": {"quotes": "腾讯收盘快照", "universe": universe_note or "BaoStock 股票名单，分板核验",
                            "daily": "历史 BaoStock / 当日腾讯快照" if fallback_stocks else "BaoStock 未复权日线及 ST 状态",
                            "industry": "BaoStock 行业分类", "concept": concept_source,
                            "seals": ("东方财富同日涨停池（补充字段）" if annotations else
                                      prior.get("sources", {}).get("seals", "首封与炸板字段缺少补充源"))}}
        if len(days) >= 2:
            session["previousDate"] = days[-2]
        session["marketQuotes"] = matching_quotes(raw, market_universe, day.isoformat())
        session["marketExpected"] = len(market_universe)
        report_refresh(args, "涨停价已复核，正在汇总板块、龙虎榜和风险信息")
        from market_ladder.limit.store import reconcile
        reconcile(db,session,annotations)
        return enrich_review(db, session, bs, args.previous_pool, excluded_codes)
    finally:
        td_executor.shutdown(wait=False, cancel_futures=True)
        if bs is not None:
            with suppress(OSError, RuntimeError):
                bs.logout()
