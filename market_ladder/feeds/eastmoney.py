"""Bounded Eastmoney disclosure and news requests."""

import html
import logging
import json
import re
import time
from threading import Lock

import requests

from market_ladder.feeds.http import http_json

LOG = logging.getLogger("dashboard")
NOTICE_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
NEWS_URL = "https://search-api-web.eastmoney.com/search/jsonp"
MAJOR = re.compile(
    "重大资产重组|重大资产购买|重大合同|停牌|复牌|立案|行政处罚|风险警示|退市|"
    "业绩预告|业绩快报|异常波动|控制权|股份回购|减持|增持|诉讼|仲裁|中标|权益分派"
)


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


def clean(value):
    return html.unescape(re.sub(r"<[^>]*>", "", str(value or ""))).strip()


def safe_url(value):
    url = str(value or "")
    return url if re.fullmatch(r"https?://[^\s]+", url) else ""


def make_feed_item(kind, title, published, provider, url):
    return {"kind": kind, "title": title, "date": published, "source": provider,
            "url": url, "major": kind == "notice" and bool(MAJOR.search(title))}


def announcements(stock, day):
    code = stock["code"]
    data = http_json(NOTICE_URL, {"sr": -1, "page_size": 12, "page_index": 1, "ann_type": "A",
                                 "client_source": "web", "stock_list": code}, "https://data.eastmoney.com/")
    records = data.get("data")
    if not isinstance(records, dict) or "list" not in records:
        raise ValueError("公告接口无有效列表")
    output = []
    for row in records["list"] or []:
        published = str(row.get("notice_date", ""))[:10]
        title = clean(row.get("title"))
        article = str(row.get("art_code", ""))
        if not title or not published or published > day.isoformat():
            continue
        if not re.fullmatch(r"AN\d+", article):
            continue
        url = f"https://data.eastmoney.com/notices/detail/{code}/{article}.html"
        output.append(make_feed_item("notice", title, published, "上市公司公告 · 东方财富收录", url))
    return output[:8]


def related_news(stock, day):
    code = stock["code"]
    callback = "jQuery35108737196120435794_1668413766680"
    body = {"uid": "", "keyword": code, "type": ["cmsArticleWebOld"],
            "client": "web", "clientVersion": "curr", "clientType": "web",
            "param": {"cmsArticleWebOld": {"searchScope": "default", "sort": "default",
                                         "pageIndex": 1, "pageSize": 10,
                                         "preTag": "<em>", "postTag": "</em>"}}}
    result = http_json(NEWS_URL, {"cb": callback, "param": json.dumps(body, ensure_ascii=False)},
                       f"https://so.eastmoney.com/news/s?keyword={code}", callback=callback)
    results = result.get("result", {}).get("cmsArticleWebOld")
    if results is None:
        raise ValueError("资讯接口无有效列表")
    output = []
    for row in results:
        title = clean(row.get("title"))
        contents = clean(row.get("content"))
        name = stock["name"].strip()
        if not title or (name not in title + contents and not re.search(rf"\b{code}\b", title + contents)):
            continue
        published = str(row.get("date", ""))[:19]
        if not published or published[:10] > day.isoformat():
            continue
        article = str(row.get("code", ""))
        url = safe_url(row.get("url"))
        if not url and article.isdigit():
            url = f"https://finance.eastmoney.com/a/{article}.html"
        if url:
            output.append(make_feed_item("news", title, published, clean(row.get("mediaName")) or "东方财富资讯", url))
    return output[:6]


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
