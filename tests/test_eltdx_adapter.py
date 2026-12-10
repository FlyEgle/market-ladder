import datetime as dt
import os
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event, Lock, get_ident
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds import eltdx_adapter as adapter, live
from market_ladder.feeds.limit_radar import MarketBooks
from market_ladder.sprite import runner
from market_ladder.sprite.store import open_store


DAY = dt.date(2026, 12, 9)
STAMP = dt.datetime.combine(DAY, dt.time(9, 36, 0), SHANGHAI).timestamp()


def wire(hhmmss, price):
    return hhmmss * 100 + 1 - round(price * 100)


def snapshot(code, price=10., **changes):
    data = dict(full_code=code, last_price=price, time_raw=wire(93559, price), pre_close_price=price,
                open_price=price, high_price=price, low_price=price, amount=1_000_000, total_hand=1000,
                buy_levels=[SimpleNamespace(price=price, volume=123)], sell_levels=[SimpleNamespace(price=0, volume=0)])
    return SimpleNamespace(**(data | changes))


def response_rows(payload):
    for symbol in payload.decode().split(","):
        yield symbol, {"close": 10, "previous": 10, "upper": 12 if symbol.startswith("sh688") else 11,
                       "name": "样本", "stamp": "20261209093559", "low": 10, "high": 10,
                       "amount": 1_000_000, "lots": 1000}


def fake_response(url, **kwargs):
    return Mock(status_code=200, content=url.removeprefix(live.QQUOTE).encode())


class AdapterTests(unittest.TestCase):
    def test_exchange_seconds_and_quote_clock_boundaries(self):
        for raw, price, expected in [
            (wire(90000, 10), 10, "09:00:00"), (9253522, 1023.79, "09:35:59"),
            (wire(91500, 1502), 1502., "09:15:00"), (wire(113000, 1502), 1502., "11:30:00"),
            (wire(113002, 10), 10, "11:30:02"), (wire(125800, 10), 10, "12:58:00"),
            (wire(130000, 10768.18), 10768.18, "13:00:00"), (wire(150000, 10768.18), 10768.18, "15:00:00"),
            (wire(150003, 10), 10, "15:00:03"), (15299174, 10.27, "15:30:02"),
            (15150101, 1502., "15:30:03"), (14223783, 10768.18, "15:30:06"),
            (wire(160000, 10), 10, "16:00:00"),
        ]:
            with self.subTest(raw=raw):
                value = adapter.decode_eltdx_time(raw, price, DAY)
                self.assertIsNotNone(value)
                self.assertEqual((value.date(), value.time().isoformat(), value.tzinfo), (DAY, expected, SHANGHAI))
        cases = [(9270001, 0), (9300001, 0), (wire(113002, -1), -1),
                 (9253523, 1023.79), (None, 10), (1.5, 10), (True, 10), (9355901, True),
                 (1, float("inf")), (1, float("nan")), (1, -1)]
        cases += [(wire(clock, 10), 10) for clock in (85959, 96030, 93560, 160001, 240001)]
        for raw, price in cases:
            with self.subTest(raw=raw, price=price):
                self.assertIsNone(adapter.decode_eltdx_time(raw, price, DAY))

    def test_lunch_probe_accepts_morning_settlement_but_live_sampling_filters_it(self):
        symbol = "sh600000"
        lunch = dt.datetime.combine(DAY, dt.time(12, 58), SHANGHAI)
        reopen = dt.datetime.combine(DAY, dt.time(13), SHANGHAI)
        class LunchClock(dt.datetime):
            @classmethod
            def now(cls, tz):
                return lunch.astimezone(tz)

        native = Mock()
        native.quotes.get_snapshots.return_value = [snapshot(symbol, time_raw=wire(113002, 10))]
        client = adapter.EltdxClient(native, "node")
        self.addCleanup(client.close)
        with patch.object(adapter.dt, "datetime", LunchClock):
            self.assertTrue(client.ready())
        native.quotes.get_snapshots.assert_called_once_with([symbol], on_missing="skip")
        row, = client.snapshots([symbol], DAY)
        point = live.tdx_point(symbol, row, DAY)
        self.assertIsNotNone(point)
        for poll in (lunch.timestamp(), reopen.timestamp()):
            self.assertIsNone(live.sampled(point, poll, poll + .1))
        native.quotes.get_snapshots.return_value = [snapshot(symbol, time_raw=wire(130000, 10))]
        row, = client.snapshots([symbol], DAY)
        fresh = live.tdx_point(symbol, row, DAY)
        self.assertIsNotNone(live.sampled(fresh, reopen.timestamp(), reopen.timestamp() + .1))

    def test_shards_exact_membership_and_reject_ambiguous_and_invalid_rows(self):
        codes = [f"sh{600000+i}" for i in range(160)] + ["sz000001", "sz300001", "sh688787"]
        def snapshots(batch, *, on_missing):
            self.assertEqual(on_missing, "skip")
            rows = [snapshot(code) for code in batch]
            if codes[0] in batch:
                rows.extend([snapshot(codes[0]), snapshot(codes[95]), snapshot(live.INDEX)])
                rows[1].time_raw += 1
                rows[2].buy_levels = []
                del rows[3].amount
                rows.pop(4)
            return rows
        native = Mock()
        native.quotes.get_snapshots.side_effect = snapshots
        client = adapter.EltdxClient(native, "node")
        rows = client.snapshots(codes + [codes[0][2:], "399001", live.INDEX], DAY)
        self.assertEqual([len(c.args[0]) for c in native.quotes.get_snapshots.call_args_list], [80, 80, 3])
        self.assertEqual([r["code"] for r in rows], [s[2:] for s in codes[5:]])
        self.assertEqual(rows[-1], dict(market=1, code="688787", price=10, last_close=10, low=10, high=10,
                                        open=10, vol=1000, amount=1_000_000, bid1=10, ask1=0,
                                        bid_vol1=123, ask_vol1=0, servertime="09:35:59"))
        self.assertEqual(rows[-3]["market"], 0)
        client.close()
        client.close()
        native.close.assert_called_once()

    def test_native_pull_and_shutdown_have_bounded_waits(self):
        release = Event()
        native = Mock()
        native.quotes.get_snapshots.side_effect = lambda *a, **kw: release.wait(5) and []
        native.close.side_effect = lambda: release.wait(5)
        client = adapter.EltdxClient(native, "node")
        try:
            start = time.monotonic()
            for _ in range(2):
                with self.assertRaises(TimeoutError):
                    client.snapshots(["sh600000"], DAY, deadline=time.monotonic() + .05)
            native.quotes.get_snapshots.assert_called_once()
            client.close()
            self.assertLess(time.monotonic() - start, 1.5)
        finally:
            release.set()

    def test_ranked_node_requires_valid_probe_and_forces_local_cache(self):
        hosts = Mock()
        hosts.load_server_hosts.return_value = ["slow", "fast", "down"]
        hosts.load_money_flow_hosts.return_value = []
        hosts.probe_hosts.return_value = [SimpleNamespace(host=h, ok=ok, latency_ms=ms)
                                          for h, ok, ms in [("slow", True, 20), ("down", False, None), ("fast", True, 1)]]
        fast, slow = Mock(), Mock()
        fast.quotes.get_snapshots.return_value = [snapshot("sh600000", time_raw=0)]
        slow.quotes.get_snapshots.return_value = [snapshot("sh600000")]
        sdk = SimpleNamespace(Client=Mock())
        sdk.Client.from_hosts.side_effect = [fast, slow]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ELTDX_DATA_DIR": "/invalid"}), \
             patch.dict(sys.modules, {"eltdx": sdk, "eltdx.hosts": hosts}):
            provider = Path(tmp) / "provider"
            client = adapter.connect(provider)
            self.assertEqual(os.environ["ELTDX_DATA_DIR"], str((provider / "eltdx").resolve()))
            self.assertEqual([c.args[0] for c in sdk.Client.from_hosts.call_args_list], [["fast"], ["slow"]])
            fast.close.assert_called_once()
            self.assertEqual(client.node, "slow")
            slow.quotes.get_snapshots.assert_called_once_with(["sh600000"], on_missing="skip")
            client.close()

    def test_flags_and_missing_binary_fall_back_without_loading_legacy(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MARKET_LADDER_TDX_ENGINE", None)
            self.assertEqual(live.stock_engine(), "legacy")
            os.environ["MARKET_LADDER_TDX_ENGINE"] = "eltdx"
            self.assertEqual(live.stock_engine(), "eltdx")
            self.assertEqual(live.stock_engine("tencent"), "off")
            with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {"eltdx": None}), \
                 patch.object(live, "connect_best") as legacy:
                self.assertIsNone(live.restore_primary(tmp, None, engine="eltdx"))
                self.assertIsNone(live.restore_primary(tmp, None, engine="off"))
                legacy.assert_not_called()
                self.assertIs(live.restore_primary(tmp, None, engine="legacy"), legacy.return_value)


class RadarBookTests(unittest.TestCase):
    def books(self, *, verify=False, engine="eltdx"):
        with patch.dict(os.environ, {"MARKET_LADDER_TDX_ENGINE": engine}):
            books = MarketBooks(Path("unused"), verify_names=verify)
        self.addCleanup(books.close)
        return books

    def test_separate_native_connection_first_level_and_star_close_frames(self):
        radar = self.books()
        sprite = live.QuotesFeed([], adapter.EltdxClient(Mock(), "sprite"))
        self.addCleanup(sprite.close)
        native = Mock()
        client = adapter.EltdxClient(native, "radar")
        with patch.object(adapter, "connect", return_value=client) as connect:
            radar.connect()
        connect.assert_called_once_with(radar.directory, pool_size=2, stop=radar.stop)
        self.assertIsNot(radar.feed.tdx, sprite.tdx)
        self.assertEqual(radar.status()["node"], "radar")
        codes = ["sh688787", "sh688001"] + [f"sz{300000+i}" for i in range(80)]
        def get(batch, *, on_missing):
            self.assertEqual(on_missing, "skip")
            rows = []
            for code in batch:
                price = {"sh688787": 12., "sh688001": 8.}.get(code, 10.)
                bid, ask = (0, 8.) if price == 8. else (price, 0)
                rows.append(snapshot(code, price, pre_close_price=10., time_raw=wire(clock, price),
                                     buy_levels=[SimpleNamespace(price=bid, volume=325), None],
                                     sell_levels=[SimpleNamespace(price=ask, volume=740), None]))
            return rows
        native.quotes.get_snapshots.side_effect = get
        for clock in (150001, 150500):
            close = dt.datetime.combine(DAY, dt.time(15, clock//100 % 100, clock%100), SHANGHAI)
            with patch.object(time, "time", return_value=close.timestamp()):
                up, down, *rest = radar.batch(codes, DAY)
            self.assertEqual(len(rest), 80)
            self.assertEqual((up["book"], up["fund"], up["stamp"]), (True, 12*325*100, close.timestamp()))
            self.assertEqual((down["down_book"], down["sell_fund"], down["source"]), (True, 8*740*100, "通达信"))
        self.assertEqual([len(c.args[0]) for c in native.quotes.get_snapshots.call_args_list], [80,2,80,2])

    def test_first_tencent_name_verification_gates_mixed_and_missing_names(self):
        radar = self.books(verify=True)
        good, risk, unnamed, new = ("sh600000","sh600001","sh600002","sh600003")
        native = Mock()
        native.quotes.get_snapshots.side_effect = lambda codes, **kw: [snapshot(c) for c in codes]
        radar.feed.tdx = adapter.EltdxClient(native, "node")
        rows = dict(response_rows(",".join((good, risk, unnamed, new)).encode()))
        rows[risk]["name"] = "*ST测试"
        rows[unnamed]["name"] = ""
        with patch.object(time, "time", return_value=STAMP), patch.object(radar.feed, "raw_tencent",
                side_effect=lambda codes: {s: rows[s] for s in codes}) as tencent:
            batch = radar.batch([good, risk, unnamed], DAY)
            self.assertEqual([(q["symbol"], q["source"]) for q in batch], [(good, "腾讯")])
            native.quotes.get_snapshots.assert_not_called()
            batch = radar.batch([new, good, risk, unnamed], DAY)
            self.assertEqual({q["symbol"]: q["source"] for q in batch}, {new: "腾讯", good: "通达信"})
            self.assertNotIn(unnamed, radar.checked)
            self.assertEqual([c.args[0] for c in tencent.call_args_list], [[good, risk, unnamed], [new]])
            native.quotes.get_snapshots.assert_called_once_with([good], on_missing="skip")

    def test_circuit_paces_backup_backs_off_then_recovers(self):
        radar = self.books()
        symbol = "sh600000"
        first, second = Mock(node="old"), Mock(node="new")
        first.snapshots.side_effect = [TimeoutError(), []]
        second.snapshots.return_value = [adapter.snapshot_row(symbol, snapshot(symbol), DAY)]
        now = 1000.
        with (patch.object(adapter, "connect", side_effect=[first, None, second]) as connect,
              patch.object(time, "monotonic", side_effect=lambda: now),
              patch.object(time, "time", return_value=STAMP),
              patch.object(radar.feed, "raw_tencent", return_value=dict(response_rows(symbol.encode()))) as tencent):
            radar.connect()
            self.assertEqual(radar.batch([symbol], DAY)[0]["source"], "腾讯")
            now += 3
            self.assertEqual(radar.batch([symbol], DAY), [])  # Tencent's 15s cooldown persists.
            first.close.assert_called_once()
            self.assertEqual((radar.status()["active"], radar.status()["retryIn"]), ("tencent", 120))
            now += 15
            self.assertEqual(radar.batch([symbol], DAY)[0]["source"], "腾讯")
            radar.connect()
            self.assertEqual(connect.call_count, 1)
            now += 105
            radar.connect()
            self.assertEqual(radar.status()["retryIn"], 240)
            now += 240
            radar.connect()
            self.assertEqual(radar.batch([symbol], DAY)[0]["source"], "通达信")
            self.assertEqual((radar.status()["active"],radar.status()["node"],radar.errors), ("eltdx","new",0))
            self.assertEqual(tencent.call_count, 2)

    def test_parallel_radar_channels_check_each_batch_and_isolate_failure(self):
        radar = self.books()
        native = Mock()
        client = radar.feed.tdx = adapter.EltdxClient(native, "radar", pool_size=2)
        codes = [f"sh{600000+i}" for i in range(160)]
        gate, lock = Barrier(2), Lock()
        callers = set()

        def pull(batch, *, on_missing):
            self.assertEqual(on_missing, "skip")
            self.assertEqual(len(batch), 80)
            with lock:
                callers.add(get_ident())
            gate.wait(timeout=2)  # Neither RPC may be serialized behind its sibling.
            if batch[0] == codes[80]:
                raise TimeoutError()
            return [snapshot(s) for s in batch] + [snapshot(codes[80]), snapshot(codes[0])]

        native.quotes.get_snapshots.side_effect = pull
        caller = get_ident()
        def fallback(wanted):
            self.assertEqual(get_ident(), caller)
            self.assertEqual(wanted, codes[80:])
            return dict(response_rows(",".join(wanted).encode()))

        with patch.object(radar.feed, "raw_tencent", side_effect=fallback), patch.object(time, "time", return_value=STAMP):
            rows = radar.batch(codes, DAY)
        self.assertEqual(len(callers), 2)
        self.assertIs(radar.feed.tdx, client)
        self.assertEqual([q["symbol"] for q in rows], codes[1:])  # definitive duplicate rejected
        self.assertTrue(all(q["source"] == "腾讯" for q in rows[79:]))
        self.assertTrue(all(q["source"] == "通达信" for q in rows[:79]))

    def test_timed_out_rpc_keeps_one_slot_and_cannot_poison_next_result(self):
        release = Event()
        native = Mock()
        client = adapter.EltdxClient(native, "radar", pool_size=2)
        self.addCleanup(client.close)
        def pull(symbols, **_):
            if symbols == ["sh600000"]:
                release.wait(3)
            return [snapshot(symbols[0])]
        native.quotes.get_snapshots.side_effect = pull
        try:
            with self.assertRaises(TimeoutError):
                client.snapshots(["sh600000"], DAY, deadline=time.monotonic()+.02)
            self.assertEqual([r["code"] for r in client.snapshots(["sh688787"], DAY)], ["688787"])
        finally:
            release.set()

    def test_disabled_and_legacy_radar_never_open_native_pool(self):
        with patch.object(adapter, "connect") as native, patch("market_ladder.feeds.limit_radar.connect_best") as legacy:
            off = self.books(engine="off")
            off.connect()
            self.assertEqual((off.status()["active"], off.status()["fallback"]), ("tencent", False))
            legacy.assert_not_called()
            radar = self.books(engine="legacy")
            radar.connect()
            legacy.assert_called_once_with(radar.directory, None)
            native.assert_not_called()


class PoolTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"MARKET_LADDER_TDX_ENGINE": "eltdx"}))
        self.native = Mock()
        self.symbols = ["sh600000", "sh688787"]
        self.feed = live.QuotesFeed([{"symbol": s} for s in self.symbols], adapter.EltdxClient(self.native, "node"))
        self.addCleanup(self.feed.close)
        self.feed.http.get = Mock(side_effect=fake_response)
        self.feed.index_http.get = Mock(side_effect=fake_response)
        self.enterContext(patch.object(live, "quote_records", side_effect=response_rows))
        self.enterContext(patch.object(live.time, "time", return_value=STAMP))

    def test_independent_index_and_stock_hole_cooldown(self):
        first, star = self.symbols
        self.native.quotes.get_snapshots.return_value = [snapshot(first, time_raw=0), snapshot(star, total_hand=100000)]
        points = {p.symbol: p for p in self.feed.poll()}
        self.assertEqual((points[first].source, points[star].source, points[star].shares), ("腾讯", "通达信", 100000))
        self.assertEqual(self.feed.static[star], (10, 12))
        self.feed.partial_at = 0
        self.assertEqual(len(self.feed.poll()), 2)
        self.assertEqual(self.feed.http.get.call_args.args, (live.QQUOTE + first,))
        self.assertEqual([p.symbol for p in self.feed.poll()], [star])
        self.assertEqual(self.feed.http.get.call_count, 2)
        self.assertEqual(self.feed.index.source, "腾讯")
        self.assertEqual(self.feed.index_http.get.call_count, 3)
        for call in self.feed.index_http.get.call_args_list:
            self.assertEqual(call.args, (live.QQUOTE + live.INDEX,))
        for call in self.native.quotes.get_snapshots.call_args_list:
            self.assertEqual(call.args[0], self.symbols)
        self.assertEqual(self.feed.engine_status()["node"], "node")

    def test_three_empty_rounds_trip_even_with_good_index_and_stock_backup(self):
        self.native.quotes.get_snapshots.side_effect = [[], TimeoutError(), [snapshot(self.symbols[0], price=0)]]
        for failure in range(1, 4):
            self.assertEqual([p.source for p in self.feed.poll()], ["腾讯", "腾讯"])
            self.assertEqual(self.feed.tdx_errors, failure)
            self.assertEqual(self.feed.index.source, "腾讯")
        self.native.close.assert_called_once()
        self.assertIsNone(self.feed.tdx)
        self.assertTrue(self.feed.engine_status(30)["fallback"])
        self.assertEqual(self.feed.engine_status(30)["retryIn"], 30)
        self.assertEqual(len(self.feed.poll()), 2)
        self.assertEqual(self.native.quotes.get_snapshots.call_count, 3)

    def test_index_errors_do_not_drop_stock_prices_or_affect_stock_backup_cooldown(self):
        first, star = self.symbols
        self.native.quotes.get_snapshots.return_value = [snapshot(first)]
        self.feed.index_http.get.side_effect = requests.Timeout()
        self.assertEqual([p.symbol for p in self.feed.poll()], [first, star])
        self.assertIsNone(self.feed.index)
        self.assertEqual(self.feed.errors, 0)
        self.feed.index_http.get.side_effect = fake_response
        self.feed.suspend_until = time.monotonic() + 60
        self.assertEqual([p.symbol for p in self.feed.poll()], [first])
        self.assertEqual(self.feed.index.source, "腾讯")

    def test_auction_and_initial_risk_validation(self):
        first, held = self.symbols
        self.feed.replace_stocks([{"symbol": first}, {"symbol": held, "holding": True}])
        self.native.quotes.get_snapshots.return_value = [snapshot(s) for s in self.symbols]
        def flagged(data):
            for symbol, row in response_rows(data):
                if symbol != live.INDEX:
                    row.update(name="*ST样本", upper=10.5)
                yield symbol, row
        with patch.object(live, "quote_records", side_effect=flagged):
            self.assertEqual(set(self.feed.auction()), set(self.symbols))
            self.native.quotes.get_snapshots.assert_not_called()
            self.feed.index_http.get.assert_not_called()
            points = self.feed.poll()
        self.assertEqual([p.symbol for p in points], [held])
        self.assertEqual((points[0].upper, self.feed.risky_positions, self.feed.discarded), (10.5, {held}, {first}))


class ReconnectTests(unittest.TestCase):
    def test_runner_keeps_polling_during_backoff_and_adopts_recovered_client(self):
        elapsed = [0]
        probe_times, polls = [], []
        start = dt.datetime.fromtimestamp(STAMP, SHANGHAI)
        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return start + dt.timedelta(seconds=elapsed[0])

        class InlineThread:
            def __init__(self, target, args=(), **_):
                self.target, self.args = target, args
            def start(self):
                self.target(*self.args)
            def is_alive(self):
                return False

        restored = Mock()
        feed = Mock(engine="eltdx", tdx=Mock(), index=None, round_trip=0)
        def poll():
            if elapsed[0] == 0:
                feed.tdx = None  # The third invalid round tripped the circuit.
            polls.append(feed.tdx)
            return []

        def probe(*_, engine, stop):
            self.assertEqual(engine, "eltdx")
            self.assertFalse(stop.is_set())
            probe_times.append(elapsed[0])
            return restored if len(probe_times) == 6 else None

        feed.poll.side_effect = poll
        with tempfile.TemporaryDirectory() as tmp, closing(open_store(":memory:")) as db:
            db.execute("INSERT INTO sprite_sessions VALUES(?)", (DAY.isoformat(),))
            args = SimpleNamespace(day=DAY, db=Path(tmp) / "market.sqlite3", seconds=1080, source="auto",
                                   send=False, tdx=None, output=None)
            pool = {"sourceDate": "2026-12-08", "issues": [], "stocks": [], "sectors": []}
            with (patch.object(runner, "QuotesFeed", return_value=feed), patch.object(runner, "AlertWorker"),
                  patch.object(runner, "Thread", InlineThread), patch.object(runner, "restore_primary", side_effect=probe),
                  patch.object(runner.dt, "datetime", Clock), patch.object(runner.time, "monotonic", side_effect=lambda: elapsed[0]),
                  patch.object(runner.time, "sleep", side_effect=lambda delay: elapsed.__setitem__(0, elapsed[0] + delay))):
                runner.run(db, args, pool, view=[{}])
        # Probe results are consumed on the next 3s poll.
        self.assertEqual(probe_times, [30, 93, 216, 459, 762, 1065])
        self.assertEqual(len(polls), 360)
        self.assertIs(polls[-1], restored)
