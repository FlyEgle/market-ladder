"""Dated Eastmoney pools and isolated, paced level-one radar snapshots."""
import datetime as dt
import logging
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from threading import Event

import requests

from market_ladder.feeds import eltdx_adapter
from market_ladder.feeds.eastmoney import pool_annotations
from market_ladder.feeds.live import QuotesFeed, connect_best, tdx_time, traded_shares
from market_ladder.feeds.market import BOOK_LOT_SHARES, SHANGHAI, decimal, limit_price, market_board, number, lower_price, risky_name

POOLS = {"sealed":"getTopicZTPool", "broken":"getTopicZBPool",
         "down":"getTopicDTPool", "yesterday":"getYesterdayZTPool"}
BATCH = 80
LOG = logging.getLogger("limit-radar")


def clock_stamp(day, raw):
    try:
        clock = str(int(raw)).zfill(6)
        value = dt.datetime.strptime(clock, "%H%M%S").time()
        if dt.time(9,25) <= value <= dt.time(15, 1):
            return dt.datetime.combine(day,value,SHANGHAI).timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    return None


class EastPools:
    def __init__(self):
        self.http = requests.Session()
        self.http.headers.update({"Referer":"https://quote.eastmoney.com/ztb/detail","User-Agent":"Mozilla/5.0"})
        self.until = 0
        self.failures = 0

    def fetch(self, kind, day):
        if time.monotonic() < self.until:
            raise RuntimeError("东财冷却中")
        params = {"ut":"7eea3edcaed734bea9cbfc24409ed989","dpt":"wz.ztzt","Pageindex":0,
                  "pagesize":1000,"sort":"fbt:asc" if kind in ("sealed","broken") else "zdp:desc",
                  "date":day.strftime("%Y%m%d")}
        try:
            response = self.http.get("https://push2ex.eastmoney.com/"+POOLS[kind],params=params,timeout=(2,3))
            if response.status_code in (403,429):
                retry = response.headers.get("Retry-After","")
                self.until = time.monotonic()+max(60*2**min(self.failures,4), int(retry) if retry.isdigit() else 0)
            response.raise_for_status()
            payload = response.json()
            obj = payload.get("data") or {}
            if str(obj.get("qdate")) != params["date"] or not isinstance(obj.get("pool"),list):
                raise ValueError("东财池日期或结构待核")
            if len(obj["pool"]) < int(obj.get("tc") or 0):
                raise ValueError("东财池分页不完整")
            result = {}
            for code, row in pool_annotations(payload,day).items():
                symbol = ("sh" if str(code).startswith("6") else "sz")+str(code)
                if not market_board(symbol) or risky_name(row.get("n")):
                    continue
                result[symbol] = {"name":row.get("n"),"close":(number(row.get("p")) or 0)/1000,
                    "change":number(row.get("zdp")), "amount":number(row.get("amount")),
                    "fund":number(row.get("fund")),"fbt":clock_stamp(day,row.get("fbt")),
                    "lbt":clock_stamp(day,row.get("lbt")),"zbc":number(row.get("zbc")),
                    "industry":row.get("hybk"),"floatCap":number(row.get("ltsz")),
                    "providerLevel":number(row.get("lbc")),"turnover":number(row.get("hs"))}
            self.failures = 0
            return result
        except (requests.RequestException, ValueError, AttributeError, TypeError):
            self.failures += 1
            self.until = max(self.until,time.monotonic()+min(120,4*2**min(self.failures,5)))
            raise


def book(symbol, row, day, now, source):
    """Normalize only traded, same-day quotes with verified limit prices."""
    if not market_board(symbol) or risky_name(row.get("name")):
        return None
    stamp = str(row.get("stamp") or "")
    if not stamp.startswith(day.strftime("%Y%m%d")) or len(stamp)!=14:
        return None
    try:
        stamped=dt.datetime.strptime(stamp,"%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI)
    except ValueError:
        return None
    if stamped.time()<dt.time(9,25):
        return None
    # Tencent keeps publishing dated closing quotes after the closing auction.
    at = stamped.timestamp()
    close, ref, high, upper = (decimal(row.get(k)) for k in ("close","previous","high","upper"))
    amount = number(row.get("amount"))
    if (not at or at>now+2 or not amount or amount<0 or not ref or ref<=0 or not close or close<=0
            or upper != limit_price(ref,symbol) or close>upper or high and high>upper):
        return None
    bid, ask, size = (decimal(row.get(k)) for k in ("bid","ask","bidLots"))
    lower = lower_price(ref, symbol)
    reported_lower = decimal(row.get("lower"))
    if lower <= 0 or close < lower or (reported_lower is not None and reported_lower != lower):
        lower = None  # A disputed floor must not discard an otherwise valid upper-side quote.
    ask_size = decimal(row.get("askLots"))
    down_book = None if None in (lower, bid, ask, ask_size) else ask == lower and bid == 0 and ask_size > 0
    lots, low = number(row.get("lots")), number(row.get("low"))
    shares = traded_shares(amount, lots, low, float(high)) if lots and low and high else None
    sealed_book = None if None in (bid,ask,size) else bid==upper and ask==0 and size>0
    return {"symbol":symbol,"source":source,"stamp":at,"open":number(row.get("open")),"close":float(close),"upper":float(upper),
            "previous":float(ref),"high":float(high or close),"change":float((close/ref-1)*100),
            "lower":float(lower) if lower is not None else None,"ask":float(ask) if ask is not None else None,"down_book":down_book,
            "sell_fund":float(lower * ask_size * BOOK_LOT_SHARES) if down_book else (0 if down_book is False else None),
            "vwap":amount/shares if shares else None,"amount":amount,"down":close==lower,"book":sealed_book,
            "fund":float(upper * size * BOOK_LOT_SHARES) if sealed_book else None,
            "floatCap":number(row.get("floatCap")),"turnover":number(row.get("turnover"))}


class MarketBooks:
    """One radar-owned QuotesFeed connection for both rings. The sprite's socket stays independent."""
    def __init__(self, directory, verify_names=False):
        self.feed = QuotesFeed([])
        self.directory = directory
        self.reconnect = float("inf") if self.feed.engine == "off" else 0
        self.retry_delay = 120
        self.stop = Event()
        self.errors = 0
        self.verify_names = verify_names
        self.checked = set()
        self.eligible = set()
        self.tencent_next = {}
        self.tencent_request = 0
        # Only raw primary requests run here. Rate limits, eligibility and retries
        # belong to the calling radar thread, including on the partial-failure path.
        self._second = ThreadPoolExecutor(1, thread_name_prefix="radar-books")

    @property
    def parallel(self):
        client = self.feed.tdx
        return self.feed.engine == "eltdx" and isinstance(client, eltdx_adapter.EltdxClient) and client.pool_size == 2

    def close(self):
        self.stop.set()
        self._second.shutdown(wait=True, cancel_futures=True)
        self.feed.close()

    def connect(self):
        if self.feed.engine == "off" or self.feed.tdx is not None or self.stop.is_set() or time.monotonic() < self.reconnect:
            return
        try:
            if self.feed.engine == "eltdx":
                client = eltdx_adapter.connect(self.directory, pool_size=2, stop=self.stop)
            else:
                client = connect_best(self.directory, None)
        except Exception as error:
            LOG.warning("雷达主源探活失败：%s", type(error).__name__)
            client = None
        if client is None:
            self.defer_reconnect()
        else:
            self.errors = 0
            self.feed.tdx = client

    def defer_reconnect(self):
        self.reconnect = time.monotonic() + self.retry_delay
        self.retry_delay = min(600, self.retry_delay * 2)

    def status(self):
        connected = self.feed.tdx is not None
        enabled = self.feed.engine != "off"
        return {"configured": self.feed.engine, "active": self.feed.engine if connected else "tencent",
                "node": self.feed.engine_status()["node"], "fallback": enabled and not connected,
                "failures": self.errors, "retryIn": max(0, round(self.reconnect - time.monotonic()))
                if enabled and not connected else 0}

    def tencent_books(self, symbols, day):
        now = time.monotonic()
        due = [s for s in symbols if self.tencent_next.get(s, 0) <= now]
        if not due or now < self.feed.suspend_until:
            return []
        time.sleep(max(0, self.tencent_request - now))
        now = time.monotonic()
        self.tencent_request = now + .5
        self.tencent_next.update((s, now + 15) for s in due)
        rows = self.feed.raw_tencent(due)
        received = time.time()
        result = []
        for symbol in due:
            row = rows.get(symbol)
            if not row:
                continue
            if self.verify_names:
                name = row.get("name")
                if not name:
                    continue
                self.checked.add(symbol)
                if risky_name(name):
                    self.eligible.discard(symbol)
                    continue
                self.eligible.add(symbol)
            if q := book(symbol, row, day, received, "腾讯"):
                result.append(q)
        return result

    def primary_books(self, client, symbols, day):
        if self.feed.engine == "eltdx":
            records = client.snapshots(symbols, day)
        else:
            records = client.quotes([s[2:] for s in symbols]).to_dict("records")
        now = time.time()
        rows = {}
        for item in records:
            symbol = ("sh" if item["market"] == 1 else "sz") + item["code"]
            ref = decimal(item.get("last_close"))
            if symbol not in symbols or ref is None or ref <= 0:
                continue
            try:
                clock = tdx_time(item.get("servertime"))
            except ValueError:
                continue
            row = {"stamp": day.strftime("%Y%m%d") + clock.strftime("%H%M%S"), "previous": ref,
                   "upper": limit_price(ref, symbol), "close": item.get("price"), "high": item.get("high"),
                   "open": item.get("open"), "amount": item.get("amount"), "bid": item.get("bid1"),
                   "ask": item.get("ask1"), "bidLots": item.get("bid_vol1"), "askLots": item.get("ask_vol1"),
                   "low": item.get("low"), "lots": item.get("vol")}
            if q := book(symbol, row, day, now, "通达信"):
                rows[symbol] = q
        return rows

    def _primary(self, client, symbols, day):
        try:
            return self.primary_books(client, symbols, day)
        except Exception as error:
            LOG.debug("雷达主源取数失败：%s", type(error).__name__)
            return {}

    def batch(self, symbols, day):
        ordered = list(dict.fromkeys(s for s in symbols if s not in self.feed.discarded))
        books = []
        step = 2 * BATCH if self.parallel else BATCH
        for start in range(0, len(ordered), step):
            client = self.feed.tdx
            batches = [ordered[pos:pos+BATCH] for pos in range(start, min(start+step, len(ordered)), BATCH)]
            if client is None:
                for batch in batches:
                    books.extend(self.tencent_books(batch, day))
                continue
            primary = [[s for s in batch if not self.verify_names or s in self.eligible] for batch in batches]
            second = (self._second.submit(self._primary, client, primary[1], day)
                      if len(primary) == 2 and primary[1] else None)
            results = [self._primary(client, primary[0], day) if primary[0] else {}]
            if len(primary) == 2:
                results.append(second.result() if second else {})
            healthy = misses = 0
            for batch, wanted, rows in zip(batches, primary, results):
                backup = [s for s in batch if s not in self.checked] if self.verify_names else []
                books.extend(rows.values())
                if wanted:
                    if len(rows) * 2 >= len(wanted):
                        healthy += 1
                    else:
                        misses += 1
                        backup.extend(s for s in wanted if s not in rows)
                books.extend(self.tencent_books(backup, day))
            # A healthy sibling keeps its primary connection. Only degraded chunks
            # borrow Tencent; two failed batches without a healthy reply trip the fuse.
            if healthy:
                self.errors = 0
                self.retry_delay = 120
            elif misses:
                self.errors += misses
                if self.errors >= 2:
                    self.feed.tdx = None
                    self.defer_reconnect()
                    with suppress(Exception):
                        client.close()
        return books


class ScanRing:
    """Interleave cold batches with due hot batches; pace requests across a full rotation."""
    def __init__(self,symbols):
        self.symbols = tuple(sorted(symbols))
        self.round = deque()
        self.due = {}
        self.next_cold = 0
        self.next_round = 0
        self.served_cold = False

    def batch(self, now, hot, primary, core=frozenset()):
        interval = 3 if primary else 15
        hot = hot | core
        def ready(group):
            return sorted((s for s in group if self.due.get(s, 0) <= now),
                          key=lambda s: (self.due.get(s, 0), s))
        batch = ready(core)[:BATCH]
        if len(batch) == BATCH:
            self.due.update((s, now + interval) for s in batch)
            return batch
        ordinary = ready(hot - core)
        if not self.round and now>=self.next_round:
            self.round.extend(s for s in self.symbols if s not in hot)
            self.next_round = now + (20 if primary else 25)
            self.next_cold = now
        # Give a due cold batch a turn even in a very broad rally.
        if self.round and now>=self.next_cold and (not ordinary or not self.served_cold):
            while self.round and len(batch)<BATCH:
                s=self.round.popleft()
                if s not in hot and self.due.get(s,0)<=now:
                    batch.append(s)
            self.next_cold = now + min(.4, (16 if primary else 21)*BATCH/max(BATCH,len(self.symbols)))
            self.served_cold = True
        elif ordinary:
            self.served_cold = False
        batch.extend(ordinary[:BATCH-len(batch)])
        for symbol in batch:
            self.due[symbol] = now+interval
        return batch
