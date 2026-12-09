import datetime as dt
import os
import unittest
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds import eltdx_adapter as adapter, history, live
from market_ladder.review import universe
from market_ladder.watch import selector


DAY = dt.date(2026, 12, 9)


def wire(t, low=10., vol=1200, amount=12000):
    return SimpleNamespace(time=t, open=10., high=10., low=low, close=10.,
                           volume_wire_value=vol, amount=amount)


class MinuteTransport(unittest.TestCase):
    def test_two_pages_overlap_and_corrupt_turnover_match_old_bar_contract(self):
        origin = dt.datetime.combine(DAY, dt.time(9, 31), SHANGHAI)
        newer = [wire(origin + dt.timedelta(minutes=i)) for i in range(799)]
        newer.append(newer[-1])
        older = [newer[0], wire(origin - dt.timedelta(days=1)),
                 wire(origin - dt.timedelta(days=2), amount=2)]
        native = Mock()
        native.bars.get.side_effect = lambda symbol,period,start,count: SimpleNamespace(
            full_code=symbol, start=start, bars=older if start else newer)
        client = adapter.EltdxClient(native, "test")
        legacy = Mock()

        def legacy_page(code, frequency, start, offset):
            return pd.DataFrame([dict(datetime=row.time.strftime("%Y-%m-%d %H:%M"),
                                      open=row.open, high=row.high, low=row.low, close=row.close,
                                      vol=row.volume_wire_value, amount=row.amount)
                                 for row in (older if start else newer)])
        legacy.bars.side_effect = legacy_page
        with patch.object(history.time, "sleep"):
            actual = list(history.tdx_history(client, "sh600000", 2))
            self.assertEqual(actual, list(history.tdx_history(legacy, "sh600000", 2)))
        self.assertEqual(len(actual), 800)
        self.assertEqual([c.kwargs for c in native.bars.get.call_args_list],
                         [dict(period="1m",start=i,count=800) for i in (0,800)])

    def test_probe_rejects_invalid_volume_wrong_symbol_and_stop(self):
        stop = Event()
        native = Mock()
        client = adapter.EltdxClient(native, "test", stop=stop)
        page = SimpleNamespace(full_code="sh600000", start=0,
                               bars=[wire(dt.datetime(2026,12,9,15),amount=2)])
        native.bars.get.return_value = page
        self.assertFalse(client.history_ready())
        page.full_code = "sz000001"
        with self.assertRaises(ValueError):
            client.history_ready()
        stop.set()
        with self.assertRaises(InterruptedError):
            client.bars("600000")
        self.assertEqual(native.bars.get.call_count, 2)

    def test_stop_interrupts_inflight_minute_request(self):
        stop, entered, release = Event(), Event(), Event()
        native = Mock()
        def slow(*args, **kwargs):
            entered.set()
            release.wait(2)
        native.bars.get.side_effect = slow
        client = adapter.EltdxClient(native, "test", stop=stop)
        errors = []
        def run():
            try:
                client.bars("600000")
            except InterruptedError as error:
                errors.append(error)
        t = Thread(target=run)
        t.start()
        try:
            self.assertTrue(entered.wait(1))
            stop.set()
            t.join(.6)
            self.assertFalse(t.is_alive())
            self.assertEqual(len(errors), 1)
        finally:
            release.set()
            t.join(2)
            client.close()

    def test_minute_seals_works_with_native_bars(self):
        slots = [*range(571,691),*range(781,901)]
        rows = [wire(dt.datetime.combine(DAY, dt.time(slot//60,slot%60),SHANGHAI),
                     low=9.95 if slot==800 else 10., amount=12100) for slot in slots]
        # Large odd-lot rounding may invalidate turnover but not the observed seal prices.
        native=Mock()
        native.bars.get.return_value=SimpleNamespace(full_code="sh600000",start=0,bars=rows)
        client=adapter.EltdxClient(native, "test")
        stock=dict(code="600000", symbol="sh600000",upper=10.,firstSeal=None,openTimes=None)
        with (patch.dict(os.environ,MARKET_LADDER_TDX_ENGINE="eltdx"),
              patch.object(selector,"native_history",return_value=client)):
            self.assertEqual(selector.fill_seals({"sh600000":stock},[{"symbols":["sh600000"]}],
                             DAY.isoformat(), None, None), (1,0))
        self.assertEqual((stock["firstSeal"],stock["openTimes"]),("09:31",1))

    def test_missing_native_seals_only_retry_unresolved_symbols_on_legacy(self):
        stocks = {s: dict(code=s[2:],symbol=s,firstSeal=None,openTimes=None)
                  for s in ("sh600000", "sh688787")}
        primary, legacy = Mock(), Mock()
        with (patch.object(selector, "native_history", return_value=primary),
              patch.object(selector, "connect_tdx", return_value=(legacy, None)) as old,
              patch.object(selector, "minute_seals", side_effect=[("09:31", 0), OSError(), ("10:15", 2)]) as estimate):
            self.assertEqual(selector.fill_seals(stocks,[{"symbols":list(stocks)}],
                             DAY.isoformat(),"provider",None), (2,0))
        old.assert_called_once_with("provider",None,quotes_only=True)
        self.assertEqual([c.args[0] for c in estimate.call_args_list], [primary, primary, legacy])
        primary.close.assert_called_once()
        legacy.close.assert_called_once()

    def test_stock_directory_keeps_stocks_client_in_all_modes(self):
        for mode in ("legacy","eltdx","off"):
            client=Mock()
            client.stocks.side_effect=[{"code":["000001"]},{"code":["688787"]}]
            with (patch.dict(os.environ,MARKET_LADDER_TDX_ENGINE=mode),
                  patch.object(universe,"connect_tdx",return_value=(client,None)) as get):
                self.assertEqual(universe.tdx_symbols("cache",None),{"sz000001","sh688787"})
            get.assert_called_once_with("cache",None,quotes_only=True)
            client.close.assert_called_once()

    def test_history_unavailable_reaches_old_source_only_when_requested(self):
        for mode in ("off","legacy","eltdx"):
            with (patch.dict(os.environ,MARKET_LADDER_TDX_ENGINE=mode),
                  patch.object(adapter,"connect",side_effect=OSError),
                  patch.object(live,"local_tdx",return_value=(None,[])) as old):
                self.assertIsNone(live.connect_best("cache",None,history=True))
                self.assertEqual(adapter.connect.called,mode=="eltdx")
                old.assert_called_once()
