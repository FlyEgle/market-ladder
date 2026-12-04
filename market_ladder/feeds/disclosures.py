"""Bounded public feeds for the premarket catalyst shadow pool."""

from __future__ import annotations

import datetime as dt
import hashlib
from email.utils import parsedate_to_datetime
import io
import re
import time
from threading import Lock
from urllib.parse import urlencode
from urllib.parse import urljoin, urlsplit

import requests
from urllib3.util import Timeout

from market_ladder.feeds.market import QQUOTE, SHANGHAI, decimal, market_board, quote_records

HOT_LOCK = Lock()
CN = "https://www.cninfo.com.cn"
CN_NOTICE = f"{CN}/new/hisAnnouncement/query"
CN_PDF = "https://static.cninfo.com.cn/"
PDF_PAGE_LIMIT = 24
CN_PAGE = f"{CN}/new/commonUrl?url=disclosure/list/search"
CLS = "https://www.cls.cn"
CLS_FIELDS = {"app": "CailianpressWeb", "os": "web", "sv": "8.7.9"}
OVERSEAS = ("usIXIC", "usINX", "fuCL", "hf_XAU", "hf_XAG", "hf_CAD")
KEYWORDS = ("业绩预告", "业绩快报", "业绩预增", "重大合同", "中标", "控制权", "重组",
            "回购注销", "增持", "立案", "退市", "澄清", "收购", "股权转让", "问询函", "诉讼", "仲裁", "宣判", "判赔", "赔偿风险", "资产冻结", "诈骗案")
RISK_KEYWORDS = ("立案", "退市", "澄清", "取消中标", "终止", "问询函", "监管工作函", "诉讼", "仲裁", "宣判", "判赔", "赔偿风险", "资产冻结", "诈骗案")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"


class SourceError(RuntimeError):
    pass


class Restricted(SourceError):
    def __init__(self, message, value=None):
        super().__init__(message)
        now = clock()
        try:
            now = now + dt.timedelta(seconds=int(value))
        except (TypeError, ValueError, OverflowError):
            if value:
                try:
                    stamp = parsedate_to_datetime(value)
                    if stamp.tzinfo is not None:
                        now = stamp.astimezone(SHANGHAI)
                except (TypeError, ValueError, OverflowError):
                    pass
        self.retry_at = max(now, clock() + dt.timedelta(minutes=15)).isoformat(timespec="seconds")


def clock():
    return dt.datetime.now(SHANGHAI)


def obj(value):
    if not isinstance(value, dict):
        raise SourceError("返回结构已变化")
    return value


def records(value):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise SourceError("返回列表格式异常")
    return value


def plain(text):
    import html
    return html.unescape(re.sub(r"<[^>]*>", "", str(text or ""))).strip()


def code_symbol(code):
    text = str(code or "").lower().replace(".", "").strip()
    if re.fullmatch(r"\d{6}", text):
        text = ("sh" if text.startswith("6") else "sz") + text
    return text if market_board(text) else None


def safe_link(url, hosts):
    value = str(url or "")
    try:
        location = urlsplit(value)
        if (location.scheme == "https" and location.hostname in hosts and not location.username
                and not location.password and location.port in (None, 443)):
            return value
    except ValueError:
        pass
    return ""


class Feed:
    """One session per upstream and a bounded request budget per scan."""

    def __init__(self, ref, *, interval=.34, deadline=35):
        self.ref, self.interval = ref, interval
        self.deadline = time.monotonic() + deadline
        self.next_at = 0.
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": UA, "Referer": ref, "Accept": "*/*"})

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.http.close()

    def read(self, url, *, form=None, params=None, max_bytes=1_600_000):
        delay = max(0, self.next_at - time.monotonic())
        if time.monotonic() + delay >= self.deadline:
            raise SourceError("本轮采集已达时间上限")
        if delay:
            time.sleep(delay)
        self.next_at = time.monotonic() + self.interval
        headers = None if form is None else {"Origin": CN, "X-Requested-With": "XMLHttpRequest"}
        remaining = max(.2, self.deadline - time.monotonic())
        try:
            with self.http.request("POST" if form is not None else "GET", url, data=form, params=params,
                                   headers=headers, timeout=Timeout(total=remaining, connect=3, read=4),
                                   stream=True, allow_redirects=False) as response:
                if response.status_code in (403, 429):
                    raise Restricted(f"HTTP {response.status_code}，暂停该源", response.headers.get("Retry-After"))
                if response.status_code != 200:
                    raise SourceError(f"HTTP {response.status_code}")
                content = bytearray()
                for chunk in response.iter_content(32_768):
                    content.extend(chunk)
                    if len(content) > max_bytes or time.monotonic() > self.deadline:
                        raise SourceError("响应体超出本轮限制")
                return bytes(content)
        except requests.RequestException as error:
            raise SourceError(type(error).__name__) from None

    def get_json(self, *args, **kwargs):
        import json
        try:
            return obj(json.loads(self.read(*args, **kwargs)))
        except (ValueError, UnicodeError):
            raise SourceError("非 JSON 响应") from None


def classify_feed(found, errors, *, pages=0):
    return {"state": "partial" if errors and pages else "error" if errors else "ok", "count": len(found),
            "pages": pages, "errors": list(dict.fromkeys(errors))[:12],
            "newest": max((item.get("published") or "" for item in found.values()), default=""),
            "oldest": min((item.get("published") or "" for item in found.values()), default="")}


def cn_event(row, seen):
    code = code_symbol(row.get("secCode"))
    uid = str(row.get("announcementId") or "")
    title = plain(row.get("announcementTitle"))
    try:
        stamp = dt.datetime.fromtimestamp(int(row.get("announcementTime")) / 1000, SHANGHAI)
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    relative = str(row.get("adjunctUrl") or "")
    pdf_url = safe_link(urljoin(CN_PDF, relative), {"static.cninfo.com.cn"})
    if not code or not uid.isdigit() or not title or not pdf_url:
        return None
    exact = stamp.time() != dt.time()
    return {"source": "cninfo", "id": uid, "title": title, "url": pdf_url,
            "published": stamp.isoformat(timespec="seconds") if exact else stamp.date().isoformat(),
            "precision": "time" if exact else "date", "seen": seen.isoformat(timespec="seconds"),
            "stocks": {code: plain(row.get("secName"))}, "org": str(row.get("orgId") or "")}


def cninfo(start, end, *, keywords=KEYWORDS, stock=None, max_pages=3):
    found, errors, pages, retry_at = {}, [], 0, None
    with Feed(CN_PAGE) as feed:
        for word in keywords:
            try:
                for page in range(1, max_pages + 1):
                    data = feed.get_json(CN_NOTICE, form={
                        "pageNum": page, "pageSize": 50, "column": "szse", "tabName": "fulltext", "plate": "",
                        "stock": stock or "", "searchkey": word, "secid": "", "category": "", "trade": "",
                        "seDate": f"{start}~{end}", "sortName": "time", "sortType": "desc", "isHLtitle": "false",
                    })
                    rows = records(data.get("announcements") or [] if "announcements" in data else None)
                    if not isinstance(data.get("hasMore"), bool):
                        raise SourceError("巨潮翻页字段异常")
                    pages += 1
                    seen = clock()
                    for row in rows:
                        event = cn_event(row, seen)
                        if event:
                            found.setdefault(event["id"], event)
                    if not data["hasMore"]:
                        break
                    if not rows or page == max_pages:
                        errors.append(f"{word or '个股公告'}未回补完")
                        break
            except Restricted as error:
                errors.append(str(error))
                retry_at = error.retry_at
                break
            except SourceError as error:
                errors.append(f"{word or '个股公告'} {error}")
                if "时间上限" in str(error):
                    break
    result = classify_feed(found, errors, pages=pages)
    return list(found.values()), {**result, "retryAt": retry_at} if retry_at else result


def pdf_text(feed, url):
    from pypdf import PdfReader

    if not safe_link(url, {"static.cninfo.com.cn"}):
        raise SourceError("附件地址无效")
    data = feed.read(url, max_bytes=2_000_000)
    if not data.startswith(b"%PDF-"):
        raise SourceError("附件并非 PDF")
    from pypdf.errors import PyPdfError
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = reader.pages
        if len(pages) > PDF_PAGE_LIMIT:
            # The contract and impact sections can follow long financial tables.
            pages = [*pages[:12], *pages[-12:]]
        strings = [page.extract_text() or "" for page in pages]
    except (PyPdfError, ValueError, TypeError, IndexError):
        raise SourceError("PDF 文本暂无法读取") from None
    value = "\n".join(strings).strip()
    if not value:
        raise SourceError("PDF 无文本层")
    return value


def cls_signed(params):
    values = {**CLS_FIELDS, **params}
    query = urlencode(sorted(values.items()))
    values["sign"] = hashlib.md5(hashlib.sha1(query.encode()).hexdigest().encode()).hexdigest()
    return values


def cls_event(row, seen, *, red):
    try:
        uid = str(int(row["id"]))
        stamp = dt.datetime.fromtimestamp(int(row["ctime"]), SHANGHAI)
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return None
    if stamp > seen + dt.timedelta(minutes=1):
        return None
    level = str(row.get("level") or "")
    if not red and level not in ("A", "B"):
        return None
    title = plain(row.get("title")) or plain(row.get("brief"))[:220]
    if not title:
        return None
    stock_list = row.get("stock_list")
    stocks = {code: plain(item.get("name")) for item in (stock_list if isinstance(stock_list, list) else [])
              if isinstance(item, dict) and (code := code_symbol(item.get("StockID")))}
    topics = list(dict.fromkeys(plain(item.get(key)) for field, key in
                  (("subjects", "subject_name"), ("plate_list", "name"), ("plate_list", "plate_name"))
                  for item in (row.get(field) if isinstance(row.get(field), list) else [])
                  if isinstance(item, dict) and plain(item.get(key))))
    return {"source": "cls", "id": uid, "title": title[:220], "body": plain(row.get("content"))[:2500],
            "url": safe_link(row.get("shareurl"), {"www.cls.cn", "m.cls.cn", "api3.cls.cn"}) or f"{CLS}/detail/{uid}",
            "published": stamp.isoformat(timespec="seconds"), "precision": "time",
            "seen": seen.isoformat(timespec="seconds"), "level": level, "red": red,
            "stocks": stocks, "topics": topics}


def cls_page(feed, params, *, red):
    path = "v1/roll/get_roll_list" if red else "api/cache"
    data = feed.get_json(f"{CLS}/{path}", params=cls_signed(params))
    if data.get("errno") != 0:
        raise SourceError(f"财联社响应码 {data.get('errno')}")
    rows = records(obj(data.get("data")).get("roll_data"))
    usable = [row for row in rows if type(row.get("ctime")) is int and row["ctime"] > 0]
    if rows and not usable:
        raise SourceError("财联社时间字段缺失")
    return usable


def cls_electric(start, *, max_pages=12):
    found, errors, pages, retry_at = {}, [], 0, None
    with Feed(f"{CLS}/telegraph", interval=.5, deadline=20) as feed:
        cursor = int(clock().timestamp())
        floor = int(start.timestamp())
        restricted = False
        try:
            for _ in range(max_pages):
                rows = cls_page(feed, {"category": "red", "refresh_type": 1, "rn": 20, "last_time": cursor}, red=True)
                pages += 1
                seen = clock()
                if not rows:
                    if cursor > floor:
                        errors.append("加红列表未能覆盖至上次采集")
                    break
                for row in rows:
                    if floor < row["ctime"] <= cursor and (event := cls_event(row, seen, red=True)):
                        found.setdefault(event["id"], event)
                oldest = min(row["ctime"] for row in rows)
                if oldest <= floor:
                    break
                if oldest >= cursor:
                    errors.append("加红游标未前进")
                    break
                # Use a one-second overlap so several stories at a page boundary can be deduplicated by ID.
                cursor = oldest + 1 if oldest + 1 < cursor else oldest
            else:
                errors.append("财联社达到本轮翻页上限")
        except SourceError as error:
            errors.append(str(error))
            restricted = isinstance(error, Restricted)
            if restricted:
                retry_at = error.retry_at
        if errors and not pages and not restricted:
            try:
                rows = cls_page(feed, {"name": "telegraph"}, red=False)
                pages += 1
                seen = clock()
                for row in rows:
                    if floor < row["ctime"] and (event := cls_event(row, seen, red=False)):
                        found.setdefault(event["id"], event)
                errors.append("使用公开缓存最新一页，历史覆盖不完整")
            except SourceError as error:
                errors.append(str(error))
                if isinstance(error, Restricted):
                    retry_at = error.retry_at
    result = classify_feed(found, errors, pages=pages)
    return list(found.values()), {**result, "retryAt": retry_at} if retry_at else result


def tencent_market_fields(data):
    return re.findall(r'v_([^=\s]+)="([^"]*)"', data.decode("gb18030", errors="replace"))


def tencent_us_quote(fields):
    from zoneinfo import ZoneInfo
    timestamp = dt.datetime.fromisoformat(fields[30]).replace(tzinfo=ZoneInfo("America/New_York"))
    return timestamp, decimal(fields[3]), decimal(fields[4])


def overseas_rows(data, now):
    from zoneinfo import ZoneInfo
    rows = []
    for code, value in tencent_market_fields(data):
        if code not in OVERSEAS:
            continue
        try:
            if "~" in value:
                fields = value.split("~")
                name = fields[1]
                stamp, last, prior = tencent_us_quote(fields)
                delayed = fields[0] == "delay"
            else:
                fields = value.split(",")
                name, last, prior = fields[13], decimal(fields[0]), decimal(fields[7])
                stamp = dt.datetime.fromisoformat(f"{fields[12]}T{fields[6]}").replace(tzinfo=SHANGHAI)
                delayed = None
            eastern = now.astimezone(ZoneInfo("America/New_York"))
            quote_mode = ("延时快照" if delayed else "实时快照") if eastern.weekday() < 5 and dt.time(9,30) <= eastern.time() < dt.time(16) else "最近报价"
            if code.startswith("us") and stamp.astimezone(ZoneInfo("America/New_York")).time() >= dt.time(16):
                quote_mode = "美股收盘"
            age = now - stamp
            if not (last and prior and min(last, prior) > 0 and dt.timedelta(minutes=-5) <= age <= dt.timedelta(days=5)):
                continue
            rows.append({"code": code, "name": name, "change": float((last / prior - 1) * 100),
                         "stamp": stamp.astimezone(SHANGHAI).isoformat(timespec="seconds"),
                         "stale": age > dt.timedelta(hours=30), "delayed": delayed, "mode": quote_mode})
        except (ValueError, IndexError):
            continue
    return rows


def overseas():
    try:
        with Feed("https://gu.qq.com/", deadline=8) as feed:
            rows = overseas_rows(feed.read(QQUOTE + ",".join(OVERSEAS)), clock())
        usable = sum(not row["stale"] for row in rows)
        return {"state": "ok" if usable == len(OVERSEAS) else "partial", "count": usable, "rows": rows}
    except SourceError as error:
        result = {"state": "error", "errors": [str(error)], "count": 0, "rows": []}
        return {**result, "retryAt": error.retry_at} if isinstance(error, Restricted) else result


def auction_quotes(symbols):
    if not symbols:
        return {}
    with Feed("https://gu.qq.com/", deadline=8) as feed:
        return dict(quote_records(feed.read(QQUOTE + ",".join(sorted(symbols)))))


def popularity():
    """One optional market-wide list. Its absence never affects candidate eligibility."""
    from unittest.mock import patch
    from market_ladder.feeds.eastmoney import BoundedSource

    try:
        from adata.sentiment import hot
        with HOT_LOCK, patch.object(hot, "requests", BoundedSource()):
            rows = hot.Hot().hot_rank_100_ths().to_dict("records")
        ranks = {}
        for row in rows:
            symbol, rank = code_symbol(row.get("stock_code")), decimal(row.get("rank"))
            if symbol and rank is not None and rank == int(rank) and 1 <= rank <= 100:
                ranks[symbol] = min(int(rank), ranks.get(symbol, 101))
        if len(ranks) < 75:
            raise SourceError("免费热榜覆盖不足")
        return {"state": "ok", "count": len(ranks), "ranks": ranks,
                "stamp": clock().isoformat(timespec="seconds"), "name": "同花顺热股榜"}
    except (ImportError, AttributeError, KeyError, TypeError, ValueError, RuntimeError, requests.RequestException) as error:
        return {"state": "error", "count": 0, "errors": [type(error).__name__]}
