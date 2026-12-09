"""Free, read-only market data for the after-close dashboard."""

from __future__ import annotations

import concurrent.futures
import hashlib
import logging
import re
import socket
import struct
import time
from contextlib import suppress
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from threading import Lock
from market_ladder.core.time_utils import SHANGHAI

QQUOTE = "https://qt.gtimg.cn/q="
QUOTE_PATTERN = re.compile(r'v_((?:sh|sz)\d{6})="([^"]+)";')
A_SHARE = re.compile(r"(?:sh(?:600|601|603|605|688)|sz(?:000|001|002|003|300|301))\d{3}\Z")
PENNY = Decimal("0.01")
# Tencent and TDX report bid/ask queue sizes in lots on all supported boards.
BOOK_LOT_SHARES = 100
LOG = logging.getLogger("market")
MOOTDX_CONFIG_LOCK = Lock()


def market_board(symbol):
    if not A_SHARE.fullmatch(symbol):
        return None
    if symbol.startswith(("sz300", "sz301")):
        return "创业板"
    if symbol.startswith("sh688"):
        return "科创板"
    return "沪市主板" if symbol.startswith("sh") else "深市主板"


def decimal(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def price_tick(value):
    return value.quantize(PENNY, rounding=ROUND_HALF_UP) if value is not None else None


def growth_board(symbol):
    return market_board(symbol) in ("创业板", "科创板")


def limit_price(reference, symbol):
    rate = Decimal("0.20") if growth_board(symbol) else Decimal("0.10")
    return price_tick(max(reference + PENNY, price_tick(reference * (1 + rate))))


def lower_price(reference, symbol):
    rate = Decimal(".20") if growth_board(symbol) else Decimal(".10")
    return price_tick(min(reference - PENNY, reference * (1 - rate)))


def risky_name(name):
    normalized = str(name or "").upper().replace(" ", "").replace("　", "")
    normalized = re.sub(r"^(?:XD|XR|DR)+", "", normalized)
    return bool(re.match(r"^(?:S?\*?ST|SST|退市)", normalized)) or "退市整理" in normalized or normalized.endswith("退")


def snapshot_bar(quote, day):
    stamp = str(quote.get("stamp", ""))
    if not re.fullmatch(r"\d{14}", stamp) or not stamp.startswith(day.strftime("%Y%m%d")) or stamp[8:] < "150000":
        return None
    fields = {key: decimal(quote.get(key)) for key in ("open", "high", "low", "close", "previous", "amount", "turnover")}
    opened, high, low, close, previous, amount = (fields[key] for key in ("open", "high", "low", "close", "previous", "amount"))
    if (None in (opened, high, low, close, previous, amount) or previous <= 0 or amount <= 0
            or not 0 < low <= min(opened, close) <= max(opened, close) <= high):
        return None
    return {**fields, "preclose": previous, "turn": fields["turnover"], "date": day.isoformat(),
            "isST": "1" if risky_name(quote.get("name")) else "0", "tradestatus": "1"}


def source_code(symbol):
    return f"{symbol[:2]}.{symbol[2:]}"


def api_rows(result):
    if result.error_code != "0":
        raise RuntimeError(f"BaoStock {result.error_code}: {result.error_msg}")
    rows = []
    while result.next():
        rows.append(dict(zip(result.fields, result.get_row_data())))
    if result.error_code != "0":
        raise RuntimeError(f"BaoStock {result.error_code}: {result.error_msg}")
    return rows


def quote_records(raw):
    for match in QUOTE_PATTERN.finditer(raw.decode("gb18030", errors="replace")):
        symbol, record = match.groups()
        fields = record.split("~")
        if len(fields) <= 48 or fields[2] != symbol[2:] or not re.fullmatch(r"\d{14}", fields[30]):
            continue
        latest, prev, opened, high, low = (decimal(fields[i]) for i in (3, 4, 5, 33, 34))
        if len(fields) > 35 and fields[35].count("/") == 2:
            amount = decimal(fields[35].rsplit("/", 1)[1])
        else:
            amount = None
        yield symbol, {
            "name": fields[1], "stamp": fields[30], "close": latest, "previous": prev,
            "open": opened, "high": high, "low": low, "upper": decimal(fields[47]),
            "lots": decimal(fields[6]), "amount": amount, "change": decimal(fields[32]),
            "turnover": decimal(fields[38]), "activity": decimal(fields[49]) if len(fields) > 49 else None,
            "bid": decimal(fields[9]), "bidLots": decimal(fields[10]), "lower": decimal(fields[48]),
            "ask": decimal(fields[19]), "askLots": decimal(fields[20]),
            "floatCap": (cap * Decimal(100_000_000) if (cap := decimal(fields[44])) is not None and cap > 0 else None),
        }


def fetch_quotes(symbols):
    import requests

    symbols = sorted(set(symbols))
    batches = [symbols[i:i + 80] for i in range(0, len(symbols), 80)]

    def download(group):
        with requests.Session() as http:
            http.headers.update({"Referer": "https://gu.qq.com/", "User-Agent": "Mozilla/5.0"})
            attempts = {}
            for delay in (0, .7):
                time.sleep(delay)
                try:
                    response = http.get(QQUOTE + ",".join(group), timeout=(5, 8))
                    if response.status_code in (403, 429):
                        return attempts, True
                    response.raise_for_status()
                    attempts.update(quote_records(response.content))
                    if len(attempts) == len(group):
                        break
                except requests.RequestException as error:
                    LOG.debug("腾讯批次失败 %s", type(error).__name__)
            return attempts, False

    collected = {}
    # Keep only a small wave in flight. A rate-limit response stops subsequent waves.
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        for i in range(0, len(batches), 3):
            limited = False
            for records, is_limited in executor.map(download, batches[i:i + 3]):
                collected.update(records)
                limited |= is_limited
            if limited:
                LOG.warning("腾讯请求受到限制，停止本轮扫描")
                break
            time.sleep(.15)
    return collected


def report_periods(day, count=6):
    quarter = (day.month - 1) // 3 + 1
    year = day.year
    quarter -= 1
    for _ in range(count):
        if quarter == 0:
            year, quarter = year - 1, 4
        yield year, quarter
        quarter -= 1


def get_profit(bs, symbol, day, connect):
    for year, quarter in report_periods(day):
        def query():
            result = bs.query_profit_data(code=source_code(symbol), year=year, quarter=quarter)
            return api_rows(result)

        try:
            rows = query()
        except RuntimeError:
            connect()
            rows = query()
        for row in sorted(rows, key=lambda item: item["pubDate"], reverse=True):
            # BaoStock supplies a publication date without a time. Same-day
            # records take effect on the following trading day.
            if not row.get("pubDate") or row["pubDate"] >= day.isoformat():
                continue
            return row
    return None


def day_history(bs, symbol, start, day):
    fields = "date,code,open,high,low,close,preclose,amount,tradestatus,isST,turn"
    data = bs.query_history_k_data_plus(source_code(symbol), fields, start_date=start.isoformat(),
                                       end_date=day.isoformat(), frequency="d", adjustflag="3")
    return {row["date"]: row for row in api_rows(data)}


def local_tdx(config_dir):
    """Load mootdx's legacy config from the project, never from the user's home."""
    from unittest.mock import patch

    config_dir.mkdir(parents=True, exist_ok=True)
    with MOOTDX_CONFIG_LOCK:
        with patch.object(Path, "home", return_value=config_dir):
            import mootdx.config as config
            from mootdx.consts import HQ_HOSTS
            from mootdx.quotes import Quotes
        config.CONF = str(config_dir / ".mootdx" / "config.json")
        Path(config.CONF).parent.mkdir(parents=True, exist_ok=True)
        if not Path(config.CONF).exists():
            Path(config.CONF).write_text("{}", encoding="utf-8")
    return Quotes, HQ_HOSTS


def open_tdx_client(quotes, address, timeout):
    # The SDK writes a shared BESTIP while constructing an explicit client.
    with MOOTDX_CONFIG_LOCK:
        return quotes.factory(market="std", server=address, heartbeat=True, timeout=timeout,
                              auto_retry=False, raise_exception=True)


def parse_concepts(content):
    from tdxpy.reader.block_reader import BlockReader

    if len(content) < 386:
        raise ValueError("通达信概念文件头不完整")
    count = struct.unpack_from("<H", content, 384)[0]
    stride = 2813
    if count == 0 or 386 + count * stride > len(content):
        raise ValueError("通达信概念文件长度不符")
    for position in range(386, 386 + count * stride, stride):
        size, _ = struct.unpack_from("<HH", content, position + 9)
        if size > 400:
            raise ValueError("概念文件条目超过固定记录长度")
    frame = BlockReader().get_df(bytearray(content))
    if frame.empty or not frame["code"].str.fullmatch(r"[0-9]{6}").all():
        raise ValueError("通达信概念文件含无效证券代码")
    return frame[["blockname", "code"]].drop_duplicates()


def download_concepts(client):
    filename = "block_gn.dat"
    api = client.client
    metadata = api.get_block_info_meta(filename)
    size = metadata["size"]
    if size < 386 or size > 8_000_000:
        raise ValueError("通达信概念文件大小超出可验证范围")
    # tdxpy 0.2.7 passes the entire file size for every chunk. Request
    # each bounded slice explicitly to avoid overlapping bytes.
    pieces = []
    for offset in range(0, size, 30_000):
        length = min(30_000, size - offset)
        piece = api.get_block_info(filename, offset, length)
        if not piece or len(piece) != length:
            raise ValueError("通达信概念文件分块长度不符")
        pieces.append(piece)
    content = b"".join(pieces)
    checksum = metadata["hash_value"].decode("ascii", errors="ignore").strip("\x00").lower()
    if re.fullmatch(r"[0-9a-f]{32}", checksum) and checksum != "0" * 32:
        if hashlib.md5(content).hexdigest() != checksum:
            raise ValueError("通达信概念文件校验和不符")
    return parse_concepts(content)


def connect_tdx(config_dir, preferred=None, *, quotes_only=False):
    if not quotes_only:
        # Stock enumeration needs the legacy .stocks(market) client.
        from market_ladder.feeds.live import stock_engine
        if stock_engine() == "eltdx":
            from market_ladder.feeds.eltdx_adapter import connect_concepts
            try:
                client, frame = connect_concepts(config_dir, preferred)
                if client is not None:
                    return client, frame
            except Exception as error:
                LOG.warning("eltdx 概念文件不可用（%s），尝试 legacy", type(error).__name__)
    Quotes, hosts = local_tdx(config_dir)
    addresses = [(host, port) for _, host, port in hosts if port == 7709]
    if preferred is not None:
        addresses = [preferred] + [item for item in addresses if item != preferred]
    for address in addresses[:8]:
        client = None
        try:
            started = time.monotonic()
            client = open_tdx_client(Quotes, address, 3)
            if quotes_only:
                probe = client.bars('600000', frequency='1m', offset=1)
                if probe is not None and not probe.empty and {"datetime", "close", "low"} <= set(probe.columns):
                    return client, None
            else:
                block = download_concepts(client)
                if not block.empty:
                    LOG.info("通达信板块节点 %s，耗时 %.2fs", address[0], time.monotonic() - started)
                    return client, block
        except Exception as error:
            LOG.debug("通达信节点 %s: %s", address[0], error)
        if client is not None:
            with suppress(Exception):
                client.close()
    return None, None


def bao_connection():
    # The library creates a raw socket without a configured timeout.
    import baostock as bs
    import baostock.common.context as context

    class BoundedSocket:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def recv(self, size):
            data = self.connection.recv(size)
            if not data:
                raise ConnectionError("BaoStock 连接已关闭")
            return data

    previous = socket.getdefaulttimeout()
    socket.setdefaulttimeout(14)
    try:
        result = bs.login()
    finally:
        socket.setdefaulttimeout(previous)
    if result.error_code != "0":
        raise RuntimeError(f"BaoStock 登录失败：{result.error_code} {result.error_msg}")
    context.default_socket = BoundedSocket(context.default_socket)
    return bs


def number(item):
    result = decimal(item)
    return float(result) if result is not None else None
