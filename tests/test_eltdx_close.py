import os
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

from market_ladder.feeds import eltdx_adapter as adapter, live
from test_eltdx_adapter import snapshot, wire


class CloseTransport(unittest.TestCase):
    def test_market_code_clock_cash_and_positive_prices_are_checked_per_batch(self):
        codes = sorted(f"sh{600000+i}" for i in range(82))
        native = Mock()
        def pull(batch, *, on_missing):
            self.assertEqual(on_missing, "skip")
            records = [snapshot(s,price=10.27,pre_close_price=10.,time_raw=15299174) for s in batch]
            if batch[0] == codes[0]:
                records[1].time_raw = wire(145959,10.27)
                records[2].amount = 0
                records[3].last_price = 0
                records[4].time_raw = 15299175
                records.extend([records[5],snapshot(codes[-1],price=11.,time_raw=wire(150003,11.))])
            return records
        native.quotes.get_snapshots.side_effect=pull
        client=adapter.EltdxClient(native,"isolated")
        with (patch.dict(os.environ,MARKET_LADDER_TDX_ENGINE="eltdx"),
              patch.object(adapter,"connect",return_value=client), patch.object(live,"connect_best") as old):
            result=live.tdx_close_quotes("provider",None,set(codes))
        self.assertEqual(set(result),set(codes)-set(codes[1:6]))
        self.assertEqual(set(result.values()),{(Decimal("10.27"),Decimal("10"))})
        self.assertEqual([len(call.args[0]) for call in native.quotes.get_snapshots.call_args_list],[80,2])
        old.assert_not_called()
        native.close.assert_called_once()

    def test_native_error_and_off_legacy_keep_old_close_route(self):
        old=Mock()
        old.quotes.return_value.to_dict.return_value=[
            {"market":1,"code":"600000","servertime":"15:00:00","price":11,"last_close":10,"amount":5}]
        for mode in ("legacy","off","eltdx"):
            with (self.subTest(mode=mode), patch.dict(os.environ,MARKET_LADDER_TDX_ENGINE=mode),
                  patch.object(adapter,"connect",side_effect=OSError) as native,
                  patch.object(live,"connect_best",return_value=old)):
                self.assertEqual(live.tdx_close_quotes("provider",None,{"sh600000"}),
                                 {"sh600000":(Decimal(11),Decimal(10))})
                self.assertEqual(native.called,mode=="eltdx")
        with (patch.dict(os.environ,MARKET_LADDER_TDX_ENGINE="eltdx"),
              patch.object(adapter,"connect",return_value=None),patch.object(live,"connect_best",side_effect=OSError)):
            self.assertEqual(live.tdx_close_quotes("provider",None,{"sh600000"}),{})
