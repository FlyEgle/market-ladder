"""Optional, point-in-time US industry and cross-asset context for premarket research."""
import csv
import datetime as dt
import hashlib
import io
import json
import queue
import statistics
import threading
import time

from market_ladder.feeds.disclosures import Feed, SourceError, tencent_market_fields, tencent_us_quote
from market_ladder.feeds.event_research import latest_closed_us, us_close_time
from market_ladder.feeds.market import QQUOTE, decimal
from market_ladder.paths import CONFIG_DIR

CBOE = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
TREASURY = "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv"


def config():
    with (CONFIG_DIR / "us_landscape.json").open(encoding="utf-8") as source:
        return json.load(source)


def fetch_quotes(symbols, now, session, seconds):
    requested = set(symbols)
    with Feed("https://gu.qq.com/", deadline=seconds) as feed:
        data = feed.read(QQUOTE + ",".join("us" + code for code in symbols))
    result = {}
    for code, value in tencent_market_fields(data):
        symbol = code.removeprefix("us")
        if not code.startswith("us") or symbol not in requested:
            continue
        try:
            stamp, last, prior = tencent_us_quote(value.split("~"))
        except (ValueError, IndexError):
            continue
        if (not last or not prior or min(prior, last) <= 0 or stamp.date() != session
                or stamp.time() < us_close_time(session) or stamp > now):
            continue
        result[symbol] = {"level": float(last), "change": float((last / prior - 1) * 100),
                          "provider": "腾讯美股", "session": session.isoformat()}
    return result


def dated_rows(raw):
    result = {}
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
        value = row.get("Date") or row.get("DATE")
        try:
            day = dt.datetime.strptime(value, "%m/%d/%Y").date()
        except (ValueError, TypeError):
            continue
        result[day] = row
    return result


def macro_daily(source, instruments, now, session, seconds):
    def treasury_year(feed, year):
        return dated_rows(feed.read(f"{TREASURY}/{year}/all",
                                    params={"type": "daily_treasury_yield_curve", "field_tdr_date_value": year,
                                            "page": "", "_format": "csv"}))

    if source == "cboe":
        with Feed("https://www.cboe.com/", deadline=seconds) as feed:
            rows = dated_rows(feed.read(CBOE))
        provider = "Cboe"
    else:
        with Feed("https://home.treasury.gov/", deadline=seconds) as feed:
            rows = treasury_year(feed, session.year)
            if session in rows and not any(day < session for day in rows):
                rows.update(treasury_year(feed, session.year - 1))
        provider = "美国财政部"
    days = sorted(day for day in rows if day <= session)
    if len(days) < 2 or days[-1] != session:
        return {}
    quotes = {}
    for item in instruments:
        column = item.get("column", "CLOSE")
        prior, level = (decimal(rows[day].get(column)) for day in days[-2:])
        if level is None or prior is None:
            continue
        if item["changeUnit"] == "bp":
            change = (level - prior) * 100
        elif prior > 0:
            change = (level / prior - 1) * 100
        else:
            continue
        quotes[item["symbol"]] = {"level": float(level), "change": float(change),
                                  "session": session.isoformat(), "provider": provider}
    return quotes


def group_row(group, quotes, required):
    symbols = list(dict.fromkeys(group["symbols"]))
    members = [quotes[symbol]["change"] for symbol in symbols if symbol in quotes]
    usable = bool(members) and len(members) >= required * len(symbols)
    return {**group, "available": len(members), "total": len(symbols), "status": "OK" if usable else "MISSING",
            "change": statistics.mean(members) if usable else None}


def summarize(settings, quotes, now, session, signature):
    policy = settings["policy"]
    groups = [group_row(row, quotes, policy["minimumCoverage"]) for row in settings["chains"]]
    groups.sort(key=lambda row: (row["change"] is None, -(row["change"] or 0), row["name"]))
    rotation = {key: group_row(group, quotes, policy["minimumCoverage"])
                for key, group in settings["rotation"].items()}
    returns = [rotation.get(key, {}).get("change") for key in ("offense", "defense")]
    spread = None if None in returns else returns[0] - returns[1]
    style = "UNKNOWN"
    if spread is not None:
        threshold = policy["styleSpreadPoints"]
        style = "进攻占优" if spread > threshold else "防御占优" if spread < -threshold else "风格均衡"
    macro = [{**item, **quotes.get(item["symbol"], {}), "status": "OK" if item["symbol"] in quotes else "MISSING"}
             for item in settings["macro"]]
    expected = {code for group in [*groups, *rotation.values()] for code in group["symbols"]}
    expected.update(item["symbol"] for item in macro)
    available = len(expected.intersection(quotes))
    return {"state": "ok" if expected and available == len(expected) else "partial" if available else "error",
            "asOf": now.isoformat(timespec="seconds"), "session": session.isoformat(), "signature": signature,
            "count": available, "quotes": quotes, "groups": groups, "rotation": rotation,
            "style": style, "spread": spread, "macro": macro}


class LandscapeScan:
    """Workers own HTTP sessions only. The domestic pipeline never joins a slow network worker."""

    def __init__(self, now, previous=None, settings=None):
        self.settings = settings if settings is not None else config()
        self.now, self.session = now, latest_closed_us(now)
        self.signature = hashlib.sha256(json.dumps(self.settings, sort_keys=True).encode()).hexdigest()
        self.lock, self.done, self.quotes = threading.Lock(), threading.Event(), {}
        previous = previous or {}
        self.cached = None
        policy = self.settings["policy"]
        if previous.get("session") == self.session.isoformat() and previous.get("signature") == self.signature:
            try:
                age = now - dt.datetime.fromisoformat(previous["asOf"])
            except (ValueError, TypeError, KeyError):
                age = dt.timedelta(seconds=-1)
            if age >= dt.timedelta():
                self.quotes.update(previous.get("quotes", {}))
                if previous.get("state") == "ok" or age < dt.timedelta(minutes=policy["retryMinutes"]):
                    self.cached = previous
                    self.done.set()
                    return
        macro = self.settings["macro"]
        symbols = {symbol for group in [*self.settings["chains"], *self.settings["rotation"].values()]
                   for symbol in group["symbols"]}
        symbols.update(item["symbol"] for item in macro if item["feed"] == "tencent")
        missing = sorted(symbols - self.quotes.keys())
        size = policy["quoteBatch"]
        jobs = queue.Queue()
        for start in range(0, len(missing), size):
            jobs.put((fetch_quotes, (missing[start:start + size],)))
        for name in ("cboe", "treasury"):
            items = [item for item in macro if item["feed"] == name and item["symbol"] not in self.quotes]
            if items:
                jobs.put((macro_daily, (name, items)))
        self.workers = min(jobs.qsize(), policy["workers"])
        self.deadline = time.monotonic() + policy["sourceSeconds"]
        if not self.workers:
            self.done.set()
        for _ in range(self.workers):
            threading.Thread(target=self._collect, args=(jobs,), name="catalyst-us-context", daemon=True).start()

    def _collect(self, jobs):
        try:
            while (remaining := self.deadline - time.monotonic()) > 0:
                try:
                    method, args = jobs.get_nowait()
                except queue.Empty:
                    break
                try:
                    rows = method(*args, self.now, self.session, remaining)
                except (SourceError, ValueError, OSError, TypeError, csv.Error):
                    continue
                if time.monotonic() <= self.deadline:
                    with self.lock:
                        self.quotes.update(rows)
        finally:
            with self.lock:
                self.workers -= 1
                if not self.workers:
                    self.done.set()

    def report(self):
        if self.cached is not None:
            return self.cached
        with self.lock:
            quotes = dict(self.quotes)
        return summarize(self.settings, quotes, self.now, self.session, self.signature)
