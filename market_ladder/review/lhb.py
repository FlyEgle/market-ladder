"""Local catalogue of disclosed seats, published aliases, and appearance history."""

import datetime as dt
import hashlib
import json
import logging
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from unittest.mock import patch

import requests
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP
from urllib.parse import urlsplit

from market_ladder.feeds.market import decimal, market_board, risky_name
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.eastmoney import BoundedSource
from market_ladder.paths import CONFIG_DIR

LOG = logging.getLogger("seats")
ALIASES = CONFIG_DIR / "seat_aliases.json"
DISCLOSURE_SOURCE = "东方财富龙虎榜 / adata"
KIND_LABELS = {"institution": "机构专用", "connect": "股通专用", "branch": "券商席位", "unknown": "类型待核"}
STYLES = {"positive", "negative", "retail"}


LIST_ADAPTER_LOCK = Lock()
RISK_ADAPTER_LOCK = Lock()
MULTIDAY = re.compile(r"连续(?:[一二两三四五六七八九十\d]+个?)?交易日|累计|期间")
RISK_WORDS = re.compile(r"立案调查|立案告知书|立案通知书|退市风险警示|退市整理|终止上市|已退市|强制退市|可能被实施.*风险警示")
CLEAR_WORDS = re.compile(r"撤销.*风险警示|调查终结|结案|不予行政处罚|撤销.*立案|不予立案")
THIRD_PARTY = re.compile(r"控股股东|股东|实际控制人|董事长|董事|监事|子公司|高管")
NEGATED_RISK = re.compile(r"(?:未触及|未达到|未涉及|不涉及|不构成|不存在|未被|未收到|没有|无)(?:[^，。；]{0,12})"
                          r"(?:立案|退市|终止上市|风险警示)")


def normalize(name):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", name))


def seat_key(name):
    return hashlib.sha256(normalize(name).encode()).hexdigest()[:24]


def seat_kind(name):
    name = normalize(name)
    if re.fullmatch(r"机构专用(?:交易单元)?", name):
        return "institution"
    if re.fullmatch(r"(?:北向)?[沪深]股通(?:专用|交易单元)", name):
        return "connect"
    return "branch" if name.endswith(("营业部", "分公司", "总部")) else "unknown"


def load_aliases():
    try:
        data = json.loads(ALIASES.read_text(encoding="utf-8"))
        checked_on = date.fromisoformat(data["checkedOn"]).isoformat()
        rows = []
        for item in data["entries"]:
            name, alias, source, url = (item[field].strip() for field in ("name", "alias", "source", "url"))
            style = item["style"]
            link = urlsplit(url)
            if not (name and alias and source and link.scheme == "https" and link.netloc
                    and seat_kind(name) == "branch" and style in STYLES):
                raise ValueError("席位别名证据无效")
            rows.append((seat_key(name), name, alias, source, url, item["sourceDate"], checked_on, style))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        LOG.warning("席位别名配置未更新：%s", type(error).__name__)
        return None
    return rows


def alias_styles():
    result = defaultdict(set)
    for key, _, alias, _, _, _, _, style in load_aliases() or []:
        result[key].add((alias, style))
    return result


def sync_aliases(db):
    rows = load_aliases()
    if rows is None:
        return
    with db:
        db.executemany("INSERT OR IGNORE INTO lhb_seat VALUES(?,?,'branch')", ((row[0], row[1]) for row in rows))
        db.execute("DELETE FROM lhb_seat_alias")
        db.executemany("INSERT INTO lhb_seat_alias VALUES(?,?,?,?,?,?,?)",
                       ((key, alias, source, url, stamp, checked_on, style) for key, _, alias, source, url, stamp, checked_on, style in rows))


def fen(value):
    amount = decimal(value)
    return int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP)) if amount is not None else None


def record_seats(db, day, stocks):
    """Refresh only disclosed groups with data. Retain anonymous rows individually."""
    for stock in stocks:
        for report in stock["lhb"].get("seatReports", []):
            reason = report["reason"]
            group = []
            for seat in report.get("seats", []):
                name = seat.get("name") or ""
                if not normalize(name):
                    continue
                key = seat_key(name)
                db.execute("INSERT OR IGNORE INTO lhb_seat VALUES(?,?,?)", (key, name, seat_kind(name)))
                group.append((day, stock["code"], reason, len(group), key, name, stock["name"],
                              seat.get("providerCode"), DISCLOSURE_SOURCE, bool(report.get("multiday")),
                              fen(seat.get("buy")), fen(seat.get("sell")), fen(seat.get("net"))))
            if group:
                db.execute("DELETE FROM lhb_seat_record WHERE day=? AND stock_code=? AND reason=?", (day, stock["code"], reason))
                db.executemany("INSERT INTO lhb_seat_record VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", group)


def aliases_by_key(db):
    aliases = defaultdict(list)
    for key, alias, source, url, stamp, checked, tone in db.execute(
        "SELECT seat_key,alias,source,source_url,source_date,checked_on,style FROM lhb_seat_alias ORDER BY alias,source,source_url"
    ):
        aliases[key].append({"name": alias, "source": source, "url": url, "sourceDate": stamp, "checkedOn": checked, "style": tone})
    return aliases


def annotated_stocks(stocks, aliases):
    for stock in stocks:
        reports = stock["lhb"].get("seatReports")
        if not reports:
            continue
        stock["lhb"] = {**stock["lhb"], "seatReports": [
            {**report, "seats": [{**seat, "seatKey": (key := seat_key(seat["name"])), "kind": seat_kind(seat["name"]),
                                  "aliases": aliases.get(key, [])} for seat in report["seats"]]}
            for report in reports]}


def catalogue(db, excluded):
    aliases = aliases_by_key(db)
    keys = tuple(sorted(excluded))
    permitted = f"WHERE stock_code NOT IN ({','.join('?' for _ in keys)})" if keys else ""
    rows = db.execute(f"""
        SELECT s.seat_key, s.name, s.kind, COUNT(r.stock_code), COUNT(DISTINCT r.day), MIN(r.day), MAX(r.day)
        FROM lhb_seat AS s
        LEFT JOIN (SELECT * FROM lhb_seat_record {permitted}) AS r USING(seat_key)
        GROUP BY s.seat_key ORDER BY COUNT(r.stock_code) DESC, s.name
    """, keys)
    return [{"key": key, "name": name, "kind": kind, "count": count, "days": days, "first": first, "last": last,
             "aliases": aliases.get(key, [])} for key, name, kind, count, days, first, last in rows if count or key in aliases]


def seat_history(db, key, excluded):
    if not re.fullmatch(r"[0-9a-f]{24}", key):
        return None
    seat = db.execute("SELECT name,kind FROM lhb_seat WHERE seat_key=?", (key,)).fetchone()
    if not seat:
        return None
    codes = tuple(sorted(excluded))
    permitted = f"AND stock_code NOT IN ({','.join('?' for _ in codes)})" if codes else ""
    rows = db.execute(f"""
        SELECT day,stock_code,stock_name,reported_name,provider_code,reason,multiday,buy_fen,sell_fen,net_fen,source
        FROM lhb_seat_record WHERE seat_key=? {permitted}
        ORDER BY day DESC,stock_code,reason,record_no LIMIT 100
    """, (key, *codes))
    return {"seat": seat[0], "kind": seat[1], "aliases": aliases_by_key(db).get(key, []),
            "records": [{"day": day, "code": code, "name": name, "reportedName": reported, "providerCode": provider,
                         "reason": reason, "multiday": bool(multi), "source": source,
                         **{k: v / 100 if v is not None else None for k, v in zip(("buy", "sell", "net"), (buy, sell, net))}}
                        for day, code, name, reported, provider, reason, multi, buy, sell, net, source in rows]}


def seat_flow_labels(reports, styles):
    """Score only same-day institutional and explicitly positive net purchases."""
    institutions = []
    flows = set()
    for report in reports:
        if report.get("multiday") or MULTIDAY.search(report["reason"]):
            continue
        nets = []
        for seat in report["seats"]:
            net = decimal(seat.get("net"))
            if net is None:
                continue
            if seat_kind(seat["name"]) == "institution":
                nets.append(net)
            if net > 0:
                matches = styles.get(seat_key(seat["name"]), ())
                caution = any(style != "positive" for _, style in matches)
                flows.update((alias, style) for alias, style in matches if not caution or style != "positive")
        if nets:
            institutions.append(sum(nets))
    institution = max(institutions, default=None)
    labels = [{"style": "positive", "label": "机构净买超3000万"}] if institution is not None and institution > 30_000_000 else []
    prefixes = {"positive": "正向席位净买", "negative": "短线风险席位净买", "retail": "散户席位净买"}
    labels.extend({"style": style, "label": f"{prefixes[style]} · {alias}"}
                  for alias, style in sorted(flows, key=lambda item: (item[1] != "positive", item[1], item[0])))
    return {"institutionNet": float(institution) if institution is not None else None,
            "signals": labels, "tags": [item["label"] for item in labels]}


def evaluate_seats(rows, stamp, styles=None):
    by_reason = defaultdict(dict)
    for row in rows:
        reason, name = str(row.get("reason") or ""), str(row.get("operate_name") or "")
        if row.get("trade_date") != stamp or not name:
            continue
        buy = decimal(row.get("a_buy_amount"))
        sell = decimal(row.get("a_sell_amount"))
        net = decimal(row.get("a_net_amount"))
        if net is None and (buy is not None or sell is not None):
            net = (buy or 0) - (sell or 0)
        code = str(row.get("operate_code") or "")
        key = (code, name, buy, sell, net)
        by_reason[reason][key] = {"name": name, "providerCode": code or None, "buy": float(buy) if buy is not None else None,
                                  "sell": float(sell) if sell is not None else None,
                                  "net": float(net) if net is not None else None}
    reports = [{"reason": reason, "multiday": bool(MULTIDAY.search(reason)),
                "seats": sorted(seats.values(), key=lambda seat: (-max(seat["buy"] or 0, seat["sell"] or 0), seat["name"]))}
               for reason, seats in sorted(by_reason.items(), key=lambda item: (bool(MULTIDAY.search(item[0])), item[0]))]
    return {"listed": True, "seatChecked": bool(by_reason), "seatReports": reports,
            **seat_flow_labels(reports, alias_styles() if styles is None else styles)}


def daily_seat_reports(rows, stamp):
    reports = defaultdict(list)
    for row in rows:
        code = str(row.get("stock_code") or "").zfill(6)
        if row.get("trade_date") != stamp or not re.fullmatch(r"[0-9]{6}", code):
            continue
        reason = str(row.get("reason") or "").strip()
        report = {"reason": reason, "multiday": bool(MULTIDAY.search(reason))}
        for field, source in (("net", "a_net_amount"), ("buy", "a_buy_amount"), ("sell", "a_sell_amount"),
                              ("amount", "a_amount"), ("close", "close"), ("change", "change_cpt")):
            value = decimal(row.get(source))
            report[field] = float(value) if value is not None else None
        reports[code].append((str(row.get("short_name") or "").strip(), report))
    return {
        code: {"listed": True, "seatChecked": False, "tags": [],
               "name": items[0][0],
               "reports": sorted([report for _, report in items], key=lambda row: (row["multiday"], -(row["amount"] or 0), row["reason"]))}
        for code, items in reports.items()
    }


DISCLOSURE_PENDING = "龙虎榜仍在分批披露，待补齐"
SEAT_FETCH_LIMIT = 70


def lhb_symbol(code):
    return ("sh" if code.startswith("6") else "sz") + code


def eligible_lhb(rows, excluded=(), *, market=None, blocked=()):
    market = market or {}
    return {code: entry for code, entry in rows.items()
            if market_board(symbol := lhb_symbol(code)) and code not in excluded and symbol not in blocked
            and not risky_name(market.get(symbol, {}).get("name") or entry.get("name"))}


def archive_lhb(session, excluded):
    market = session.get("marketQuotes") or session.get("observationQuotes", {})
    blocked = {symbol for symbol, evidence in session.get("risk", {}).items() if evidence.get("excluded")}
    return eligible_lhb(session.get("lhb", {}), excluded, market=market, blocked=blocked)


def seat_coverage(rows):
    checked = sum(bool(entry.get("seatChecked")) for entry in rows.values())
    markets = {lhb_symbol(code)[:2] for code in rows}
    return {"checked": checked, "expected": len(rows), "complete": markets == {"sh", "sz"} and checked == len(rows)}


def merge_lhb(previous, current):
    """Retain valid same-day evidence if a subsequent disclosure batch is partial."""
    merged = dict(previous)
    detail_fields = ("seatChecked", "institutionNet", "signals", "tags", "seatReports")
    for code, entry in current.items():
        old = previous.get(code, {})
        reports = {item["reason"]: item for item in old.get("reports", [])}
        reports.update((item["reason"], item) for item in entry.get("reports", []))
        details = {field: old[field] for field in detail_fields if field in old} if not entry.get("seatChecked") and old.get("seatChecked") else {}
        merged[code] = {**entry, **details, "reports": sorted(reports.values(),
                        key=lambda row: (row["multiday"], -(row["amount"] or 0), row["reason"]))}
    return merged


def leaderboard(day, priority, *, excluded=(), market=None, previous=None):
    from adata.sentiment import alist

    stamp = day.isoformat()
    adapter = BoundedSource()
    styles = alias_styles()
    previous = previous or {}
    try:
        with LIST_ADAPTER_LOCK, patch.object(alist, "requests", adapter):
            sdk = alist.AList()
            daily = sdk.list_a_list_daily(stamp).to_dict("records")
            rows = daily_seat_reports(daily, stamp)
            if not rows:
                return {}, "龙虎榜日报暂缺"
            eligible = eligible_lhb(rows, excluded, market=market)
            ranked = dict.fromkeys([*priority, *eligible])
            candidates = []
            for code in ranked:
                if code not in eligible:
                    continue
                old = previous.get(code, {})
                reasons = {item["reason"] for item in rows[code]["reports"]}
                known = {item["reason"] for item in old.get("seatReports", [])}
                if not old.get("seatChecked") or not reasons <= known:
                    candidates.append(code)

            def detail(code):
                try:
                    seats = evaluate_seats(sdk.get_a_list_info(code, stamp).to_dict("records"), stamp, styles)
                    return code, {**rows[code], **seats}
                except (ValueError, KeyError, TypeError, RuntimeError, AttributeError, requests.RequestException):
                    return code, rows[code]

            with ThreadPoolExecutor(max_workers=3) as workers:
                rows.update(workers.map(detail, candidates[:SEAT_FETCH_LIMIT]))
            return rows, None
    except (ValueError, KeyError, TypeError, AttributeError, RuntimeError, requests.RequestException) as error:
        LOG.warning("龙虎榜源不完整：%s", type(error).__name__)
        return {}, "龙虎榜日报暂缺"


def risk_evidence(items, day, *, mode):
    stamp = day.isoformat()
    found = []
    cleared = set()
    for item in sorted(items, key=lambda row: row.get("date", ""), reverse=True):
        title = str(item.get("title", ""))
        date = str(item.get("date", ""))[:10]
        if date and date > stamp:
            continue
        for clause in re.split(r"[，,。；;]|但是|但(?=公司|本公司)|然而", title):
            kind = "立案" if re.search(r"立案|调查|行政处罚", clause) else "退市或风险警示"
            if CLEAR_WORDS.search(clause):
                cleared.add(kind)
                continue
            if (kind in cleared or not RISK_WORDS.search(clause) or NEGATED_RISK.search(clause)
                    or (mode == "公告" and THIRD_PARTY.search(clause.split("立案")[0])
                        and "本公司" not in clause and "公司收到" not in clause)
                    or any(word in clause for word in ("终止上市风险已解除", "终止上市申请获受理后撤回"))):
                continue
            if date and date < (day - dt.timedelta(days=365)).isoformat() and kind == "立案":
                continue
            found.append({"label": kind, "source": mode, "title": title, "date": date or None})
            break
    return found[:2]


def risks(db, day, stocks):
    from adata.sentiment import mine_clearance

    today = day == dt.datetime.now(SHANGHAI).date()
    stamp = day.isoformat()
    adapter = BoundedSource()
    existing = {symbol: json.loads(payload).get("announcements") for symbol, payload in db.execute(
        "SELECT symbol,payload FROM detail WHERE day=?", (stamp,))}
    sdk = mine_clearance.MineClearance()
    results = {}
    notices_gate = Lock()
    next_notice = 0
    pause_notices = False

    def inspect(stock):
        nonlocal next_notice, pause_notices
        from market_ladder.feeds.eastmoney import announcements
        symbol = stock["symbol"]
        history = existing.get(symbol)
        if history is None:
            try:
                with notices_gate:
                    if pause_notices:
                        raise RuntimeError("公告源暂缓")
                    time.sleep(max(0, next_notice - time.monotonic()))
                    next_notice = time.monotonic() + .2
                history = announcements(stock, day)
            except requests.HTTPError as error:
                if error.response is not None and error.response.status_code in (403, 429):
                    pause_notices = True
                history = None
            except (RuntimeError, ValueError, TypeError, KeyError, requests.RequestException):
                history = None
        evidence = risk_evidence(history or [], day, mode="公告")
        verified = history is not None
        if today:
            try:
                result = sdk.mine_clearance_tdx(stock["code"])
                reported = result if isinstance(result, list) else result.to_dict("records")
                verified = True
                items = [{"title": " ".join(str(row.get(key) or "") for key in ("f_type", "s_type", "t_type", "reason")),
                          "date": stamp} for row in reported]
                evidence += risk_evidence(items, day, mode="adata 通达信扫雷")
            except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, requests.RequestException):
                pass
        return symbol, {"checked": verified, "excluded": bool(evidence), "evidence": evidence}

    with RISK_ADAPTER_LOCK, patch.object(mine_clearance, "requests", adapter):
        with ThreadPoolExecutor(max_workers=4) as workers:
            results.update(workers.map(inspect, stocks))
    return results
