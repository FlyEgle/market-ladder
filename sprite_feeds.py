"""Bounded, read-only free feeds for the observation pool."""

import concurrent.futures
import datetime as dt
import logging
import math
import socket
import time
from contextlib import suppress

import requests

from market_data import QQUOTE, SHANGHAI, api_rows, decimal, limit_price, local_tdx, quote_records, risky_name, source_code
from sprite_signals import Bar, Snapshot, segment

LOG = logging.getLogger("sprite")
DAY_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"


def fresh(point, now):
    return point is not None and -2 <= now - point.timestamp <= 9 and segment(point.timestamp) == segment(now)


def point(symbol, stamp, source, price, amount, lots, upper, low, high):
    values = [decimal(value) for value in (price, amount, lots, upper, low, high)]
    if any(value is None or value <= 0 for value in values):
        return None
    price, amount, lots, upper, low, high = map(float, values)
    if not all(map(math.isfinite, (price, amount, lots, upper, low, high))):
        return None
    shares = lots * 100
    if not low - .02 <= price <= min(high + .02, upper + .001) or not low - .05 <= amount / shares <= high + .05:
        return None
    return Snapshot(symbol, stamp, price, amount, shares, upper, source)


def tencent_point(symbol, row):
    previous = row["previous"]
    if not previous or previous <= 0 or row["upper"] != limit_price(previous, symbol) or risky_name(row["name"]):
        return None
    try:
        timestamp = dt.datetime.strptime(row["stamp"], "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI).timestamp()
    except ValueError:
        return None
    return point(symbol, timestamp, "腾讯", row["close"], row["amount"], row["lots"], row["upper"], row["low"], row["high"])


def tdx_point(symbol, row, day):
    previous = decimal(row.get("last_close"))
    if not previous or previous <= 0:
        return None
    try:
        stamp = dt.datetime.combine(day, dt.time.fromisoformat(str(row.get("servertime"))), SHANGHAI).timestamp()
    except ValueError:
        return None
    return point(symbol, stamp, "通达信", row.get("price"), row.get("amount"), row.get("vol"),
                 limit_price(previous, symbol), row.get("low"), row.get("high"))


def connect_best(provider, preferred, *, history=False):
    Quotes, hosts = local_tdx(provider)
    addresses = list(dict.fromkeys((host, port) for _, host, port in hosts if port == 7709))
    if preferred:
        addresses = [preferred, *(item for item in addresses if item != preferred)]

    def latency(address):
        begin = time.monotonic()
        try:
            with socket.create_connection(address, timeout=1.2):
                return time.monotonic() - begin, address
        except OSError:
            return math.inf, address

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        ranked = sorted(executor.map(latency, addresses))
    viable = [address for delay, address in ranked if delay < math.inf]
    if preferred in viable:
        viable = [preferred, *(address for address in viable if address != preferred)]
    for address in viable[:8]:
        client = None
        try:
            client = Quotes.factory(market="std", server=address, heartbeat=True, timeout=2,
                                    auto_retry=False, raise_exception=True)
            if history:
                rows = client.bars("600000", frequency="1m", offset=4)
                valid = not rows.empty and {"datetime", "amount", "high", "low"} <= set(rows.columns)
            else:
                rows = client.quotes(["600000"])
                valid = not rows.empty and any(tdx_point("sh600000", row, dt.datetime.now(SHANGHAI).date())
                                               for row in rows.to_dict("records"))
            if valid:
                LOG.info("通达信节点 %s 已通过%s字段校验", address[0], "分钟" if history else "报价")
                return client
        except Exception as error:
            LOG.debug("通达信 %s：%s", address[0], type(error).__name__)
        if client is not None:
            with suppress(Exception):
                client.close()
    return None


class QuotesFeed:
    def __init__(self, symbols, client=None):
        self.symbols = symbols
        self.tdx = client
        self.http = requests.Session()
        self.http.headers.update({"Referer": "https://gu.qq.com/", "User-Agent": "Mozilla/5.0"})
        self.suspend_until = 0
        self.errors = 0
        self.tdx_errors = 0
        self.last_verified = {}
        self.discarded = set()
        self.round_trip = None

    def poll(self):
        started = time.monotonic()
        tx = {}
        reported = set()
        if time.monotonic() >= self.suspend_until:
            try:
                result = self.http.get(QQUOTE + ",".join(self.symbols), timeout=(1.2, 1.6))
                if result.status_code in (403, 429):
                    wait = result.headers.get("Retry-After", "")
                    self.suspend_until = time.monotonic() + max(60, int(wait) if wait.isdigit() else 60)
                    LOG.warning("腾讯返回 %s，暂停请求至少 60 秒", result.status_code)
                result.raise_for_status()
                for symbol, row in quote_records(result.content):
                    reported.add(symbol)
                    if risky_name(row["name"]):
                        self.discarded.add(symbol)
                    parsed = tencent_point(symbol, row)
                    if parsed:
                        tx[symbol] = parsed
                if not tx:
                    raise ValueError("无有效腾讯报价")
                self.errors = 0
            except (requests.RequestException, ValueError):
                self.errors += 1
                if self.errors >= 3:
                    self.suspend_until = max(self.suspend_until, time.monotonic() + min(60, 3 * self.errors))
        raw = {}
        if self.tdx is not None:
            try:
                data = self.tdx.quotes([symbol[2:] for symbol in self.symbols])
                raw = {("sh" if row["market"] == 1 else "sz") + row["code"]: row for row in data.to_dict("records")}
                if not raw:
                    raise ValueError("无通达信报价")
                self.tdx_errors = 0
            except Exception as error:
                self.tdx_errors += 1
                if self.tdx_errors >= 3:
                    LOG.warning("通达信连续失败，切换腾讯热备：%s", type(error).__name__)
                    with suppress(Exception):
                        self.tdx.close()
                    self.tdx = None
        now = time.time()
        today = dt.datetime.fromtimestamp(now, SHANGHAI).date()
        result = []
        for symbol in self.symbols:
            qq = tx.get(symbol)
            if symbol in self.discarded:
                continue
            if fresh(qq, now):
                self.last_verified[symbol] = qq
            elif symbol in reported:
                self.last_verified.pop(symbol, None)
            reference = self.last_verified.get(symbol)
            primary = tdx_point(symbol, raw[symbol], today) if symbol in raw else None
            if (fresh(primary, now) and reference and now - reference.timestamp <= 60 and primary.upper == reference.upper):
                result.append(primary)
            elif fresh(qq, now):
                result.append(qq)
        self.round_trip = round((time.monotonic() - started) * 1000)
        return result

    def close(self):
        self.http.close()
        if self.tdx is not None:
            with suppress(Exception):
                self.tdx.close()


def tdx_history(client, symbol, pages):
    seen = set()
    for page in range(pages):
        rows = client.bars(symbol[2:], frequency="1m", start=800 * page, offset=800)
        if rows is None or rows.empty:
            break
        for row in rows.to_dict("records"):
            stamp = str(row["datetime"])
            if stamp in seen:
                continue
            seen.add(stamp)
            amount, vol = decimal(row.get("amount")), decimal(row.get("vol"))
            if amount is None or vol is None:
                continue
            opened, high, low, close = (float(row[key]) for key in ("open", "high", "low", "close"))
            shares = float(vol) * 100
            if min(opened, high, low, close) > 0 and 0 <= amount and valid_turnover(float(amount), shares, low, high):
                yield stamp[:10], Bar(slot(stamp[11:13] + stamp[14:16]), opened, high, low, close,
                                     float(amount), shares, "通达信1分K")
        if len(rows) < 800:
            break
        time.sleep(.12)


def slot(value):
    return int(value[:2]) * 60 + int(value[2:4])


def valid_turnover(amount, shares, low, high):
    return (amount == 0 and shares == 0) or (shares > 0 and low - .05 <= amount / shares <= high + .05)


def tencent_history(http, symbol):
    response = http.get(DAY_URL, params={"code": symbol}, timeout=(2, 5))
    response.raise_for_status()
    data = (response.json().get("data") or {}).get(symbol, {}).get("data") or []
    for date in data:
        day = dt.datetime.strptime(date["date"], "%Y%m%d").date().isoformat()
        previous = None
        for entry in sorted(date["data"], key=lambda row: row[:4]):
            fields = entry.split()
            if len(fields) < 4:
                continue
            stamp, price, lots, amount = fields[:4]
            values = [decimal(item) for item in (price, lots, amount)]
            if any(value is None or value < 0 for value in values):
                continue
            close, shares, cash = float(values[0]), 100 * float(values[1]), float(values[2])
            if close <= 0:
                continue
            current = slot(stamp)
            consecutive = previous and (previous[0] + 1 == current or (previous[0], current) == (690, 781))
            if consecutive:
                _, opened, prior_shares, prior_cash = previous
                flow, volume = cash - prior_cash, shares - prior_shares
                # Intraminute OHLC is unavailable here. Check amount per share
                # against a loose band and retain the range only as an estimate.
                if flow >= 0 and valid_turnover(flow, volume, min(opened, close) * .97, max(opened, close) * 1.03):
                    yield day, Bar(current, opened, max(opened, close), min(opened, close), close, flow, volume, "腾讯分时")
            previous = current, close, shares, cash


def bao_history(bs, symbol, start, end):
    rows = api_rows(bs.query_history_k_data_plus(
        source_code(symbol), "date,time,open,high,low,close,volume,amount", start_date=start, end_date=end,
        frequency="5", adjustflag="3"))
    for row in rows:
        values = [decimal(row[field]) for field in ("open", "high", "low", "close", "amount", "volume")]
        if any(value is None for value in values):
            continue
        opened, high, low, close, amount, shares = map(float, values)
        if min(opened, high, low, close) > 0 and amount >= 0 and valid_turnover(amount, shares, low, high):
            yield row["date"], Bar(slot(row["time"][8:12]), opened, high, low, close, amount, shares, "BaoStock 5分K")
