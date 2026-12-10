"""Primary policy releases and closed US sector returns for event research."""

import calendar
import datetime as dt
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import json
import re
from urllib.parse import urljoin
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from market_ladder.feeds.disclosures import (
    Feed, Restricted, SourceError, clock, plain, safe_link, tencent_market_fields, tencent_us_quote,
)
from market_ladder.feeds.market import QQUOTE, SHANGHAI, decimal
from market_ladder.paths import CONFIG_DIR

SASAC = "https://www.sasac.gov.cn/n2588020/n2588072/n2591064/n2591066/index.html"
SASAC_HOSTS = {"wap.sasac.gov.cn", "www.sasac.gov.cn"}
NVIDIA = "https://nvidianews.nvidia.com/cats/press_release.xml"
NASDAQ = "https://api.nasdaq.com/api/quote/"
NVIDIA_HOSTS = {"nvidianews.nvidia.com", "investor.nvidia.com"}
US_TZ = ZoneInfo("America/New_York")
with (CONFIG_DIR / "topic_aliases.json").open(encoding="utf-8") as config:
    US_SECTORS = json.load(config)["usSectors"]


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.current = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.current = dict(attrs).get("href")
            self.parts = []

    def handle_data(self, data):
        if self.current:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.current:
            self.links.append((self.current, plain("".join(self.parts))))
            self.current = None


def research_source_error(error, *, rows=()):
    result = {"state": "partial" if rows else "error", "count": len(rows), "rows": list(rows),
              "errors": [str(error) if isinstance(error, SourceError) else type(error).__name__]}
    if isinstance(error, Restricted):
        result["retryAt"] = error.retry_at
    return result


def regulator_events(start):
    releases = []
    try:
        with Feed(SASAC, interval=.6, deadline=4) as feed:
            parser = Links()
            parser.feed(feed.read(SASAC).decode("utf-8", errors="replace"))
            relevant = [(url, match[1], title) for link, title in parser.links
                        if (match := re.search(r"关于组建(.{3,40}?有限公司)的公告", title))
                        and (url := safe_link(urljoin(SASAC, link), SASAC_HOSTS))]
            for url, subject, title in list(dict.fromkeys(relevant))[:2]:
                body = plain(feed.read(url).decode("utf-8", errors="replace"))
                found = re.search(r"(20\d{2})年\s*(\d{1,2})月\s*(\d{1,2})日", body)
                if not found or (published := dt.date(*map(int, found.groups()))) < start:
                    continue
                releases.append({"source": "sasac", "id": url, "title": title, "url": url, "published": published.isoformat(),
                                 "precision": "date", "seen": clock().isoformat(timespec="seconds"), "stocks": {},
                                 "review": {"kind": "央企组建", "status": "verified", "subject": subject,
                                            "note": "国资委正式公告确认组建"}})
    except (SourceError, ValueError) as error:
        return research_source_error(error, rows=releases)
    return {"state": "ok", "count": len(releases), "rows": releases}


def closed_returns(payload, now):
    result = payload["chart"]["result"][0]
    closes = result["indicators"]["quote"][0]["close"]
    sessions = [(dt.datetime.fromtimestamp(stamp, US_TZ).date(), value) for stamp, value in zip(result["timestamp"], closes)]
    return completed_returns(sessions, now)


def nasdaq_returns(payload, now):
    rows = payload["data"]["tradesTable"]["rows"]
    return completed_returns([(dt.datetime.strptime(row["date"], "%m/%d/%Y").date(),
                               row["close"].strip("$").replace(",", "")) for row in rows], now)


def completed_returns(sessions, now):
    good = {}
    for session, value in sessions:
        close_time = dt.datetime.combine(session, us_close_time(session), US_TZ).astimezone(SHANGHAI)
        if close_time <= now and (price := decimal(value)) and price > 0:
            good[session] = (price, close_time)
    if len(good) < 2:
        raise ValueError("已收盘历史日线不足")
    previous, latest = sorted(good)[-2:]
    return previous, latest, good[latest][1], float((good[latest][0] / good[previous][0] - 1) * 100)


def nvidia_releases(content, fetched):
    for item in ElementTree.fromstring(content).findall("./channel/item")[:15]:
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError):
            continue
        url = safe_link(item.findtext("link"), NVIDIA_HOSTS)
        title = plain(item.findtext("title"))
        message = title + " " + plain(item.findtext("description"))
        if not (url and title and published.tzinfo and published <= fetched and
                re.search(r"financial results|launch|introduc|unveil|deploy|partner", title, re.I)):
            continue
        if re.search(r"optical|photonics|networking|光通信", message, re.I):
            topics = ["光模块", "光通信"]
        elif re.search(r"data.?cent|gpu|blackwell|rubin|accelerat|computing", message, re.I):
            topics = ["算力", "英伟达概念"]
        else:
            continue
        yield {"source": "us-ir", "id": url, "title": title, "url": url, "issuer": "NVDA",
               "published": published.astimezone(SHANGHAI).isoformat(timespec="seconds"), "precision": "time",
               "seen": fetched.isoformat(timespec="seconds"), "topics": topics, "stocks": {},
               "review": {"kind": "美股公司公告", "status": "verified", "note": "英伟达官方新闻稿"}}


def us_thanksgiving(year):
    november = dt.date(year, 11, 1)
    return november + dt.timedelta(days=(3 - november.weekday()) % 7 + 21)


def good_friday(year):
    # Gregorian computus, followed by a two-day offset from Easter Sunday.
    century, remainder = divmod(year, 100)
    leap, ordinary = divmod(century, 4)
    lunar = (19 * (year % 19) + century - leap - (century - (century + 8) // 25 + 1) // 3 + 15) % 30
    days = (32 + 2 * ordinary + 2 * (remainder // 4) - lunar - remainder % 4) % 7
    month, day = divmod(lunar + days - 7 * ((year % 19 + 11 * lunar + 22 * days) // 451) + 114, 31)
    return dt.date(year, month, day + 1) - dt.timedelta(days=2)


def us_trading_day(day):
    weekday, year = day.weekday(), day.year
    if weekday >= 5:
        return False
    month, number = day.month, day.day
    if (month == 1 and (number == 1 or number == 2 and weekday == 0 or 15 <= number <= 21 and weekday == 0)
            or month == 2 and 15 <= number <= 21 and weekday == 0
            or month == 5 and weekday == 0 and number > calendar.monthrange(year, 5)[1] - 7
            or month == 9 and number <= 7 and weekday == 0):
        return False
    for holiday_month, holiday_day in ((6, 19), (7, 4), (12, 25)):
        if holiday_month == 6 and year < 2022:
            continue
        holiday = dt.date(year, holiday_month, holiday_day)
        if holiday.weekday() in (5, 6):
            holiday += dt.timedelta(days=-1 if holiday.weekday() == 5 else 1)
        if day == holiday:
            return False
    return day not in (good_friday(year), us_thanksgiving(year))


def us_close_time(day):
    half_day = day == us_thanksgiving(day.year) + dt.timedelta(days=1) or (day.month, day.day) in ((7, 3), (12, 24))
    return dt.time(13 if half_day else 16)


def latest_closed_us(now):
    eastern = now.astimezone(US_TZ)
    day = eastern.date()
    if eastern.time() < us_close_time(day):
        day -= dt.timedelta(days=1)
    while not us_trading_day(day):
        day -= dt.timedelta(days=1)
    return day


def tencent_returns(data, now, symbols):
    quotes = {}
    for code, value in tencent_market_fields(data):
        symbol = code.removeprefix("us")
        if not code.startswith("us") or symbol not in symbols:
            continue
        try:
            stamp, last, prior = tencent_us_quote(value.split("~"))
        except (ValueError, IndexError):
            continue
        session = stamp.date()
        close_time = us_close_time(session)
        if (not last or not prior or min(last, prior) <= 0 or not us_trading_day(session)
                or stamp.time() < close_time or stamp > now):
            continue
        close = dt.datetime.combine(session, close_time, US_TZ).astimezone(SHANGHAI)
        quotes[symbol] = (latest_closed_us(close - dt.timedelta(seconds=1)), session, close, float((last / prior - 1) * 100))
    return quotes


def overnight_sectors(now, provider_retry=None):
    symbols = ("SPY", *US_SECTORS)
    latest = latest_closed_us(now)
    errors, releases, quotes, providers = [], [], {}, {}
    retry = {name: until for name, until in (provider_retry or {}).items() if dt.datetime.fromisoformat(until) > now}

    def preserve(symbol, value, provider):
        if symbol not in quotes or value[1] > quotes[symbol][1]:
            quotes[symbol] = value
            providers[symbol] = provider

    def missing():
        return [symbol for symbol in symbols if symbol not in quotes or quotes[symbol][1] < latest]

    def restricted(provider, error):
        retry[provider] = error.retry_at
        errors.append(f"{provider} {error}")

    if "腾讯" not in retry:
        try:
            with Feed("https://gu.qq.com/", deadline=7) as feed:
                raw = feed.read(QQUOTE + ",".join("us" + symbol for symbol in symbols))
            for symbol, value in tencent_returns(raw, now, symbols).items():
                preserve(symbol, value, "腾讯")
        except Restricted as error:
            restricted("腾讯", error)
        except SourceError as error:
            errors.append(f"腾讯 {error}")

    us_date = now.astimezone(US_TZ).date()
    for provider, referer in (("Nasdaq", "https://www.nasdaq.com/"), ("Yahoo", "https://finance.yahoo.com/")):
        needed = missing()
        if not needed or provider in retry:
            continue
        with Feed(referer, interval=.5, deadline=9) as feed:
            feed.http.headers.update({"Accept": "application/json, text/plain, */*"})
            for symbol in needed:
                try:
                    if provider == "Nasdaq":
                        payload = feed.get_json(NASDAQ + symbol + "/historical", params={"assetclass": "etf", "limit": 8,
                            "fromdate": (us_date - dt.timedelta(days=10)).isoformat(), "todate": us_date.isoformat()})
                        value = nasdaq_returns(payload, now)
                    else:
                        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
                        value = closed_returns(feed.get_json(url, params={"interval": "1d",
                            "period1": int((now - dt.timedelta(days=10)).timestamp()), "period2": int(now.timestamp())}), now)
                    preserve(symbol, value, provider)
                except Restricted as error:
                    restricted(provider, error)
                    break
                except (SourceError, ValueError, KeyError, TypeError, IndexError):
                    errors.append(f"{provider} {symbol} 待核")

    rows = []
    if benchmark := quotes.get("SPY"):
        for symbol, (name, topics) in US_SECTORS.items():
            value = quotes.get(symbol)
            if not value or value[:2] != benchmark[:2]:
                continue
            previous, session, close, change = value
            provider = providers[symbol]
            url = {"腾讯": f"https://gu.qq.com/us{symbol}", "Nasdaq": f"https://www.nasdaq.com/market-activity/etf/{symbol.lower()}/historical",
                   "Yahoo": f"https://finance.yahoo.com/quote/{symbol}/"}[provider]
            rows.append({"symbol": symbol, "title": name, "change": change, "relative": change - benchmark[-1],
                         "session": session.isoformat(), "previous": previous.isoformat(),
                         "closeAt": close.isoformat(timespec="seconds"), "stale": session != latest,
                         "topics": topics, "provider": provider, "benchmarkProvider": providers["SPY"], "url": url})
    if any(row["symbol"] == "SMH" and not row["stale"] and row["relative"] >= 1 and row["change"] >= .5 for row in rows):
        try:
            with Feed("https://investor.nvidia.com/", deadline=6) as feed:
                releases = list(nvidia_releases(feed.read(NVIDIA), clock()))
        except (SourceError, ElementTree.ParseError, ValueError, TypeError) as error:
            errors.append(f"英伟达公告 {type(error).__name__}")
    fresh = sum(not row["stale"] for row in rows)
    if fresh < len(US_SECTORS):
        errors.append("美股板块尚未全部更新至最近收盘")
    return {"state": "ok" if fresh == len(US_SECTORS) and not errors else "partial" if rows else "error",
            "count": fresh, "rows": rows, "releases": releases, "errors": errors, "providerRetry": retry}


def start_us_landscape(now, previous=None):
    """Launch optional US research alongside the domestic sources."""
    from market_ladder.feeds.us_landscape import LandscapeScan
    return LandscapeScan(now, previous)
