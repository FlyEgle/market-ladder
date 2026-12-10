"""Pull-only, single-node eltdx client. Each consumer owns its connection pool."""

import datetime as dt
import hashlib
import re
import logging
import math
import os
import time
from concurrent.futures import Future, wait
from decimal import Decimal, DecimalException
from itertools import islice
from pathlib import Path
from threading import BoundedSemaphore, Thread

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.market import market_board

LOG = logging.getLogger("sprite")
BATCH_SIZE = 80


def decode_eltdx_time(time_raw, last_price, day):
    """Return a Shanghai exchange datetime, or None for an unusable quote clock."""
    if type(time_raw) is not int or not isinstance(day, dt.date):
        return None
    try:
        price = Decimal(str(last_price))
        if not price.is_finite() or price <= 0:
            return None
        encoded, marker = divmod(time_raw + round(price * 100), 100)
        if marker != 1:
            return None
        hour, mmss = divmod(encoded, 10000)
        minute, second = divmod(mmss, 100)
        clock = dt.time(hour, minute, second)
    except (DecimalException, ValueError, OverflowError):
        return None
    # Health probes can see settlement clocks. Live sampling applies its own session gate.
    if dt.time(9) <= clock <= dt.time(16):
        return dt.datetime.combine(day, clock, SHANGHAI)
    return None


def snapshot_row(symbol, row, day):
    stamp = decode_eltdx_time(row.time_raw, row.last_price, day)
    if stamp is None or not row.buy_levels or not row.sell_levels:
        return None
    bid, ask = row.buy_levels[0], row.sell_levels[0]
    fields = (row.pre_close_price, row.open_price, row.high_price, row.low_price,
              row.total_hand, row.amount, bid.price, bid.volume, ask.price, ask.volume)
    if not all(math.isfinite(value) and value >= 0 for value in fields) or row.pre_close_price <= 0:
        return None
    return dict(code=symbol[2:], market=int(symbol.startswith("sh")), price=row.last_price,
                last_close=row.pre_close_price, open=row.open_price, high=row.high_price, low=row.low_price,
                vol=row.total_hand, amount=row.amount, servertime=stamp.time().isoformat(),
                bid1=bid.price, ask1=ask.price, bid_vol1=bid.volume, ask_vol1=ask.volume)


class EltdxClient:
    def __init__(self, native, node, *, stop=None, pool_size=1):
        self.native = native
        self.stop = stop
        self.node = node
        self.pool_size = pool_size
        self._slots = BoundedSemaphore(pool_size)

    def _pull(self, batch, deadline):
        # The SDK may split one missing-code request into many RPCs. Never enqueue
        # another pull behind a late one or deliver its response as a fresh poll.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("eltdx 快照已超时")
        api = self.native.quotes
        # The Rust pool gives concurrent RPCs to independently owned socket actors.
        # Keep a timed-out call's slot occupied until the native operation actually ends.
        if not self._slots.acquire(blocking=False):
            raise TimeoutError("上一批 eltdx 快照仍在返回")
        future = Future()

        def pull():
            try:
                rows = api.get_snapshots(batch, on_missing="skip")
            except BaseException as error:
                self._slots.release()
                future.set_exception(error)
            else:
                self._slots.release()
                future.set_result(rows)

        try:
            Thread(target=pull, name="eltdx-snapshots", daemon=True).start()
        except BaseException:
            self._slots.release()
            raise
        return future.result(timeout=remaining)

    def snapshots(self, symbols, day, *, deadline=None):
        # Only recognised, exchange-qualified stocks reach the native API.
        stocks = []
        for symbol in symbols:
            if not isinstance(symbol, str):
                continue
            if len(symbol) == 6 and symbol.isascii() and symbol.isdigit():
                symbol = ("sh" if symbol.startswith("6") else "sz") + symbol
            if market_board(symbol):
                stocks.append(symbol)
        codes = list(dict.fromkeys(stocks))
        records = []
        for start in range(0, len(codes), BATCH_SIZE):
            batch = codes[start:start + BATCH_SIZE]
            expected = set(batch)
            seen = set()
            accepted = {}
            rows = self._pull(batch, deadline if deadline is not None else time.monotonic() + 2.5)
            for row in rows:
                symbol = getattr(row, "full_code", None)
                if symbol not in expected:
                    continue
                if symbol in seen:
                    accepted.pop(symbol, None)
                    continue
                seen.add(symbol)
                try:
                    parsed = snapshot_row(symbol, row, day)
                except (AttributeError, IndexError, TypeError, ValueError, OverflowError):
                    continue
                if parsed is not None:
                    accepted[symbol] = parsed
            records.extend(accepted.values())
        return records

    def _minute_page(self, symbol, start, count):
        api = self.native.bars
        if self.stop is None:
            return api.get(symbol, period="1m", start=start, count=count)
        if self.stop.is_set():
            raise InterruptedError("分钟线采集已停止")

        # A shutdown need not wait for an in-flight Rust RPC or its socket timeout.
        result = Future()

        def fetch():
            try:
                result.set_result(api.get(symbol, period="1m", start=start, count=count))
            except Exception as error:
                result.set_exception(error)

        Thread(target=fetch, name="eltdx-history", daemon=True).start()
        while not self.stop.is_set():
            if wait([result], timeout=.1).done:
                return result.result()
        raise InterruptedError("分钟线采集已停止")

    def bars(self, symbol, *, frequency="1m", start=0, offset=800):
        """Return one page with the legacy minute timestamp and volume semantics."""
        import pandas as pd

        if len(symbol) == 6 and symbol.isascii() and symbol.isdigit():
            symbol = ("sh" if symbol.startswith("6") else "sz") + symbol
        if frequency != "1m" or not market_board(symbol) or start < 0 or not 1 <= offset <= 800:
            raise ValueError("无效的 A 股分钟线请求")
        page = self._minute_page(symbol, start, offset)
        if page.full_code != symbol or page.start != start:
            raise ValueError("通达信分钟线代码或分页位置不匹配")
        columns = ("datetime", "open", "high", "low", "close", "vol", "amount")
        records = {}
        for bar in page.bars:
            if self.stop is not None and self.stop.is_set():
                raise InterruptedError("分钟线采集已停止")
            stamp = bar.time
            if not isinstance(stamp, dt.datetime) or stamp.second or stamp.microsecond:
                continue
            if stamp.tzinfo is not None:
                stamp = stamp.astimezone(SHANGHAI)
            values = (bar.open, bar.high, bar.low, bar.close, bar.volume_wire_value, bar.amount)
            if (not all(math.isfinite(v) for v in values) or not 0 < bar.low <= bar.open <= bar.high
                    or not bar.low <= bar.close <= bar.high or min(values[-2:]) < 0):
                continue
            key = stamp.strftime("%Y-%m-%d %H:%M")
            records.setdefault(key, (key, *values))
        frame = pd.DataFrame.from_records(list(records.values()), columns=columns)
        frame.attrs["wire_count"] = len(page.bars)
        return frame

    def concepts(self):
        from market_ladder.feeds.market import parse_concepts

        api = self.native.resources
        name = "block_gn.dat"
        meta = api.block_meta(name)
        if not 386 <= meta.size <= 8_000_000:
            raise ValueError("通达信概念文件大小超出可验证范围")
        content = api.download_file(name, max_bytes=8_000_001, chunk_size=60_000)
        if len(content) != meta.size:
            raise ValueError("通达信概念文件下载不完整")
        digest = meta.md5.strip("\x00").lower()
        if re.fullmatch(r"[0-9a-f]{32}", digest) and digest != "0" * 32:
            if hashlib.md5(content).hexdigest() != digest:
                raise ValueError("通达信概念文件校验和不符")
        return parse_concepts(content)

    def history_ready(self):
        from market_ladder.feeds.live import traded_shares

        frame = self.bars("sh600000", offset=4)
        return any(traded_shares(row.amount, row.vol, row.low, row.high) is not None
                   for row in frame.itertuples())

    def ready(self):
        return bool(self.snapshots(["sh600000"], dt.datetime.now(SHANGHAI).date()))

    def close(self):
        native, self.native = self.native, None
        if native is None:
            return

        def release():
            try:
                native.close()
            except Exception as error:
                LOG.debug("eltdx 连接释放异常：%s", type(error).__name__)

        task = Thread(target=release, name="eltdx-close", daemon=True)
        task.start()
        task.join(timeout=.2)


def _validated(provider, preferred, check, *, stop=None, pool_size=1):
    """Called on the probe thread. No SDK import or disk access on the default path."""
    cache = (Path(provider) / "eltdx").resolve()
    cache.mkdir(parents=True, exist_ok=True)
    os.environ["ELTDX_DATA_DIR"] = str(cache)
    try:
        from eltdx import Client
        from eltdx.hosts import load_money_flow_hosts, load_server_hosts, probe_hosts
    except (ImportError, OSError) as error:
        LOG.warning("eltdx 无法加载，使用备用数据源：%s", type(error).__name__)
        return None, None

    hosts = load_server_hosts() + load_money_flow_hosts()
    if preferred:
        hosts.insert(0, f"{preferred[0]}:{preferred[1]}")
    hosts = list(dict.fromkeys(hosts))

    def candidates():
        # For a file read, validate the nearest quote node in the first group
        # before probing more groups. Low TCP latency on a money-flow server
        # alone is a poor predictor of block file transfer speed.
        ranked = []
        for offset in range(0, len(hosts), 6):
            if stop is not None and stop.is_set():
                return
            group = probe_hosts(hosts[offset:offset + 6], timeout=1.2, max_workers=3, persist=False)
            if check is EltdxClient.concepts:
                yield from sorted((r for r in group if r.ok), key=lambda r: r.latency_ms)
            else:
                ranked.extend(group)
        yield from sorted((r for r in ranked if r.ok), key=lambda r: r.latency_ms)

    for candidate in islice(candidates(), 8):
        if stop is not None and stop.is_set():
            return None, None
        adapter = None
        try:
            native = Client.from_hosts([candidate.host], timeout=2.5, pool_size=pool_size,
                                       heartbeat_interval=15, probe_hosts=False)
            adapter = EltdxClient(native, candidate.host, stop=stop, pool_size=pool_size)
            native.connect()
            result = check(adapter)
            if result is not None and result is not False:
                LOG.info("eltdx 节点 %s 已通过%s核验", candidate.host, check.__name__)
                return adapter, result
        except Exception as error:
            LOG.debug("eltdx 节点 %s 未通过探活：%s", candidate.host, type(error).__name__)
        if adapter is not None:
            adapter.close()
    return None, None


def connect(provider, preferred=None, *, stop=None, pool_size=1, history=False):
    check = EltdxClient.history_ready if history else EltdxClient.ready
    client, _ = _validated(provider, preferred, check, stop=stop, pool_size=pool_size)
    return client


def connect_concepts(provider, preferred=None):
    return _validated(provider, preferred, EltdxClient.concepts)
