"""Read the documented Fuyao REST resources. All exported strings are credential-free."""
import datetime as dt
import math
import re
import time
from urllib.parse import urlsplit, parse_qs
from email.utils import parsedate_to_datetime

import requests

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.review.reason_config import load_config

ORIGIN = "https://fuyao.aicubes.cn"
POOL = "/api/a-share/special-data/limit-up-pool"
NEWS = "/api/news/anomaly/analysis"
TODAY = "/api/a-share/special-data/anomaly-analysis-list"
STATS = "/api/a-share/special-data/limit-up-statistics"
SOURCE = "hithink"
MESSAGES = {"ok": "扶摇接口验证成功", "missing_key": "待配置扶摇 API",
            "auth_required": "授权无效，请核对密钥", "permission_denied": "当前密钥缺少该接口权限",
            "rate_limited": "扶摇限流，请在冷却后重试", "unavailable": "来源暂不可用或响应未通过核验",
            "partial": "部分来源或原因暂缺，已保留核验记录"}


class SourceError(Exception):
    def __init__(self, state):
        self.state = state
        super().__init__(MESSAGES[state])


def outcome(http, code):
    for status, business, state in ((401, 2001, "auth_required"), (403, 2003, "permission_denied"),
                                   (429, 4001, "rate_limited")):
        if http == status or str(code) in (str(business), str(status)):
            return state
    return "ok" if http == 200 and str(code) == "0" else "unavailable"


def symbol(value):
    raw = str(value or "").upper().strip()
    m = re.fullmatch(r"(?:(SH|SZ))?(\d{6})(?:\.(SH|SZ))?", raw)
    if not m:
        return None
    code = m[2]
    exchange = "SH" if code.startswith("6") else "SZ" if code.startswith(("00", "30")) else None
    if exchange and all(not tag or tag == exchange for tag in (m[1], m[3])):
        return exchange.lower() + code
    return None


def source_time(value):
    if type(value) not in (int, float):
        return None
    try:
        return dt.datetime.fromtimestamp(value / 1000, SHANGHAI)
    except (ValueError, OverflowError, OSError):
        return None


def text_field(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def parse_pool_row(row, cfg):
    if not isinstance(row, dict):
        return None
    key = symbol(row.get("ticker") or row.get("thscode"))
    if not key or (row.get("thscode") and symbol(row["thscode"]) != key):
        return None
    raw = text_field(row.get("limit_up_reason"))
    delim = "|".join(re.escape(sep) for sep in cfg["reason_separators"])
    tags = list(dict.fromkeys(tag.strip() for tag in re.split(delim, raw or "") if tag.strip()))
    extra = {field: row[field] for field in ("continue_day_cnt", "seal_money", "open_times")
             if type(row.get(field)) in (float, int) and math.isfinite(row[field]) and row[field] >= 0}
    if re.fullmatch(r"\d\d:\d\d(?::\d\d)?", str(row.get("limit_up_time"))):
        extra["limit_up_time"] = row["limit_up_time"]
    return key, {"raw": raw if tags else None, "tags": tags, "continue": text_field(row.get("continue_day_text")), "extra": extra}


def analysis_record(row, cfg, *, fallback_time=None, requested=None):
    if not isinstance(row, dict):
        return None
    domain = str(row.get("domain") or "").upper()
    stock_domains = {"A_SHARES", "A_SHARE", "A_STOCK", "STOCK"}
    if domain and domain not in stock_domains:
        return None
    key = symbol(row.get("thscode"))
    try:
        link = urlsplit(str(row.get("link_url") or ""))
        official_link = (link.scheme == "https" and link.netloc == "flow.10jqka.com.cn"
                         and link.path.rstrip("/") == "/app/anomaly_analysis")
        query = parse_qs(link.query, keep_blank_values=True) if official_link else {}
    except ValueError:
        return None
    if any(len(query.get(field, ())) > 1 for field in ("thsHqCode", "marketId", "date")):
        return None
    link_code = query.get("thsHqCode", [None])[0]
    linked_symbol = symbol(link_code)
    if key and link_code and linked_symbol != key:
        return None
    if not key and not row.get("thscode"):
        if requested and (not link_code or linked_symbol == requested):
            key = requested  # The official query was scoped to exactly this thscode.
        elif domain in stock_domains and query.get("date") and linked_symbol:
            key = linked_symbol
    if not key or requested and key != requested:
        return None
    # These are exchange identifiers in the provider's link, independent of our symbol convention.
    exchange = {"17": "sh", "33": "sz"}.get(query.get("marketId", [None])[0])
    if exchange and not key.startswith(exchange):
        return None
    stamp = source_time(row.get("create_time")) or source_time(row.get("last_anomaly_time")) or fallback_time
    if not stamp or query.get("date") and query["date"][0] != stamp.date().isoformat():
        return None
    body = row.get("analysis_content")
    summary = text_field(body)
    keywords = row.get("key_word_list", row.get("keyword_list"))
    keywords = list(dict.fromkeys(x.strip() for x in keywords if text_field(x))) if isinstance(keywords, list) else []
    if not summary and not keywords:
        return None
    up = row.get("tag_code") == "LIMIT_UP" or row.get("tag_name") == "涨停"
    latest = max((t for field in ("create_time", "last_anomaly_time", "first_publish_time", "tag_code_update_time")
                  if (t := source_time(row.get(field)))), default=stamp)
    return (stamp.date().isoformat(), key), (up, latest.timestamp()), {
        "summary": summary[:cfg["max_summary_chars"]] if summary else None,
        "fullText": body if summary else None, "keywords": keywords}


def contains_key(value, key):
    if isinstance(value, dict):
        return any(contains_key(k, key) or contains_key(v, key) for k, v in value.items())
    if isinstance(value, list):
        return any(contains_key(item, key) for item in value)
    return isinstance(value, str) and key in value


class Fuyao:
    def __init__(self, key, cfg=None, *, get=requests.get, sleep=time.sleep, clock=time.monotonic):
        self.key, self.cfg = key, cfg or load_config()
        self.get, self.sleep, self.clock = get, sleep, clock
        self.next_call = self.cooldown = 0
        self.auth_invalid = False
        self.denied_paths = set()

    def request(self, path, params):
        if not self.key:
            raise SourceError("missing_key")
        if path in self.denied_paths:
            raise SourceError("permission_denied")
        if self.auth_invalid:
            raise SourceError("auth_required")
        if self.cooldown > self.clock():
            raise SourceError("rate_limited")
        for attempt in range(self.cfg["retries"] + 1):
            self.sleep(max(0, self.next_call - self.clock()))
            self.next_call = self.clock() + self.cfg["request_interval_seconds"]
            retry_after = 0
            try:
                with self.get(ORIGIN + path, params=params, headers={"X-api-key": self.key},
                              timeout=self.cfg["timeout_seconds"], allow_redirects=False) as response:
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = {}
                    if not isinstance(payload, dict):
                        payload = {}
                    state = outcome(response.status_code, payload.get("code"))
                    if state == "rate_limited":
                        retry = str(getattr(response, "headers", {}).get("Retry-After", ""))
                        if retry.isascii() and retry.isdigit():
                            retry_after = float(retry)
                        elif retry:
                            try:
                                retry_after = max(0, parsedate_to_datetime(retry).timestamp() - time.time())
                            except (TypeError, ValueError, OverflowError):
                                pass
                        retry_after = min(retry_after, self.cfg["max_cooldown_seconds"])
                    if state == "ok":
                        data = payload.get("data")
                        # Do not persist or echo a provider accidentally reflecting the header in a field.
                        if not isinstance(data, dict) or contains_key(data, self.key):
                            raise SourceError("unavailable")
                        return data
            except (requests.RequestException, TimeoutError, OSError):
                state = "unavailable"
            if state == "permission_denied":
                self.denied_paths.add(path)
            if state == "auth_required":
                self.auth_invalid = True
            if state != "rate_limited":
                raise SourceError(state)
            if retry_after > self.cfg["backoff_cap_seconds"]:
                # A long provider hold belongs to the scheduler, not a sleeping worker.
                self.cooldown = self.clock() + max(retry_after, self.cfg["cooldown_seconds"])
                raise SourceError("rate_limited")
            if attempt < self.cfg["retries"]:
                self.sleep(max(retry_after, min(self.cfg["backoff_cap_seconds"], self.cfg["backoff_seconds"] * 2**attempt)))
        self.cooldown = self.clock() + max(retry_after, self.cfg["cooldown_seconds"])
        raise SourceError("rate_limited")

    def pool(self, day):
        start = dt.datetime.combine(dt.date.fromisoformat(day), dt.time.min, SHANGHAI)
        page, found, seen, total = 1, {}, set(), None
        while True:
            try:
                data = self.request(POOL, {"date_ms": int(start.timestamp()*1000), "page": page, "size": self.cfg["page_size"]})
                rows, paging = data.get("item"), data.get("pagination")
                if not isinstance(rows, list) or not isinstance(paging, dict):
                    raise SourceError("unavailable")
                if (paging.get("page") != page or type(paging.get("pages")) is not int or type(paging.get("total")) is not int
                        or min(paging["pages"], paging["total"]) < 0 or not rows and paging["total"] > 0
                        or (total is not None and paging["total"] != total)):
                    raise SourceError("unavailable")
                total = paging["total"]
                if data.get("trade_date", day) != day:
                    raise SourceError("unavailable")
                before = len(seen)
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    identity = row.get("thscode") or row.get("ticker")
                    if isinstance(identity, str):
                        seen.add(identity)
                    value = parse_pool_row(row, self.cfg)
                    if value:
                        found[value[0]] = value[1]
                if page >= paging["pages"]:
                    if len(seen) != total:
                        raise SourceError("partial")
                    return found, []
                if before == len(seen):
                    raise SourceError("partial")
                page += 1
            except SourceError as exc:
                return found, [exc.state]

    def stats(self, day):
        data = self.request(STATS, {"date": day})
        if data.get("trade_date") != day:
            raise SourceError("unavailable")
        out = {"trade_date": day}
        if source_time(data.get("timestamp")):
            out["timestamp"] = data["timestamp"]
        for key in ("open_stock_count", "limit_up_stock_count", "touched_limit_up_stock_count"):
            if type(data.get(key)) is int and data[key] >= 0:
                out[key] = data[key]
        def ratio(raw):
            return type(raw) in (int, float) and 0 <= raw <= 1
        if ratio(data.get("seal_rate")):
            out["seal_rate"] = data["seal_rate"]
        for key in ("page_boards", "exact_boards"):
            if not isinstance(data.get(key), list):
                continue
            boards = []
            for row in data[key]:
                if not isinstance(row, dict) or type(row.get("stock_count")) is not int or row["stock_count"] < 0:
                    continue
                if key == "page_boards" and text_field(row.get("board_level")):
                    boards.append({"board_level": row["board_level"], "stock_count": row["stock_count"],
                                   "promotion_rate": row.get("promotion_rate") if ratio(row.get("promotion_rate")) else None})
                elif key == "exact_boards" and type(row.get("board_num")) is int and row["board_num"] > 0:
                    boards.append({"board_num": row["board_num"], "stock_count": row["stock_count"]})
            out[key] = boards
        if not any(k in out for k in ("seal_rate", "open_stock_count", "page_boards", "exact_boards")):
            raise SourceError("partial")
        return out

    def analyses(self, days, current_day, wanted):
        """News date bounds are calendar days; never request a long span over a holiday."""
        records = {d: {} for d in days}
        issues = {d: [] for d in days}

        def absorb(rows, targets, fallback=None, requested=None):
            for item in rows:
                parsed = analysis_record(item, self.cfg, fallback_time=fallback, requested=requested)
                if parsed:
                    (day, key), order, record = parsed
                    if day in targets and key in wanted[day] and (
                            key not in records[day] or order > records[day][key][0]):
                        records[day][key] = (order, record)

        def collect(group):
            try:
                data = self.request(NEWS, {"begin_date": group[0], "end_date": group[-1]})
                if not isinstance(data.get("items"), list):
                    raise SourceError("unavailable")
                absorb(data["items"], group)
                if data.get("was_truncated"):
                    if len(group) == 1:
                        day = group[0]
                        for sym in sorted(wanted[day]):
                            if sym in records[day] and records[day][sym][0][0]:
                                continue
                            detail = self.request(NEWS, {"begin_date": day, "end_date": day,
                                "thscode": sym[2:] + "." + sym[:2].upper()})
                            if not isinstance(detail.get("items"), list) or detail.get("was_truncated"):
                                issues[day].append("partial")
                            if isinstance(detail.get("items"), list):
                                absorb(detail["items"], [day], requested=sym)
                    else:
                        mid = len(group) // 2
                        collect(group[:mid])
                        collect(group[mid:])
            except SourceError as exc:
                for day in group:
                    issues[day].append(exc.state)
        group = []
        for day in sorted(days):
            if group and (dt.date.fromisoformat(day)-dt.date.fromisoformat(group[0])).days >= self.cfg["anomaly_batch_days"]:
                collect(group)
                group = []
            group.append(day)
        if group:
            collect(group)
        if current_day in wanted and any(sym not in records[current_day] or
                not records[current_day][sym][1]["summary"] for sym in wanted[current_day]):
            try:
                data = self.request(TODAY, {"tag_codes": "LIMIT_UP"})
                stamp = source_time(data.get("timestamp"))
                if not stamp or stamp.date().isoformat() != current_day or not isinstance(data.get("item"), list):
                    raise SourceError("unavailable")
                missing = {sym for sym in wanted[current_day] if sym not in records[current_day] or
                           not records[current_day][sym][1]["summary"] or not records[current_day][sym][0][0]}
                absorb([row for row in data["item"] if isinstance(row, dict)
                        and symbol(row.get("thscode")) in missing], [current_day], stamp)
            except SourceError as exc:
                issues[current_day].append(exc.state)
        return {d: {s: rec for s, (_, rec) in rows.items()} for d, rows in records.items()}, issues
