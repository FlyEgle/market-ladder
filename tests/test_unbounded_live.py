import datetime as dt
import unittest
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds import live
from market_ladder.sprite import preparation


DAY = dt.date(2026, 12, 4)
STAMP = dt.datetime.combine(DAY, dt.time(13, 10, 10), SHANGHAI).timestamp()


def watchlist(size):
    return [{"symbol": f"sh{600000 + i}", "name": "样本"} for i in range(size)]


def response(symbols, *, status=200, retry=""):
    return Mock(status_code=status, headers={"Retry-After":retry}, content=symbols.encode())


def source_rows(payload):
    return [(symbol, {"stamp":"20261204131000","name":"样本","close":10,"previous":10,"amount":1_000_000,
                      "lots":1000,"upper":11,"high":10.2,"low":9.8})
            for symbol in payload.decode().split(",") if symbol]


class WatchBatchTests(unittest.TestCase):
    def test_tencent_large_lists_rotate_without_losing_earlier_or_later_batches_on_error(self):
        stocks = watchlist(325)
        all_symbols = [row["symbol"] for row in stocks]
        with patch.object(live.time, "time", return_value=STAMP), patch.object(live, "quote_records", side_effect=source_rows):
            feed = live.QuotesFeed(stocks)
            self.addCleanup(feed.close)
            requests_made = []

            def get(url, **kwargs):
                symbols = url.removeprefix(live.QQUOTE).split(",")
                requests_made.append(symbols)
                if len(requests_made) == 2:
                    raise requests.Timeout()
                return response(",".join(symbols))

            feed.http.get = Mock(side_effect=get)
            first = feed.raw_tencent(all_symbols)
            second = feed.raw_tencent(all_symbols)
            third = feed.raw_tencent(all_symbols)
        self.assertEqual([len(batch) for batch in requests_made], [80] * 9)
        self.assertIn(all_symbols[0], first)
        self.assertIn(all_symbols[160], first)
        self.assertNotIn(all_symbols[80], first)
        self.assertIn(all_symbols[-1], second)
        self.assertEqual(set(first) | set(second) | set(third), set(all_symbols))

    def test_tencent_restriction_preserves_success_and_cools_down_remaining_batches(self):
        stocks = watchlist(161)
        feed = live.QuotesFeed(stocks)
        self.addCleanup(feed.close)
        first = ",".join(stock["symbol"] for stock in stocks[:80])
        feed.http.get = Mock(side_effect=[response(first),response("",status=429,retry="90")])
        with patch.object(live.time,"monotonic",return_value=10), patch.object(live.time,"time",return_value=STAMP), \
                patch.object(live, "quote_records", side_effect=source_rows):
            collected = feed.auction()
            self.assertFalse(feed.auction())
        self.assertEqual(len(collected),80)
        self.assertEqual(feed.http.get.call_count,2)
        self.assertEqual(feed.suspend_until,100)

    def test_tdx_failure_is_isolated_and_index_has_its_own_tencent_request(self):
        stocks = watchlist(175)
        tdx = Mock()
        seen = []

        def quotes(codes):
            seen.append(codes)
            if len(seen) == 2:
                raise TimeoutError()
            rows = [{"market":0 if code == live.INDEX[2:] else 1,"code":code,"servertime":"13:10:00",
                     "last_close":10,"price":10,"amount":1_000_000,"vol":1000,"low":9.8,"high":10.2}
                    for code in codes]
            return SimpleNamespace(to_dict=lambda _: rows)

        tdx.quotes.side_effect = quotes
        feed = live.QuotesFeed(stocks,tdx)
        self.addCleanup(feed.close)
        feed.index_http.get = Mock(return_value=response(live.INDEX))
        with patch.object(live.time,"time",return_value=STAMP), patch.object(feed,"tencent",return_value={}), \
                patch.object(live, "quote_records", side_effect=source_rows):
            quotes = feed.poll()
        self.assertEqual([len(group) for group in seen],[80,80,15])
        self.assertFalse(any(live.INDEX[2:] in batch for batch in seen))
        self.assertEqual(len(quotes),95)
        self.assertIsNotNone(feed.index)
        self.assertEqual(feed.index.source,"腾讯")
        self.assertEqual(feed.index_http.get.call_args.args, (live.QQUOTE + live.INDEX,))
        self.assertEqual(feed.tdx_errors,0)
        tdx.close.assert_not_called()

    def test_tencent_snapshots_keep_the_receipt_time_of_their_own_batch(self):
        stocks = watchlist(100)
        feed = live.QuotesFeed(stocks)
        self.addCleanup(feed.close)
        feed.http.get = Mock(side_effect=lambda url,**_: response(url.removeprefix(live.QQUOTE)))
        with patch.object(live.time,"time",side_effect=[STAMP,STAMP+.5,STAMP+1,STAMP+2]), \
                patch.object(live, "quote_records", side_effect=source_rows), patch.object(feed, "tencent_index", return_value=None):
            found = {quote.symbol:quote for quote in feed.poll()}
        self.assertEqual(len(found),100)
        self.assertEqual(found[stocks[0]["symbol"]].sample_time,STAMP+.5)
        self.assertEqual(found[stocks[-1]["symbol"]].sample_time,STAMP+1)

    def test_history_references_are_published_each_completed_warm_batch(self):
        symbols = [stock["symbol"] for stock in watchlist(70)]
        updates = Queue()
        args = SimpleNamespace(db="unused.sqlite3",day=DAY)
        sizes = []

        def prepare(_db, _args, batch, **_):
            sizes.append(len(batch))
            return len(batch)

        def references(_db, values, _day):
            if not sizes:
                return {}, {}
            return {symbol:({600:400},{}) for symbol in values},{symbol:20 for symbol in values}

        with patch.object(preparation,"open_store",return_value=preparation.open_store(":memory:")), \
                patch.object(preparation,"references",side_effect=references), patch.object(preparation,"prepare",side_effect=prepare):
            preparation.warm_references(args,symbols,updates,Event())
        self.assertEqual(sizes,[32,32,6])
        self.assertEqual(updates.get_nowait(),({}, {}))
        self.assertEqual([len(updates.get_nowait()[0]) for _ in sizes],sizes)
