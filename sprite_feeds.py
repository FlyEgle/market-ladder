"""Bounded, read-only free feeds for the observation pool."""

import concurrent.futures
import datetime as dt
import logging
import math
import socket
import time
from contextlib import suppress
from dataclasses import replace

import requests

from market_data import QQUOTE, SHANGHAI, api_rows, decimal, limit_price, local_tdx, open_tdx_client, quote_records, risky_name, source_code
from sprite_signals import MAX_GAP, Bar, Snapshot, observation_stamp, segment
from dragon import INDEX, IndexQuote

LOG = logging.getLogger("sprite")
DAY_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"


def sampled(point, requested, received):
    """A valid explicit quote row confirms that symbol, even when its trade clock has stopped."""
    phase = segment(requested)
    if (point is None or not phase or segment(point.timestamp) != phase
            or received < requested or point.timestamp > received + 2):
        return None
    day = dt.datetime.fromtimestamp(requested, SHANGHAI).date()
    if any(dt.datetime.fromtimestamp(stamp, SHANGHAI).date() != day for stamp in (point.timestamp, received)):
        return None
    if segment(received) != phase and not 0 <= received - observation_stamp(point.timestamp, received) <= MAX_GAP:
        return None
    return replace(point, observed_at=received)


def point(symbol, stamp, source, price, amount, lots, upper, low, high, reference):
    values = [decimal(value) for value in (price, amount, lots, upper, low, high)]
    if any(value is None or value <= 0 for value in values):
        return None
    price, amount, lots, upper, low, high = map(float, values)
    if not all(map(math.isfinite, (price, amount, lots, upper, low, high))):
        return None
    # Tencent reports whole shares on STAR, while most A-share feeds use lots.
    shares = traded_shares(amount, lots, low, high)
    if shares is None or not low - .02 <= price <= high + .02:
        return None
    return Snapshot(symbol, stamp, price, amount, shares, upper, source, float(reference), high)


def index_point(stamp, price, reference, amount, source):
    values = [decimal(value) for value in (price, reference, amount)]
    if any(value is None or value <= 0 for value in values):
        return None
    price, reference, amount = map(float, values)
    return IndexQuote(stamp, price, amount, reference, source)

def tencent_point(symbol, row):
    previous = row["previous"]
    if not previous or previous <= 0 or row["upper"] != limit_price(previous, symbol) or risky_name(row["name"]):
        return None
    try:
        timestamp = dt.datetime.strptime(row["stamp"], "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI).timestamp()
    except ValueError:
        return None
    return point(symbol, timestamp, "腾讯", row["close"], row["amount"], row["lots"], row["upper"], row["low"], row["high"], previous)


def tdx_point(symbol, row, day, static=None):
    previous = decimal(row.get("last_close"))
    if not previous or previous <= 0:
        return None
    try:
        stamp = dt.datetime.combine(day, dt.time.fromisoformat(str(row.get("servertime"))), SHANGHAI).timestamp()
    except ValueError:
        return None
    ref, upper = static or (previous, limit_price(previous, symbol))
    return point(symbol, stamp, "通达信", row.get("price"), row.get("amount"), row.get("vol"),
                 upper, row.get("low"), row.get("high"), ref)


def tdx_ready(row):
    previous = decimal(row.get("last_close"))
    if previous is None or previous <= 0:
        return False
    try:
        return dt.time.fromisoformat(str(row.get("servertime"))) >= dt.time(9)
    except ValueError:
        return False


def tdx_probe(client):
    try:
        rows = client.quotes(["600000"])
        return not rows.empty and any(tdx_ready(row) for row in rows.to_dict("records"))
    except Exception as error:
        LOG.debug("通达信探活暂不可用：%s", type(error).__name__)
        return False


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
            client = open_tdx_client(Quotes, address, 2)
            if history:
                rows = client.bars("600000", frequency="1m", offset=4)
                valid = not rows.empty and {"datetime", "amount", "high", "low"} <= set(rows.columns)
            else:
                valid = tdx_probe(client)
            if valid:
                LOG.info("通达信节点 %s 已通过%s字段校验", address[0], "分钟" if history else "报价")
                return client
        except Exception as error:
            LOG.debug("通达信 %s：%s", address[0], type(error).__name__)
        if client is not None:
            with suppress(Exception):
                client.close()
    return None


def restore_primary(provider, preferred, current=None):
    if current is not None:
        if tdx_probe(current):
            return current
        with suppress(Exception):
            current.close()
    return connect_best(provider, preferred)


def tdx_close_quotes(provider, preferred, symbols):
    client = connect_best(provider, preferred)
    if client is None:
        return {}
    found = {}
    try:
        ordered = sorted(symbols)
        for offset in range(0, len(ordered), 80):
            rows = client.quotes([symbol[2:] for symbol in ordered[offset:offset+80]])
            for row in rows.to_dict("records"):
                if not tdx_ready(row) or dt.time.fromisoformat(str(row["servertime"])) < dt.time(15):
                    continue
                if (decimal(row.get("amount")) or 0) <= 0:
                    continue
                symbol = ("sh" if row["market"] == 1 else "sz") + row["code"]
                if (price := decimal(row.get("price"))) is not None and price > 0 and symbol in symbols:
                    found[symbol] = (price, decimal(row["last_close"]))
    except Exception as error:
        LOG.warning("盘后通达信交叉核对不完整：%s", type(error).__name__)
    finally:
        with suppress(Exception):
            client.close()
    return found


class QuotesFeed:
    def __init__(self, stocks, client=None):
        self.symbols = [stock["symbol"] for stock in stocks if stock.get("isST") is not True and not risky_name(stock.get("name"))]
        self.tdx = client
        self.http = requests.Session()
        self.http.headers.update({"Referer": "https://gu.qq.com/", "User-Agent": "Mozilla/5.0"})
        self.suspend_until = 0
        self.errors = 0
        self.tdx_errors = 0
        self.partial_at = 0
        self.static = {}
        self.discarded = set()
        self.round_trip = None
        self.validated = set()
        self.validate_at = 0
        self.index = None

    def raw_tencent(self, symbols):
        if time.monotonic() < self.suspend_until or not symbols:
            return {}
        try:
            response = self.http.get(QQUOTE + ",".join(symbols), timeout=(1.2, 1.6))
            if response.status_code in (403, 429):
                wait = response.headers.get("Retry-After", "")
                self.suspend_until = time.monotonic() + max(60, int(wait) if wait.isdigit() else 60)
                LOG.warning("腾讯返回 %s，暂停热备请求至少 60 秒", response.status_code)
            response.raise_for_status()
            today = dt.datetime.now(SHANGHAI).strftime("%Y%m%d")
            rows = dict(quote_records(response.content))
            self.errors = 0
            days = {symbol:row for symbol,row in rows.items() if row["stamp"].startswith(today)}
            for symbol,row in days.items():
                if symbol != INDEX and risky_name(row["name"]):
                    self.discarded.add(symbol)
            return days
        except (requests.RequestException, ValueError):
            self.errors += 1
            if self.errors >= 3:
                self.suspend_until = max(self.suspend_until, time.monotonic() + min(60, 3 * self.errors))
        return {}

    def tencent(self, symbols, *, validate=False):
        result = {}
        for symbol,row in self.raw_tencent(symbols).items():
            if symbol == INDEX:
                try:
                    stamp = dt.datetime.strptime(row["stamp"],"%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI).timestamp()
                    item = index_point(stamp,row["close"],row["previous"],row["amount"],"腾讯")
                    if item:
                        result[symbol] = item
                except ValueError:
                    continue
                continue
            if symbol in self.discarded:
                continue
            if validate and row["previous"] and row["previous"]>0 and row["upper"]==limit_price(row["previous"],symbol):
                self.static[symbol]=(row["previous"],row["upper"])
                self.validated.add(symbol)
            if parsed := tencent_point(symbol,row):
                result[symbol]=parsed
        return result

    def auction(self):
        return self.raw_tencent([symbol for symbol in self.symbols if symbol not in self.discarded])

    def poll(self):
        started = time.monotonic()
        requested_at = time.time()
        today = dt.datetime.fromtimestamp(requested_at, SHANGHAI).date()
        primary = {}
        if self.tdx is not None:
            try:
                data = self.tdx.quotes([symbol[2:] for symbol in [*self.symbols,INDEX] if symbol not in self.discarded])
                now = time.time()
                for row in data.to_dict("records"):
                    symbol = ("sh" if row["market"] == 1 else "sz") + row["code"]
                    if symbol == INDEX:
                        try:
                            stamp = dt.datetime.combine(today,dt.time.fromisoformat(str(row.get("servertime"))),SHANGHAI).timestamp()
                        except ValueError:
                            continue
                        item = index_point(stamp,row.get("price"),row.get("last_close"),row.get("amount"),"通达信")
                    else:
                        item = tdx_point(symbol, row, today, self.static.get(symbol))
                    if quote := sampled(item, requested_at, now):
                        primary[symbol] = quote
                if not (primary.keys()-{INDEX}):
                    raise ValueError("通达信未返回可核验的股票快照")
                self.tdx_errors = 0
            except Exception as error:
                self.tdx_errors += 1
                if self.tdx_errors >= 3:
                    LOG.warning("通达信连续失败，切换腾讯热备：%s", type(error).__name__)
                    with suppress(Exception):
                        self.tdx.close()
                    self.tdx = None
        eligible = (set(self.symbols) - self.discarded) | {INDEX}
        # One same-day validation at startup. Subsequent Tencent calls are
        # only needed for quotes the primary did not deliver.
        requested = eligible - primary.keys()
        if primary and requested:
            now = time.monotonic()
            if now < self.partial_at:
                requested = set()
            else:
                self.partial_at = now + 12
        pending_validation = eligible - self.validated - {INDEX}
        validate = bool(pending_validation and started >= self.validate_at)
        if validate:
            requested |= pending_validation | ({INDEX} - primary.keys())
            self.validate_at = started + 60
        backup = self.tencent(sorted(requested), validate=validate) if requested else {}
        for symbol, item in primary.items():
            if symbol == INDEX:
                continue
            if static := self.static.get(symbol):
                if (item.reference, item.upper) != tuple(map(float, static)):
                    primary[symbol] = replace(item, upper=float(static[1]), reference=float(static[0]))
            else:
                self.static[symbol] = (item.reference, item.upper)
        now = time.time()
        self.index = primary.get(INDEX) or sampled(backup.get(INDEX), requested_at, now)
        found = []
        for symbol in self.symbols:
            if symbol in self.discarded:
                continue
            # Keep an already fresh primary item even if the startup Tencent
            # validation or a partial backup request times out.
            item = primary.get(symbol)
            if item is None:
                item = sampled(backup.get(symbol), requested_at, now)
            if item is not None:
                found.append(item)
        self.round_trip = round((time.monotonic() - started) * 1000)
        return found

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
            shares = traded_shares(float(amount), float(vol), low, high)
            if min(opened, high, low, close) > 0 and shares is not None:
                yield stamp[:10], Bar(slot(stamp[11:13] + stamp[14:16]), opened, high, low, close,
                                     float(amount), shares, "通达信1分K")
        if len(rows) < 800:
            break
        time.sleep(.12)


def slot(value):
    return int(value[:2]) * 60 + int(value[2:4])


def valid_turnover(amount, shares, low, high):
    return (amount == 0 and shares == 0) or (shares > 0 and low - .05 <= amount / shares <= high + .05)


def traded_shares(amount, volume, low, high):
    if amount < 0 or volume < 0 or not all(map(math.isfinite, (amount, volume, low, high))):
        return None
    return next((volume * scale for scale in (100, 1) if valid_turnover(amount, volume * scale, low, high)), None)


def tencent_history(http, symbol):
    response = http.get(DAY_URL, params={"code": symbol}, timeout=(2, 5))
    response.raise_for_status()
    data = (response.json().get("data") or {}).get(symbol, {}).get("data") or []
    for date in data:
        day = dt.datetime.strptime(date["date"], "%Y%m%d").date().isoformat()
        previous = afternoon_origin = None
        for entry in sorted(date["data"], key=lambda row: row[:4]):
            fields = entry.split()
            if len(fields) < 4:
                continue
            stamp, price, lots, amount = fields[:4]
            values = [decimal(item) for item in (price, lots, amount)]
            if any(value is None or value < 0 for value in values):
                continue
            close, raw_volume, cash = map(float, values)
            shares = next((raw_volume * scale for scale in (100, 1)
                           if raw_volume and close * .75 <= cash / (raw_volume * scale) <= close * 1.25), 0)
            if close <= 0:
                continue
            current = slot(stamp)
            sample = current, close, shares, cash
            if current == 780:
                if previous and previous[0] == 690:
                    afternoon_origin = previous
                previous = sample
                continue
            consecutive = previous and (previous[0] + 1 == current or (previous[0], current) == (690, 781))
            if consecutive:
                anchor = previous
                prices = [previous[1], close]
                if (current == 781 and previous[0] == 780 and afternoon_origin
                        and afternoon_origin[2] <= previous[2] <= shares and afternoon_origin[3] <= previous[3] <= cash):
                    anchor = afternoon_origin
                    prices.append(anchor[1])
                _, opened, prior_shares, prior_cash = anchor
                flow, volume = cash - prior_cash, shares - prior_shares
                low, high = min(prices), max(prices)
                # These are sampled prices, not the original intraminute extremes.
                if flow >= 0 and valid_turnover(flow, volume, low * .97, high * 1.03):
                    yield day, Bar(current, opened, high, low, close, flow, volume, "腾讯分时")
            previous = sample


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
