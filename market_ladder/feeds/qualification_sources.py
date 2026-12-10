"""Source-dated, post-close funding in yuan and unadjusted growth-index closes."""
import datetime as dt
import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests

from market_ladder.feeds.market import quote_records


def number(raw):
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def symbol_for(value):
    value = str(value).lower()
    if re.fullmatch(r"\d{6}", value):
        value = ("sh" if value.startswith("6") else "sz") + value
    return value if re.fullmatch(r"(?:sh6|sz[03])\d{5}", value) else None


def chunks(rows, size):
    for offset in range(0, len(rows), size):
        yield rows[offset:offset + size]


class ObservationFeeds:
    def __init__(self, rules, day, now=None):
        self.cfg = rules["sources"]
        self.zone = ZoneInfo(self.cfg["timezone"])
        self.day = dt.date.fromisoformat(str(day))
        self.now = now or dt.datetime.now(self.zone)
        self.now = (self.now.replace(tzinfo=self.zone) if self.now.tzinfo is None
                    else self.now.astimezone(self.zone))
        self.close = dt.time.fromisoformat(self.cfg["closeTime"])
        self.deadline = time.monotonic() + self.cfg["deadlineSeconds"]
        self.blocked_hosts = set()
        self.lock = Lock()

    def source_stamp(self, raw):
        """Only a provider's actual same-day post-close observation can validate a row."""
        if not isinstance(raw, dt.datetime):
            try:
                if not number(raw):
                    return None
                raw = dt.datetime.fromtimestamp(float(raw), self.zone)
            except (ValueError, OSError, OverflowError):
                return None
        stamp = raw.astimezone(self.zone)
        if stamp.date() == self.day and stamp.time() >= self.close and stamp <= self.now:
            return stamp.isoformat()
        return None

    def newest_sina_day(self, response):
        # Sina returns newest-first daily records and ignores num/page. The complete
        # first JSON object suffices, without downloading the entire trading history.
        cfg = self.cfg["members"]
        data = bytearray()
        for part in response.iter_content(chunk_size=cfg["sinaReadBytes"]):
            data.extend(part)
            if len(data) > cfg["sinaMaxBytes"]:
                break
            head = data.decode("utf-8-sig", errors="replace").lstrip()
            if not head.startswith("["):
                continue
            try:
                record, _ = json.JSONDecoder().raw_decode(head[1:].lstrip())
            except ValueError:
                continue
            if isinstance(record, dict):
                return record
            break
        raise ValueError("新浪日资金记录不完整")

    def get(self, url, params, referer, *, raw=False, newest_daily=False):
        headers = {"User-Agent": self.cfg["userAgent"], "Referer": referer}
        host = urlsplit(url).hostname
        for attempt in range(self.cfg["attempts"]):
            with self.lock:
                if host in self.blocked_hosts:
                    raise ValueError("上游已限流，本轮跳过")
            left = self.deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("观测采集时间预算已用尽")
            timeout = (min(left, self.cfg["connectTimeoutSeconds"]), min(left, self.cfg["readTimeoutSeconds"]))
            try:
                with requests.get(url, params=params, headers=headers, timeout=timeout, stream=newest_daily) as response:
                    response.raise_for_status()
                    if newest_daily:
                        return self.newest_sina_day(response)
                    return response.content if raw else response.json()
            except (requests.RequestException, ValueError) as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (403, 429):
                    with self.lock:
                        self.blocked_hosts.add(host)
                if status in (403, 429) or attempt + 1 >= self.cfg["attempts"]:
                    raise ValueError(f"上游请求失败（{status or type(exc).__name__}）") from None
                time.sleep(min(self.cfg["retrySeconds"], max(0, self.deadline - time.monotonic())))
        raise ValueError("未配置有效的请求次数")

    @staticmethod
    def page(payload):
        if not isinstance(payload, dict) or payload.get("rc", 0) != 0:
            raise ValueError("东财响应无效")
        data = payload.get("data") or {}
        total, rows = data.get("total"), data.get("diff")
        if isinstance(rows, dict):
            rows = list(rows.values())
        if type(total) is not int or not isinstance(rows, list) or total < len(rows):
            raise ValueError("东财条数或记录缺失")
        return total, rows

    def industry_rows(self, url, web):
        cfg = self.cfg["industry"]
        if web:
            payload = self.get(url, {"code": cfg["filter"], "key": cfg["fields"]}, cfg["referer"])
            return self.page(payload)
        params = {"pn": 1, "pz": cfg["pageSize"], "po": 1, "np": 1, "fltt": 2,
                  "invt": 2, "fid": "f62", "fs": cfg["filter"], "fields": cfg["fields"]}
        total, rows = self.page(self.get(url, params, cfg["referer"]))
        first_size = len(rows)
        if not first_size:
            raise ValueError("行业列表为空")
        for page in range(2, math.ceil(total / first_size) + 1):
            count, items = self.page(self.get(url, {**params, "pn": page}, cfg["referer"]))
            if count != total or not items:
                raise ValueError("行业总数在分页中变化")
            rows.extend(items)
        return total, rows

    def parse_industries(self, total, rows, web):
        cfg = self.cfg["industry"]
        if len(rows) != total or total < cfg["minimumRows"]:
            raise ValueError("行业全榜覆盖不全")
        parsed, codes, names = [], set(), set()
        for row in rows:
            code, name = row.get("f12"), row.get("f14")
            stamp = self.source_stamp(row.get("f124"))
            net, change = number(row.get("f62")), number(row.get("f3"))
            if (not re.fullmatch(r"BK\d+", str(code)) or code in codes or not isinstance(name, str)
                    or not name.strip() or name in names or stamp is None or net is None or change is None):
                raise ValueError("行业全榜存在缺数、身份重复或非当日盘后记录")
            if web:
                if not change.is_integer():
                    raise ValueError("行业网页涨幅定点格式异常")
                change /= cfg["webChangeDivisor"]
            codes.add(code)
            names.add(name)
            parsed.append((name, code, net, change, stamp))
        parsed.sort(key=lambda row: (-row[2], row[1]))
        values = {"raw:" + name: {"net": net, "changePct": change, "rank": rank}
                  for rank, (name, _, net, change, _) in enumerate(parsed, start=1)}
        return values, [row[-1] for row in parsed]

    def industries(self):
        cfg = self.cfg["industry"]
        problems = []
        endpoints = [(cfg["webUrl"], True)] + [(url, False) for url in cfg["listUrls"]]
        for url, web in endpoints:
            try:
                total, rows = self.industry_rows(url, web)
                values, stamps = self.parse_industries(total, rows, web)
                return values, stamps, "EASTMONEY", []
            except (ValueError, TimeoutError, TypeError, AttributeError) as exc:
                problems.append(str(exc))
        return {}, [], None, ["行业全榜暂缺：" + " / ".join(dict.fromkeys(problems))]

    def em_members(self, symbols):
        cfg = self.cfg["members"]
        found, stamps = {}, []
        for batch in chunks(symbols, cfg["batchSize"]):
            secids = ",".join(("1." if sym.startswith("sh") else "0.") + sym[2:] for sym in batch)
            params = {"secids": secids, "fltt": 2, "invt": 2, "fields": cfg["fields"]}
            try:
                _, rows = self.page(self.get(cfg["eastmoneyUrl"], params, cfg["eastmoneyReferer"]))
            except (ValueError, TimeoutError):
                # Try the alternative source directly if the primary endpoint is unavailable.
                if not found:
                    break
                continue
            pending, duplicate = {}, set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                market = {"1": "sh", "0": "sz"}.get(str(row.get("f13")))
                symbol = (market or "") + str(row.get("f12"))
                if symbol not in batch:
                    continue
                if symbol in pending:
                    duplicate.add(symbol)
                stamp = self.source_stamp(row.get("f124"))
                net, amount = number(row.get("f62")), number(row.get("f6"))
                pending[symbol] = (net, stamp) if stamp and net is not None and amount and amount > 0 else None
            for symbol, record in pending.items():
                if record and symbol not in duplicate:
                    found[symbol] = record[0]
                    stamps.append(record[1])
        return found, stamps

    def sina_member(self, symbol):
        cfg = self.cfg["members"]
        params = {"daima": symbol}
        try:
            row = self.get(cfg["sinaUrl"], params, cfg["sinaReferer"], newest_daily=True)
        except (ValueError, TimeoutError):
            return None
        if not isinstance(row, dict) or row.get("opendate") != self.day.isoformat():
            return None
        if (row.get("symbol", symbol) != symbol or (number(row.get("trade")) or 0) <= 0
                or (number(row.get("turnover")) or 0) <= 0):
            return None
        return number(row.get("netamount"))

    def members(self, symbols):
        if not symbols:
            return {}, [], None, []
        cfg = self.cfg["members"]
        values, stamps, source = {}, [], None
        for provider in cfg["preferredSources"]:
            if provider == "EASTMONEY":
                candidate, candidate_stamps = self.em_members(symbols)
            elif provider == "SINA":
                with ThreadPoolExecutor(max_workers=cfg["sinaWorkers"]) as pool:
                    candidate = {sym: net for sym, net in zip(symbols, pool.map(self.sina_member, symbols))
                                 if net is not None}
                # The source provides a trading date, not an exchange timestamp.
                candidate_stamps = [self.day.isoformat()] if candidate else []
            else:
                continue
            # If a batch is heavily degraded, compare providers as whole sets.
            # Combining disjoint rows would silently mix different net-flow measures.
            if len(candidate) > len(values):
                values, stamps, source = candidate, candidate_stamps, provider
            if values and len(values) / len(symbols) >= cfg["minimumCoverageBeforeFallback"]:
                break
        issues = [] if len(values) == len(symbols) else [f"核心成员有效同源资金 {len(values)}/{len(symbols)}"]
        return values, stamps, source if values else None, issues

    def indices(self, indices):
        cfg = self.cfg["indices"]
        values, stamps = {}, []
        for batch in chunks(indices, cfg["batchSize"]):
            url = cfg["url"].format(symbols=",".join(batch))
            try:
                raw = self.get(url, {}, cfg["referer"], raw=True)
                for symbol, quote in quote_records(raw):
                    if symbol not in batch:
                        continue
                    clock = dt.datetime.strptime(quote["stamp"], "%Y%m%d%H%M%S").replace(tzinfo=self.zone)
                    stamp = self.source_stamp(clock)
                    price = number(quote["close"])
                    if price and price > 0 and stamp:
                        values[symbol] = price
                        stamps.append(stamp)
            except (ValueError, TimeoutError):
                continue
        issues = [] if len(values) == len(indices) else [f"成长指数有效收盘 {len(values)}/{len(indices)}"]
        return values, stamps, "TENCENT" if values else None, issues


def fetch_observations(day, symbols, rules, *, now=None):
    feed = ObservationFeeds(rules, day, now)
    result = {"families": {}, "memberNet": {}, "indexClose": {}, "providerSources": {},
              "sourceTimes": {}, "issues": []}
    if feed.day != feed.now.date() or feed.now.time() < feed.close or feed.day.weekday() >= 5:
        result["issues"].append("仅在本交易日收盘后采入实时观测")
        return result
    universe = sorted({symbol for item in symbols if (symbol := symbol_for(item))})
    with ThreadPoolExecutor() as pool:
        tasks = {"families": pool.submit(feed.industries), "memberNet": pool.submit(feed.members, universe),
                 "indexClose": pool.submit(feed.indices, list(dict.fromkeys(rules["growthIndices"])))}
        for field, task in tasks.items():
            try:
                values, stamps, provider, issues = task.result()
            except Exception as exc:
                values, stamps, provider, issues = {}, [], None, [f"{field} 暂缺（{type(exc).__name__}）"]
            result[field] = values
            result["providerSources"][field] = provider
            if stamps:
                result["sourceTimes"][field] = {"first": min(stamps), "last": max(stamps)}
            result["issues"].extend(issues)
    return result
