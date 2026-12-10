"""Selection, durable snapshots and evaluation for the premarket shadow pool."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

from market_ladder.catalyst.funnel import NEWS_DIGEST, headline_topics, overseas_events
from market_ladder.catalyst.event_research import (
    DENIED, cls_clarification, collect_research_items, ifind_leads, issuer_names, research_archive, research_cards,
    legal_risk_issuer, review_notice, us_events,
)
from market_ladder.catalyst.parsers import (
    CONTROL, NEGATIVE, NON_COMMITTAL, TERMINATED, announcement_kind, negative_notice,
    notice_priority, risk_kind, verify,
)
from market_ladder.catalyst.selection import in_window, select
from market_ladder.catalyst.session import CUTOFF, MANUAL_CLOSED, manual_target
from market_ladder.catalyst.personal_store import refresh_personal_metrics
from market_ladder.catalyst.store import (
    cached_event,
    last_draft,
    paused_until,
    store_event,
    write_scan,
)
from market_ladder.core.time_utils import day_time
from market_ladder.feeds.disclosures import (
    CN_PAGE,
    Feed,
    Restricted,
    SourceError,
    auction_quotes,
    clock,
    cls_electric,
    cninfo,
    overseas,
    pdf_text,
    popularity,
)
from market_ladder.feeds.market import api_rows, bao_connection
from market_ladder.feeds.ifind import ERROR_INTERVAL, REFRESH_INTERVAL, TOKEN_ENV, fetch_news
from market_ladder.feeds.event_research import US_SECTORS, latest_closed_us, overnight_sectors, regulator_events, start_us_landscape

LOG = logging.getLogger("catalyst")
POLICY = re.compile("正式发布|印发|正式实施|正式落地|批准|通过审议|获批|投产|量产|正式启动|加征|征收|上调")
PROOF_VERSION = 5
HOT_INTERVAL = dt.timedelta(minutes=30)
SPECULATIVE = re.compile("拟|有望|据传|传闻|或将|尚未|可能|网传|回应称未")
SCAN_ERRORS = (SourceError, RuntimeError, OSError, ValueError, KeyError, TypeError)


def investigation_title(title):
    return ("澄清" in title or "停牌核查" in title or ("复牌" in title and "风险" in title))


def prepare_events(db, items, start, cutoff, *, research_start=None, preferred=frozenset(), issuer_catalog=None):
    pdf_failed = 0
    pdf_reads = 0
    retry_at = paused_until(db, "cninfo", clock())
    enriched = []
    # Revisit old parser decisions from the same observation window when the provider's current page omits them.
    old = [json.loads(raw) for raw, in db.execute("""SELECT payload FROM catalyst_event
        WHERE source='cninfo' AND published>=? AND published<? AND seen<?
        ORDER BY published DESC LIMIT 160""", (start.date().isoformat(), cutoff.isoformat(), cutoff.isoformat()))]
    unique = {(item["source"], item["id"]): item for item in (*old, *items)}
    def priority(item):
        title = item["title"]
        score, published, identity = notice_priority(item)
        research = bool(CONTROL.search(title) or DENIED.search(title) or "核查" in title or ("复牌" in title and "风险" in title))
        preferred_notice = bool(preferred.intersection(item["stocks"]) and (score or research))
        material_notice = bool(re.search(r"签(?:署|订).{0,16}(?:重大合同|采购订单)|(?:收到|披露).{0,10}中标", title))
        return max(score, 9 if investigation_title(title) else 8 if preferred_notice else 7 if material_notice
                   else 3 if research else 0), published, identity

    with Feed(CN_PAGE, interval=.45, deadline=40) as feed:
        for item in sorted(unique.values(), key=priority, reverse=True):
            previous = cached_event(db, item)
            if previous:
                item["seen"] = min(item["seen"], previous["seen"])
            text = item.pop("body", "")
            formal = in_window(item, start, cutoff)
            research_only = research_start and (in_window(item, research_start, cutoff) or
                (item["source"] == "cninfo" and item["precision"] == "date" and
                 item["published"] == research_start.date().isoformat() and dt.datetime.fromisoformat(item["seen"]) < cutoff))
            if not formal and not research_only:
                continue
            title = item["title"]
            investigation = investigation_title(title)
            original = ""
            official = item["source"] == "cninfo"
            kind = announcement_kind(title)
            if item["source"] == "cls" and NEWS_DIGEST.search(title):
                continue
            if item["source"] == "cls" and (review := cls_clarification(title, text)):
                item["review"] = review
                item["risk"] = True
            if negative_notice(title, cutoff.date()):
                item["risk"] = True
            if item["source"] == "cls" and item.get("risk"):
                known = {**(issuer_catalog or {}), **{name: symbol for symbol, name in item["stocks"].items() if name}}
                clarification = (item.get("review") or {}).get("kind") == "题材澄清"
                if issuer := legal_risk_issuer(title, known, clarification=clarification):
                    item["stocks"] = {issuer[0]: issuer[1]}
            if official and kind == "大额回购注销" and "注销" not in title:
                item.update(proof=None, checked=True, proofVersion=PROOF_VERSION, rejectionReason="月度回购进展非注销")
            elif official and previous.get("proofVersion") == PROOF_VERSION:
                for key in ("proof", "checked", "review", "rejectionReason", "proofVersion"):
                    if key in previous:
                        item[key] = previous[key]
            elif official and (kind or investigation or CONTROL.search(title)):
                if not item.get("risk") or investigation:
                    if not retry_at and pdf_failed < 4 and pdf_reads < 28:
                        pdf_reads += 1
                        try:
                            original = pdf_text(feed, item["url"])
                            if kind:
                                result, reason = verify(kind, title, original, explain=True)
                                item.update(proof=result, rejectionReason=reason, checked=True, proofVersion=PROOF_VERSION)
                            elif original:
                                item["proofVersion"] = PROOF_VERSION
                        except Restricted as error:
                            pdf_failed = 4
                            retry_at = error.retry_at
                        except (SourceError, ImportError):
                            pdf_failed += 1
                if not original:
                    if "review" in previous:
                        item["review"] = previous["review"]
                    if kind and previous.get("proofVersion") != PROOF_VERSION:
                        for key in ("proof", "checked", "rejectionReason"):
                            item.pop(key, None)
            if official and (original or "review" not in item):
                if review := review_notice(title, original):
                    if original or review["status"] == "risk":
                        item["review"] = review
            if item["source"] == "cls" and not item.get("risk") and not NEGATIVE.search(title):
                clue = verify(kind, title, text) if kind else None
                if clue and item["stocks"]:
                    item["proof"] = clue
                elif item.get("red") and not NON_COMMITTAL.search(title) and not SPECULATIVE.search(title):
                    inferred = headline_topics(title)
                    if inferred or (POLICY.search(title) and item["topics"]):
                        item["topics"] = list(dict.fromkeys([*inferred, *item["topics"]]))
                        item["proof"] = {"kind": "加红产业事件", "theme": True, "note": "财联社加红电报，按题材及行业纯度映射"}
            enriched.append(item)
    with db:
        for item in enriched:
            store_event(db, item)
    pending = sum(item["source"] == "cninfo" and not item.get("risk") and bool(announcement_kind(item["title"]))
                  and item.get("proofVersion") != PROOF_VERSION and not item.get("checked") for item in enriched)
    return pending, retry_at


def calendar(bs, stamp):
    first = stamp - dt.timedelta(days=125)
    last = stamp + dt.timedelta(days=30)
    rows = api_rows(bs.query_trade_dates(start_date=first.isoformat(), end_date=last.isoformat()))
    dates = sorted({r["calendar_date"] for r in rows if r["is_trading_day"] == "1"})
    if not dates or not rows or not any(row["calendar_date"] == stamp.isoformat() for row in rows):
        raise RuntimeError("交易日历覆盖不足")
    return dates


def research_notices(db, key, phase, start, target, now, main, subjects, market, excluded):
    if main.get("retryAt") or main["state"] == "error" or paused_until(db, "research-notices", now):
        return []
    previous = db.execute("""SELECT payload FROM catalyst_scan WHERE trade_day=? AND source='research-notices'
        ORDER BY stamp DESC LIMIT 1""", (key,)).fetchone()
    prior = json.loads(previous[0]) if previous else {}
    rows = []
    coverage = prior
    if prior.get("state") not in {"ok", "partial"}:
        rows, coverage = cninfo(start.date(), target, keywords=("实际控制人", "股票停牌核查", "澄清", *subjects), max_pages=1)
    leads = ifind_leads(db, key, issuer_names(market, excluded))
    named = [next(iter(lead["stocks"].values())) for lead in leads if lead["stocks"] and (
             DENIED.search(lead["title"]) or CONTROL.search(lead["title"]) or TERMINATED.search(lead["title"])
             or risk_kind(lead["title"]) or announcement_kind(lead["title"]))]
    checked = set(prior.get("checkedNames", ()))
    if prior.get("lookupVersion") != 2:
        checked.clear()
    new = list(dict.fromkeys(name for name in named if name not in checked))[:max(0, 5-len(checked))]
    if not coverage.get("retryAt"):
        for name in new:
            originals, attempt = cninfo(start.date(), target, keywords=(name,), max_pages=1)
            rows.extend(originals)
            if attempt["state"] != "error":
                checked.add(name)
            if attempt.get("retryAt"):
                coverage = {**coverage, "state": "partial", "retryAt": attempt["retryAt"],
                            "errors": [*coverage.get("errors", []), *attempt.get("errors", [])]}
                break
    if coverage is not prior or new:
        with db:
            write_scan(db, key, phase, "research-notices", {**coverage, "checkedNames": sorted(checked), "lookupVersion": 2,
                       "count": len({row["id"] for row in rows})}, now)
    return rows


def latest_source_report(db, source, after):
    row = db.execute("""SELECT payload FROM catalyst_scan WHERE source=? AND stamp>=?
        ORDER BY stamp DESC LIMIT 1""", (source, after.isoformat())).fetchone()
    return json.loads(row[0]) if row else {}


def apply_sasac_cooldown(result, last_report, midnight):
    if result["state"] != "error":
        return
    failures = last_report.get("consecutiveFailures", 1 if last_report.get("state") == "error" else 0) + 1
    result["consecutiveFailures"] = failures
    if failures >= 2:
        retry_at = (midnight + dt.timedelta(days=1)).isoformat(timespec="seconds")
        result["retryAt"] = max(retry_at, result.get("retryAt") or "")
        result.setdefault("errors", []).append("国资委连续失败，今日暂停重试")


def begin_landscape(db, now, start):
    try:
        return start_us_landscape(now, latest_source_report(db, "us-landscape", start - dt.timedelta(days=1)))
    except Exception:
        LOG.warning("美股产业链配置或缓存不可用", exc_info=True)
        return None


def record_landscape(db, target, phase, scan, cutoff):
    observed = clock()
    if observed >= cutoff:
        return
    try:
        if scan is None:
            raise ValueError("配置不可用")
        report = scan.report()
    except Exception:
        LOG.warning("美股产业链本轮数据暂缺", exc_info=scan is not None)
        report = {"state":"error", "style":"UNKNOWN", "groups":[], "macro":[], "count":0,
                  "errors":["本轮海外研究数据不可用"], "session":latest_closed_us(observed).isoformat()}
    try:
        with db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            stamp = clock()
            if stamp < cutoff:
                write_scan(db, target, phase, "us-landscape", report, stamp)
    except (sqlite3.Error, ValueError, TypeError):
        LOG.warning("海外研究快照写入失败", exc_info=True)


def scan(db, day, phase, excluded, *, ifind_token=None):
    now = clock()
    bs = bao_connection()
    try:
        dates = calendar(bs, now.date())
        if phase == "manual":
            with db:
                write_scan(db, now.date().isoformat(), "calendar", "system",
                           {"state": "ok", "trading": now.date().isoformat() in dates}, clock())
            if not (key := manual_target(now, dates)):
                return {"state": "blocked", "message": MANUAL_CLOSED}
            target = dt.date.fromisoformat(key)
        elif phase == "evening":
            target = next((dt.date.fromisoformat(value) for value in dates if value > day.isoformat()), None)
            if target is None:
                raise RuntimeError("下一交易日未核验")
        else:
            if day.isoformat() not in dates:
                with db:
                    write_scan(db, day.isoformat(), phase, "system", {"state": "closed"}, clock())
                return
            target = day
        preceding = [value for value in dates if value < target.isoformat()][-65:]
        if len(preceding) < 20:
            raise RuntimeError("过去 20 个交易日未覆盖")
        source_day = dt.date.fromisoformat(preceding[-1])
        start, cutoff = day_time(source_day, dt.time(15)), day_time(target, CUTOFF)
        research_start = min(start, now - dt.timedelta(days=2))
        day_key = target.isoformat()
        if phase == "manual" and clock() >= cutoff:
            return {"state": "late", "targetDay": day_key}
        hot_row = db.execute("""SELECT stamp FROM catalyst_scan WHERE source='hot' ORDER BY stamp DESC LIMIT 1""").fetchone()
        hot_success = db.execute("""SELECT payload FROM catalyst_scan WHERE source='hot' AND state='ok'
                                 AND stamp>=? ORDER BY stamp DESC LIMIT 1""", (start.isoformat(),)).fetchone()
        hot = json.loads(hot_success[0]) if hot_success else None
        # Keep the catch-up watermark only after a complete CLS scan.
        row = db.execute("""SELECT max(stamp) FROM catalyst_scan
            WHERE trade_day=? AND source='cls' AND state='ok'""", (day_key,)).fetchone()
        cls_start = max(start, dt.datetime.fromisoformat(row[0]) - dt.timedelta(minutes=5)) if row and row[0] else start
        ifind_token = ifind_token or os.environ.get(TOKEN_ENV)
        previous_ifind = db.execute("""SELECT stamp,state,payload FROM catalyst_scan WHERE trade_day=? AND source='ifind'
            ORDER BY stamp DESC LIMIT 1""", (day_key,)).fetchone() if ifind_token else None
        ifind_interval = ERROR_INTERVAL if previous_ifind and previous_ifind[1] == "error" else REFRESH_INTERVAL
        midnight = day_time(now.date(), dt.time())
        last_sasac = latest_source_report(db, "sasac", midnight)
        last_us = latest_source_report(db, "us-sectors", now - dt.timedelta(days=2))
        landscape = begin_landscape(db, now, start)
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = {"cninfo": (cninfo, source_day, target), "cls": (cls_electric, cls_start)}
            if not paused_until(db, "sasac", now) and not db.execute("""SELECT 1 FROM catalyst_scan
                    WHERE trade_day=? AND source='sasac' AND (state='ok' OR
                    (state='partial' AND json_extract(payload,'$.count')>0)) LIMIT 1""", (day_key,)).fetchone():
                jobs["sasac"] = (regulator_events, research_start.date())
            if now.date() == target and now.time() >= dt.time(8):
                latest = latest_closed_us(now).isoformat()
                fresh = {row["symbol"] for row in last_us.get("rows", ()) if not row["stale"] and row["session"] == latest}
                if len(fresh) < len(US_SECTORS):
                    jobs["us-sectors"] = (overnight_sectors, now, last_us.get("providerRetry"))
            if (ifind_token and not paused_until(db, "ifind", now) and
                    (not previous_ifind or now - dt.datetime.fromisoformat(previous_ifind[0]) >= ifind_interval)):
                jobs["ifind"] = (fetch_news, ifind_token)
            if phase in ("evening", "manual", "0850"):
                jobs["overseas"] = (overseas,)
            if phase in ("evening", "manual", "0905") and (
                    not hot_row or now - dt.datetime.fromisoformat(hot_row[0]) >= HOT_INTERVAL):
                jobs["hot"] = (popularity,)
            futures = {}
            items, results = [], {}
            for name, (collect, *params) in jobs.items():
                # A backup provider's previous 429 must not pause the primary Tencent batch.
                if name != "us-sectors" and (retry_at := paused_until(db, name, now)):
                    results[name] = {"state": "error", "errors": ["源限流冷却"], "retryAt": retry_at, "count": 0}
                else:
                    futures[name] = pool.submit(collect, *params)
            for name, future in futures.items():
                try:
                    value = future.result()
                    if name in ("overseas", "hot", "ifind", "sasac", "us-sectors"):
                        if name == "ifind" and value["state"] != "ok" and previous_ifind:
                            value["rows"] = json.loads(previous_ifind[2]).get("rows", [])
                        results[name] = value
                    else:
                        data, coverage = value
                        results[name] = coverage
                        items.extend(data)
                except SCAN_ERRORS as error:
                    results[name] = {"state": "error", "errors": [type(error).__name__], "count": 0}
        if "sasac" in results:
            apply_sasac_cooldown(results["sasac"], last_sasac, midnight)
        if "cls" in results:
            known = {identity for identity, in db.execute("""SELECT source_id FROM catalyst_event
                WHERE source='cls' AND published>=? AND published<?""", (start.isoformat(), cutoff.isoformat()))}
            fetched = {item["id"] for item in items if item["source"] == "cls" and in_window(item, start, cutoff)}
            results["cls"].update(added=len(fetched - known), cumulative=len(known | fetched))
        with db:
            for source, result in results.items():
                # A scan start is a safe lower watermark when the newest page is followed by slow pagination.
                write_scan(db, day_key, phase, source, result, now)
            for release in results.get("sasac", {}).get("rows", ()):
                store_event(db, release)
        previous = last_draft(db, target, before=cutoff)
        market = research_archive(db, source_day)
        subjects = tuple(item["review"]["subject"] for item in results.get("sasac", {}).get("rows", ()))
        items.extend(research_notices(db, day_key, phase, research_start, target, now, results["cninfo"], subjects, market, excluded))
        names = issuer_names(market, excluded)
        named_leads = ifind_leads(db, day_key, names)
        preferred = {symbol for item in named_leads for symbol in item["stocks"]}
        preferred.update(row["symbol"] for row in previous.get("rows", ())
                         if any(event["source"] == "cninfo" for event in row["events"]))
        preferred.update(row["symbol"] for row in previous.get("rejections", ()) if row.get("score", 0) >= 2)
        missing_pdf, retry_at = prepare_events(db, items, start, cutoff, research_start=research_start,
                                              preferred=preferred, issuer_catalog=names)
        if retry_at and not results["cninfo"].get("retryAt"):
            result = {**results["cninfo"], "state": "partial", "retryAt": retry_at,
                      "errors": [*results["cninfo"].get("errors", []), "公告附件源限流"]}
            with db:
                write_scan(db, day_key, phase, "cninfo", result, now)
        cache = dict(previous.get("history") or {})
        if results.get("hot", {}).get("state") == "ok":
            hot = results["hot"]
        previous_us = db.execute("""SELECT payload FROM catalyst_scan WHERE trade_day=? AND source='us-sectors'
            ORDER BY stamp DESC LIMIT 1""", (day_key,)).fetchone()
        us = json.loads(previous_us[0]) if previous_us else last_us
        expected_us_day = latest_closed_us(now).isoformat()
        us["rows"] = [{**row, "stale": row["session"] != expected_us_day} for row in us.get("rows", [])]
        verified_us = tuple(us_events(us, cutoff))
        snapshot = results.get("overseas") or {}
        observed = clock()
        foreign = (*verified_us, *overseas_events(snapshot.get("rows", []), start, cutoff, observed))
        # Preserve an earlier observed running-market snapshot if this round has no quote.
        if not snapshot.get("rows"):
            macro = db.execute("""SELECT stamp,payload FROM catalyst_scan WHERE trade_day=? AND source='overseas'
                AND json_array_length(json_extract(payload,'$.rows'))>0 ORDER BY stamp DESC LIMIT 1""", (day_key,)).fetchone()
            if macro:
                foreign = (*verified_us, *overseas_events(json.loads(macro[1])["rows"], start, cutoff, dt.datetime.fromisoformat(macro[0])))
        research_items = collect_research_items(db, day_key, research_start, observed, cutoff, market, excluded, foreign)
        outcomes = {}
        rows, missing_history, focus, rejected = select(db, bs, preceding, target, start, cutoff, excluded, cache,
            foreign=foreign, hot=hot, research_items=research_items, outcomes=outcomes, observed_at=observed)
        if clock() < cutoff:
            refresh_personal_metrics(db,bs,day_key,cutoff,preceding,cache,excluded)
        research = research_cards(db, day_key, research_start, observed, cutoff, market, excluded,
                                  items=research_items, outcomes=outcomes, rejections=rejected)
        if all(results[source]["state"] == "error" for source in ("cninfo", "cls")):
            if not previous and not research and not us.get("rows"):
                record_landscape(db, day_key, phase, landscape, cutoff)
                return {"state": "error", "targetDay": day_key, "message": "公告和电报采集暂不可用，请查看抓取记录"}
            if previous and not rows and not research:
                rows, focus, rejected, research = (previous.get(name, []) for name in ("rows", "themes", "rejections", "research"))
        result = {"state": "partial" if (missing_pdf or missing_history or
                  any(results[source]["state"] != "ok" for source in ("cninfo", "cls"))) else "ok",
                  "rows": rows, "history": cache, "pendingPdf": missing_pdf, "themes": focus, "rejections": rejected,
                  "research": research, "usSectors": [{**row, "verified": row["symbol"] == "SMH" and bool(verified_us)}
                                                     for row in us.get("rows", [])]}
        with db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            stamp = clock()
            if phase == "manual" and stamp >= cutoff:
                # An overrun must never replace an earlier valid manual draft for the same day.
                return {"state": "late", "targetDay": day_key}
            if stamp >= cutoff:
                result = {"state": "late", "rows": [], "pendingPdf": missing_pdf}
            write_scan(db, day_key, phase, "system", result, stamp)
            if phase == "evening":
                write_scan(db, day.isoformat(), "evening_done", "system", {"state": "ok", "target": day_key}, stamp)
        if stamp < cutoff:
            record_landscape(db, day_key, phase, landscape, cutoff)
        LOG.info("盘前催化 %s %s %s：候选 %d，待核公告 %d", day_key, phase, result["state"], len(result["rows"]), missing_pdf)
        if phase == "manual":
            return {"state": result["state"], "targetDay": day_key, "count": len(rows), "pendingPdf": missing_pdf}
    finally:
        with suppress(OSError, RuntimeError, AttributeError):
            bs.logout()
