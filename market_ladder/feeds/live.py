"""Bounded, read-only free feeds for the observation pool."""

import concurrent.futures
import datetime as dt
import logging
import math
import os
import socket
import time
from bisect import bisect_right
from contextlib import suppress
from dataclasses import replace

import requests
from urllib3.util import Timeout

from market_ladder.feeds import eltdx_adapter
from market_ladder.feeds.market import (
    QQUOTE,
    SHANGHAI,
    api_rows,
    decimal,
    limit_price,
    local_tdx,
    open_tdx_client,
    quote_records,
    risky_name,
)
from market_ladder.core.models import IndexQuote, Snapshot
from market_ladder.core.time_utils import observation_stamp, segment
from market_ladder.sprite.engine import MAX_GAP
from market_ladder.sprite.resonance import INDEX

LOG = logging.getLogger("sprite")
QUOTE_BATCH_SIZE = eltdx_adapter.BATCH_SIZE
TENCENT_BATCHES_PER_POLL = 3
TDX_BATCHES_PER_POLL = 6
POLL_BUDGET = 2.8
PRIMARY_BUDGET = 1.8


def quote_batches(symbols, cursor, size, count):
    """Take a bounded round from a sorted ring, resuming after the last attempted symbol."""
    ordered = sorted(set(symbols))
    start = bisect_right(ordered, cursor) if cursor else 0
    ordered = ordered[start:] + ordered[:start]
    for offset in range(0, min(len(ordered), size * count), size):
        yield ordered[offset:offset + size]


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

def tencent_point(symbol, row, *, risk_position=False):
    previous = row["previous"]
    if not previous or previous <= 0 or not row["upper"] or row["upper"] <= previous:
        return None
    if not risk_position and (row["upper"] != limit_price(previous, symbol) or risky_name(row["name"])):
        return None
    try:
        timestamp = dt.datetime.strptime(row["stamp"], "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI).timestamp()
    except ValueError:
        return None
    return point(symbol, timestamp, "腾讯", row["close"], row["amount"], row["lots"], row["upper"], row["low"], row["high"], previous)


def tdx_time(value):
    hour,minute,second = str(value).split(":")
    return dt.time.fromisoformat(f"{hour.zfill(2)}:{minute}:{second}")


def tdx_point(symbol, row, day, static=None):
    previous = decimal(row.get("last_close"))
    if not previous or previous <= 0:
        return None
    try:
        stamp = dt.datetime.combine(day, tdx_time(row.get("servertime")), SHANGHAI).timestamp()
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
        return tdx_time(row.get("servertime")) >= dt.time(9)
    except ValueError:
        return False


def tdx_probe(client):
    try:
        rows = client.quotes(["600000"])
        return not rows.empty and any(tdx_ready(row) for row in rows.to_dict("records"))
    except Exception as error:
        LOG.debug("通达信探活暂不可用：%s", type(error).__name__)
        return False


def native_history(provider, preferred, *, stop=None):
    if stock_engine() == "eltdx":
        try:
            return eltdx_adapter.connect(provider, preferred, stop=stop, history=True)
        except Exception as error:
            LOG.warning("eltdx 分钟连接暂缺（%s），尝试 legacy", type(error).__name__)
    return None


def connect_best(provider, preferred, *, history=False, stop=None):
    if history:
        client = native_history(provider, preferred, stop=stop)
        if client is not None or (stop is not None and stop.is_set()):
            return client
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
        if stop is not None and stop.is_set():
            return None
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


def stock_engine(source="auto"):
    if source == "tencent":
        return "off"
    engine = os.environ.get("MARKET_LADDER_TDX_ENGINE", "legacy").strip().lower()
    if engine in {"eltdx", "legacy", "off"}:
        return engine
    LOG.warning("无法识别观察池行情开关，沿用 legacy")
    return "legacy"


def restore_primary(provider, preferred, current=None, *, engine="legacy", stop=None):
    if current is not None:
        try:
            if engine != "off" and (current.ready() if engine == "eltdx" else tdx_probe(current)):
                return current
        except Exception as error:
            LOG.debug("观察池主源探活失败：%s", type(error).__name__)
        with suppress(Exception):
            current.close()
    if engine == "off":
        return None
    if engine == "eltdx":
        return eltdx_adapter.connect(provider, preferred, stop=stop)
    return connect_best(provider, preferred)


def tdx_close_quotes(provider, preferred, symbols):
    ordered = sorted(symbols)
    if not ordered:
        return {}
    if stock_engine() == "eltdx":
        try:
            client = eltdx_adapter.connect(provider, preferred)
        except Exception as error:
            LOG.warning("eltdx 收盘连接暂缺（%s），尝试 legacy", type(error).__name__)
            client = None
        if client is not None:
            found = _close_batches(client, ordered, native=True)
            if found:
                # Deliver verified partial coverage before the collector's deadline.
                return found
    try:
        client = connect_best(provider, preferred)
    except Exception as error:
        LOG.warning("盘后通达信连接失败：%s", type(error).__name__)
        return {}
    return _close_batches(client, ordered, native=False) if client is not None else {}


def _close_batches(client, ordered, *, native):
    found = {}
    day = dt.datetime.now(SHANGHAI).date()
    try:
        for offset in range(0, len(ordered), eltdx_adapter.BATCH_SIZE):
            batch = ordered[offset:offset + eltdx_adapter.BATCH_SIZE]
            if native:
                rows = client.snapshots(batch, day)
            else:
                rows = client.quotes([symbol[2:] for symbol in batch]).to_dict("records")
            for row in rows:
                if not tdx_ready(row) or tdx_time(row["servertime"]) < dt.time(15):
                    continue
                if (decimal(row.get("amount")) or 0) <= 0:
                    continue
                symbol = ("sh" if row["market"] == 1 else "sz") + row["code"]
                price = decimal(row.get("price"))
                if price is not None and price > 0 and symbol in batch:
                    found[symbol] = (price, decimal(row["last_close"]))
    except Exception as error:
        LOG.warning("盘后通达信交叉核对不完整：%s", type(error).__name__)
    finally:
        with suppress(Exception):
            client.close()
    return found


class QuotesFeed:
    def __init__(self, stocks, client=None, *, source="auto"):
        self.symbols = []
        self.engine = stock_engine(source)
        self.tdx = client
        if self.engine == "off" and client is not None:
            client.close()
            self.tdx = None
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
        self.index_http = requests.Session()
        self.index_http.headers.update(self.http.headers)
        self.index_worker = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="tencent-index")
        self.index_task = None
        self.index_resume = 0
        self.primary_count = self.backup_count = 0
        self.tdx_cursor = None
        self.tencent_cursor = {"live": None, "auction": None}
        self.replace_stocks(stocks)

    def replace_stocks(self, stocks):
        self.positions = {row["symbol"] for row in stocks if row.get("holding")}
        self.discarded.update(getattr(self, "risky_positions", set()) - self.positions)
        self.risky_positions = {row["symbol"] for row in stocks if row.get("holding") and
                                (row.get("isST") is True or risky_name(row.get("name")))} | (
                                getattr(self,"risky_positions",set()) & self.positions)
        self.discarded.difference_update(self.positions)
        symbols = [row["symbol"] for row in stocks if row.get("holding") or
                   (row.get("isST") is not True and not risky_name(row.get("name")))]
        if set(symbols).difference(self.symbols):
            self.validate_at = self.partial_at = 0
        self.symbols = symbols

    def raw_tencent(self, symbols, *, deadline=None, stream="live"):
        if time.monotonic() < self.suspend_until or not symbols:
            return {}
        deadline = deadline if deadline is not None else time.monotonic() + POLL_BUDGET
        found = {}
        for batch in quote_batches(symbols, self.tencent_cursor[stream], QUOTE_BATCH_SIZE, TENCENT_BATCHES_PER_POLL):
            remaining = deadline - time.monotonic()
            if remaining < .15:
                break
            self.tencent_cursor[stream] = batch[-1]
            try:
                response = self.http.get(QQUOTE + ",".join(batch), timeout=Timeout(total=remaining, connect=1.2, read=1.6))
                if response.status_code in (403, 429):
                    wait = response.headers.get("Retry-After", "")
                    self.suspend_until = time.monotonic() + max(60, int(wait) if wait.isdigit() else 60)
                    LOG.warning("腾讯返回 %s，暂停热备请求至少 60 秒", response.status_code)
                    break
                response.raise_for_status()
                received = time.time()
                today = dt.datetime.fromtimestamp(received, SHANGHAI).strftime("%Y%m%d")
                expected = set(batch)
                rows = {symbol: {**row, "received_at": received} for symbol,row in quote_records(response.content)
                        if symbol in expected and row["stamp"].startswith(today)}
                if not rows:
                    raise ValueError("腾讯未返回当日快照")
                self.errors = 0
                risky = {s for s,row in rows.items() if s!=INDEX and risky_name(row["name"])}
                self.discarded.update(risky - self.positions)
                self.risky_positions.update(risky & self.positions)
                found.update(rows)
            except (requests.RequestException, ValueError):
                self.errors += 1
                if self.errors >= 3:
                    self.suspend_until = max(self.suspend_until, time.monotonic() + min(60, 3 * self.errors))
                    break
        return found

    def tencent(self, symbols, *, validate=False, deadline=None):
        result = {}
        for symbol,row in self.raw_tencent(symbols, deadline=deadline).items():
            if symbol in self.discarded:
                continue
            risk = symbol in self.risky_positions
            if (validate or risk) and row["previous"] and row["previous"]>0 and (
                    row["upper"]==limit_price(row["previous"],symbol) or (risk and row["upper"] and row["upper"]>row["previous"])):
                self.static[symbol]=(row["previous"],row["upper"])
                self.validated.add(symbol)
            if parsed := tencent_point(symbol,row,risk_position=risk):
                result[symbol] = replace(parsed, observed_at=row["received_at"])
        return result

    def auction(self):
        return self.raw_tencent([symbol for symbol in self.symbols if symbol not in self.discarded], stream="auction")

    def tencent_index(self, requested_at):
        if time.monotonic() < self.index_resume:
            return None
        try:
            response = self.index_http.get(QQUOTE + INDEX, timeout=Timeout(total=1.5, connect=.7, read=1.0))
            received = time.time()
            if response.status_code in (403, 429):
                retry = response.headers.get("Retry-After", "")
                self.index_resume = time.monotonic() + max(60, int(retry) if retry.isdigit() else 60)
                return None
            response.raise_for_status()
            for symbol, row in quote_records(response.content):
                if symbol == INDEX:
                    stamp = dt.datetime.strptime(row["stamp"], "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI)
                    return sampled(index_point(stamp.timestamp(), row["close"], row["previous"], row["amount"], "腾讯"),
                                   requested_at, received)
        except (requests.RequestException, ValueError) as error:
            LOG.debug("腾讯深成指暂不可用：%s", type(error).__name__)
        return None

    def start_index(self, requested_at):
        previous = None
        if self.index_task is not None and self.index_task.done():
            previous = self.index_task.result()
            self.index_task = None
        if self.index_task is None:
            self.index_task = self.index_worker.submit(self.tencent_index, requested_at)
        # A slow response from the previous poll can still be used once, in the same session.
        if (previous and 0 <= requested_at - previous.observed_at <= MAX_GAP
                and segment(requested_at) == segment(previous.timestamp)):
            return previous
        return None

    def engine_status(self, retry_in=0, probing=False):
        node = None
        if self.tdx is not None:
            if self.engine == "eltdx":
                node = self.tdx.node
            else:
                address = getattr(self.tdx, "server", None)
                if isinstance(address, (tuple, list)) and len(address) == 2:
                    node = f"{address[0]}:{address[1]}"
        using_primary = self.tdx is not None and (self.primary_count > 0 or self.backup_count == 0)
        return {"configured": self.engine, "active": self.engine if using_primary else "tencent",
                "node": node, "fallback": self.engine != "off" and not using_primary,
                "probing": probing, "failures": self.tdx_errors,
                "retryIn": max(0, math.ceil(retry_in)) if self.tdx is None and self.engine != "off" and not probing else 0,
                "primaryStocks": self.primary_count, "tencentStocks": self.backup_count, "index": "tencent"}

    def primary_quotes(self, requested_at, deadline):
        today = dt.datetime.fromtimestamp(requested_at, SHANGHAI).date()
        symbols = set(self.symbols) - self.discarded - {INDEX}
        groups = quote_batches(symbols, self.tdx_cursor, QUOTE_BATCH_SIZE, TDX_BATCHES_PER_POLL)
        found = {}
        last_error = None
        for batch in groups:
            if time.monotonic() >= deadline:
                break
            self.tdx_cursor = batch[-1]
            expected = set(batch)
            try:
                if self.engine == "eltdx":
                    rows = self.tdx.snapshots(batch, today, deadline=deadline)
                else:
                    rows = self.tdx.quotes([symbol[2:] for symbol in batch]).to_dict("records")
                received = time.time()
                for row in rows:
                    symbol = ("sh" if row["market"] == 1 else "sz") + row["code"]
                    if symbol not in expected:
                        continue
                    if symbol in self.risky_positions and symbol not in self.validated:
                        continue
                    item = tdx_point(symbol, row, today, self.static.get(symbol))
                    if quote := sampled(item, requested_at, received):
                        found[symbol] = quote
            except Exception as error:
                last_error = type(error).__name__
        if found or not symbols:
            self.tdx_errors = 0
        else:
            self.tdx_errors += 1
            if self.tdx_errors >= 3:
                LOG.warning("通达信连续失败，切换腾讯热备：%s", last_error or "缺少可核验快照")
                with suppress(Exception):
                    self.tdx.close()
                self.tdx = None
        return found

    def poll(self):
        started = time.monotonic()
        requested_at = time.time()
        delayed_index = self.start_index(requested_at)
        primary = self.primary_quotes(requested_at, started + PRIMARY_BUDGET) if self.tdx is not None else {}
        eligible = set(self.symbols) - self.discarded - {INDEX}
        # One same-day validation at startup. Subsequent Tencent calls are
        # only needed for quotes the primary did not deliver.
        requested = eligible - primary.keys()
        if primary and requested:
            now = time.monotonic()
            if now < self.partial_at:
                requested = set()
            else:
                self.partial_at = now + 12
        pending_validation = eligible - self.validated
        validate = bool(pending_validation and started >= self.validate_at)
        if validate:
            requested |= pending_validation
            self.validate_at = started + 60
        backup = self.tencent(sorted(requested), validate=validate, deadline=started + POLL_BUDGET) if requested else {}
        for symbol, item in primary.items():
            if static := self.static.get(symbol):
                if (item.reference, item.upper) != tuple(map(float, static)):
                    primary[symbol] = replace(item, upper=float(static[1]), reference=float(static[0]))
            else:
                self.static[symbol] = (item.reference, item.upper)
        now = time.time()

        def backup_quote(symbol):
            value = backup.get(symbol)
            return sampled(value, requested_at, value.observed_at or now) if value else None

        self.index = delayed_index
        try:
            index = self.index_task.result(timeout=max(0, min(.25, started + POLL_BUDGET - time.monotonic())))
            self.index_task = None
            if (index and index.observed_at >= requested_at - MAX_GAP
                    and segment(requested_at) == segment(index.timestamp)):
                self.index = index
        except concurrent.futures.TimeoutError:
            pass
        found = []
        for symbol in self.symbols:
            if symbol in self.discarded:
                continue
            # Keep an already fresh primary item even if the startup Tencent
            # validation or a partial backup request times out.
            item = primary.get(symbol)
            if item is None:
                item = backup_quote(symbol)
            if item is not None:
                found.append(item)
        self.primary_count = sum(item.symbol in primary for item in found)
        self.backup_count = len(found) - self.primary_count
        self.round_trip = round((time.monotonic() - started) * 1000)
        return found

    def close(self):
        self.index_worker.shutdown(wait=False, cancel_futures=True)
        if self.index_task is not None:
            self.index_task.add_done_callback(lambda _: self.index_http.close())
        else:
            self.index_http.close()
        self.http.close()
        if self.tdx is not None:
            with suppress(Exception):
                self.tdx.close()


def valid_turnover(amount, shares, low, high):
    return (amount == 0 and shares == 0) or (shares > 0 and low - .05 <= amount / shares <= high + .05)


def traded_shares(amount, volume, low, high):
    if amount < 0 or volume < 0 or not all(map(math.isfinite, (amount, volume, low, high))):
        return None
    return next((volume * scale for scale in (100, 1) if valid_turnover(amount, volume * scale, low, high)), None)
