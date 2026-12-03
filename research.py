"""After-close market breadth, disclosure and seat evidence."""

import datetime as dt
import json
import logging
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from statistics import mean
from threading import Lock
from unittest.mock import patch

import requests

from market_data import SHANGHAI, api_rows, decimal, fetch_quotes, market_board, risky_name, snapshot_bar
from seat_registry import alias_styles, seat_key, seat_kind

LOG = logging.getLogger("research")
INDEX = "sz399001"
LIST_ADAPTER_LOCK = Lock()
RISK_ADAPTER_LOCK = Lock()
MULTIDAY = re.compile(r"连续(?:[一二两三四五六七八九十\d]+个?)?交易日|累计|期间")
RISK_WORDS = re.compile(r"立案调查|立案告知书|立案通知书|退市风险警示|退市整理|终止上市|已退市|强制退市|可能被实施.*风险警示")
CLEAR_WORDS = re.compile(r"撤销.*风险警示|调查终结|结案|不予行政处罚|撤销.*立案|不予立案")
THIRD_PARTY = re.compile(r"控股股东|股东|实际控制人|董事长|董事|监事|子公司|高管")
NEGATED_RISK = re.compile(r"(?:未触及|未达到|未涉及|不涉及|不构成|不存在|未被|未收到|没有|无)(?:[^，。；]{0,12})"
                          r"(?:立案|退市|终止上市|风险警示)")


class BoundedSource:
    def __init__(self):
        self.pause_until = 0
        self.gate = Lock()
        self.next_request = 0

    def request(self, method, url, **options):
        if time.monotonic() < self.pause_until:
            raise RuntimeError("数据源暂停")
        with self.gate:
            time.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + .18
            if time.monotonic() < self.pause_until:
                raise RuntimeError("数据源暂停")
        headers = {"Referer": "https://data.eastmoney.com/", "User-Agent": "Mozilla/5.0", **(options.pop("headers", None) or {})}
        options.setdefault("timeout", (2, 5))
        response = requests.request(method, url, headers=headers, **options)
        if response.status_code in (403, 429):
            self.pause_until = time.monotonic() + 60
        response.raise_for_status()
        return response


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


def leaderboard(day, priority):
    from adata.sentiment import alist

    stamp = day.isoformat()
    adapter = BoundedSource()
    styles = alias_styles()
    try:
        with LIST_ADAPTER_LOCK, patch.object(alist, "requests", adapter):
            sdk = alist.AList()
            daily = sdk.list_a_list_daily(stamp).to_dict("records")
            if not daily:
                return {}, "龙虎榜日报暂缺"
            rows = daily_seat_reports(daily, stamp)
            if not rows:
                return {}, "龙虎榜日报暂缺"
            candidates = [code for code in dict.fromkeys(priority) if code in rows][:40]

            def detail(code):
                try:
                    seats = evaluate_seats(sdk.get_a_list_info(code, stamp).to_dict("records"), stamp, styles)
                    return code, {**rows[code], **seats}
                except (ValueError, KeyError, TypeError, RuntimeError, AttributeError, requests.RequestException):
                    return code, rows[code]

            with ThreadPoolExecutor(max_workers=3) as workers:
                rows.update(workers.map(detail, candidates))
            verified = sum(row["seatChecked"] for row in rows.values())
            notice = None if verified == len(candidates) else f"龙虎榜候选席位已核 {verified}/{len(candidates)}"
            return rows, notice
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
        from stock_details import announcements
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


def matching_quotes(raw, universe, stamp):
    return {symbol: {field: str(row[field]) if row.get(field) is not None else None
                     for field in ("close", "previous", "high", "upper", "lower", "amount", "turnover", "floatCap")}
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
    from stock_details import intraday
    with suppress(ValueError, KeyError, TypeError, requests.RequestException):
        index["minute"] = [[stamp,price] for stamp,price,_,_ in intraday(INDEX, day)]
    return index
