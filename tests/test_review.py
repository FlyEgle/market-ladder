import datetime as dt
import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from market_ladder.review import collector as dashboard
from market_ladder.review import universe as master
from market_ladder.watch import selector as observation
from market_ladder.review import lhb as research
from market_ladder.review import details as stock_details
from market_ladder.core.db import open_database
from market_ladder.review.lhb import seat_key


DAY = dt.date(2026, 12, 2)
STAMP = DAY.isoformat()


class Clock(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 2, 15, 20, tzinfo=tz)



class CloseTests(unittest.TestCase):
    def collect(self, count, *, source="tdx", official=False, candidate_count=20, extra_quotes=None, annotations=None):
        with TemporaryDirectory() as directory, ExitStack() as mocks:
            path = Path(directory) / "market.sqlite3"
            provider = path.parent / "provider"
            provider.mkdir()
            symbols = [f"sh{600000+index}" for index in range(candidate_count)]
            symbols.extend(extra_quotes or {})
            (provider / f"bao-master-{DAY}.json").write_text(json.dumps([
                {"code":f"sh.{symbol[2:]}", "status":"1", "type":"1", "ipoDate":"2000-01-01",
                 "outDate":"", "code_name":symbol} for symbol in symbols]))
            fake_bao = Mock()
            fake_bao.query_trade_dates.return_value = [
                {"calendar_date":(DAY-dt.timedelta(days=n)).isoformat(), "is_trading_day":"1"} for n in range(30,-1,-1)]
            quote = {"stamp":"20261202150100", "lots":D(5), "close":D(11), "high":D(11), "open":D(10),
                     "low":D(10), "previous":D(10), "upper":D(11), "amount":D(10000)}
            quotes = {symbol:dict(quote,name=symbol) for symbol in symbols}
            for symbol, fields in (extra_quotes or {}).items():
                quotes[symbol].update(fields)
            conflicts = set(symbols[:count])
            compare = {s:(D("10.99") if s in conflicts and source=="tdx" else q["close"],q["previous"]) for s,q in quotes.items()}
            close_result, concept_result = Mock(), Mock()
            close_result.result.return_value = compare
            concept_result.result.return_value = (None, "样本概念")
            executor = Mock()
            executor.submit.side_effect = [concept_result, close_result]

            def daily(_, symbol, *_dates):
                if official or source == "bao":
                    return {STAMP: {"close":"10.99" if symbol in conflicts else "11", "preclose":"10",
                                    "isST":"0","tradestatus":"1","amount":"10000","open":"10","high":"11","low":"10"}}
                return {}

            for attr, value in {
                "api_rows": lambda rows: rows, "bao_connection": lambda: fake_bao, "close_snapshot":lambda *_: quotes,
                "full_industries": lambda *_: {}, "current_annotations":lambda *_:annotations or {}, "prior_concepts":lambda *_:(None,None),
                "day_history": daily, "enrich_review":lambda _, result,*rest: result,
                "verified_master": lambda _,root,day,*rest,**options:
                    (master.metadata(json.loads((root/f"bao-master-{day}.json").read_text())),None),
            }.items():
                mocks.enter_context(patch.object(dashboard,attr,side_effect=value))
            mocks.enter_context(patch.object(dashboard.dt, "datetime", Clock))
            mocks.enter_context(patch.object(dashboard.concurrent.futures, "ThreadPoolExecutor", return_value=executor))
            args = SimpleNamespace(day=DAY, db=path, tdx=None, block_file=None, quote_folder=None,
                                   reference_pool=None, previous_pool=None, verify_close=official)
            with closing(open_database(path)) as db:
                result = dashboard.collect(args, db, set())
            return result, close_result

    def test_star_closing_bid_lots_fallback_and_reported_fund_precedence(self):
        price = D("111.52")
        quote = dict(previous=D("92.93"), close=price, high=price, upper=price, bid=price, bidLots=D(7535))
        for reference, bid, expected in (({}, price, 84_030_320), ({"p":111520, "fund":4_026_318}, price, 4_026_318),
                                         ({"p":111520, "fund":0}, price, 0), ({}, price-D(".01"), None)):
            with self.subTest(reference=reference, bid=bid):
                result, _ = self.collect(0, candidate_count=0, extra_quotes={"sh688787":{**quote, "bid":bid}},
                                         annotations={"688787":reference})
                self.assertEqual(result["stocks"][0]["sealAmount"], expected)

    def test_one_disagreement_downgrades_stock_not_initial_market(self):
        for source in ("tdx","bao"):
            with self.subTest(source=source):
                result, future = self.collect(1,source=source)
                self.assertTrue(result["provisional"])
                self.assertEqual(len(result["stocks"]),19)
                self.assertEqual(result["pendingClose"][0]["symbol"],"sh600000")
                self.assertNotIn("sh600000",result["observationQuotes"])
                self.assertTrue(any("600000" in item["label"] for item in result["issues"]))
                if source=="tdx":
                    future.result.assert_called_once_with(timeout=12)
                    self.assertEqual(result["coverage"]["tdxVerified"],19)

    def test_strict_ratio_absolute_threshold_and_official(self):
        self.assertFalse(dashboard.close_disagreements_exceeded(4,80))
        self.assertTrue(dashboard.close_disagreements_exceeded(4,79))
        self.assertTrue(dashboard.close_disagreements_exceeded(5,300))
        for count,total,official in ((2,20,False),(5,101,False),(1,20,True)):
            with self.subTest(count=count,total=total,official=official), self.assertRaises(dashboard.ArchiveDeferred):
                self.collect(count,candidate_count=total,official=official)

    def test_master_repairs_missing_growth_board_and_refuses_incomplete_quotes(self):
        def row(symbol):
            return {"code":symbol[:2]+"."+symbol[2:],"type":"1","status":"1","ipoDate":"2019-01-01","outDate":""}
        prior = DAY-dt.timedelta(days=1)
        symbols = ("sh600000","sz000001","sz301212","sh688001")
        incomplete = [row(symbol) for symbol in symbols if not symbol.startswith("sz30")]
        with TemporaryDirectory() as folder:
            provider=Path(folder)
            (provider/f"bao-master-{prior}.json").write_text(json.dumps([row(symbol) for symbol in symbols]))
            cached=provider/f"bao-master-{DAY}.json"
            cached.write_text(json.dumps(incomplete))
            bs=Mock()
            bs.query_stock_basic.return_value=incomplete
            bs.query_all_stock.return_value=[{"code":row(s)["code"]} for s in symbols]
            with patch.object(master,"api_rows",side_effect=lambda rows:rows):
                rebuilt,note=master.verified_master(bs,provider,DAY,symbols,None,historical=True)
            self.assertEqual(master.active(rebuilt,DAY),set(symbols))
            self.assertIn("补核 1 只",note)
            self.assertEqual(master.quote_gaps(symbols,set(symbols)-{"sz301212"},.95),["创业板 0/1"])
            cached.write_text(json.dumps(incomplete))
            bs.query_all_stock.return_value=incomplete
            with patch.object(master,"api_rows",side_effect=lambda rows:rows), self.assertRaises(master.UniverseIncomplete):
                master.verified_master(bs,provider,DAY,symbols,None,historical=True)
            self.assertEqual(json.loads(cached.read_text()),incomplete)


class DisclosureTests(unittest.TestCase):
    def test_real_alias_styles_only_explicit_positive_earns_bonus(self):
        positive = "中国银河证券股份有限公司大连黄河路证券营业部"
        negative = "财通证券股份有限公司杭州上塘路证券营业部"
        retail = "东方财富证券股份有限公司拉萨东环路第二证券营业部"
        def seat(name, net, reason="日涨幅"):
            return {"trade_date":STAMP,"operate_name":name,"reason":reason,"a_net_amount":net}
        for name,tone,bonus in ((positive,"positive",2.5),(negative,"negative",0),(retail,"retail",0)):
            with self.subTest(name=name):
                entry = research.evaluate_seats([seat(name,5)],STAMP)
                self.assertEqual(entry["signals"][0]["style"],tone)
                self.assertEqual(observation.seat_bonus({"lhb":entry}),bonus)
                self.assertEqual(research.evaluate_seats([seat(name,-5)],STAMP)["signals"],[])
                self.assertEqual(research.evaluate_seats([seat(name,5,"连续三日累计")],STAMP)["signals"],[])
        self.assertEqual(observation.seat_bonus({"lhb":{"tags":["活跃席位净买 · 杭州上塘路"]}}),0)
        mixed = research.evaluate_seats([seat(negative,50),seat("机构专用",30_000_001)],STAMP)
        self.assertEqual(observation.seat_bonus({"lhb":mixed}),2.5)
        self.assertEqual(observation.seat_bonus({"lhb":research.evaluate_seats([seat("机构专用",30_000_000)],STAMP)}),0)
        key = seat_key(positive)
        self.assertEqual(observation.seat_bonus({"lhb":research.evaluate_seats([seat(positive,5)],STAMP,
                         {key:{("试验","positive"),("试验","negative")}})}),0)


    def test_provider_context_serializes_global_patch_and_restores_adapter(self):
        from adata.sentiment import alist
        original = alist.requests
        adapters = []
        entered = threading.Event()
        def daily(*_):
            adapter = alist.requests
            adapters.append(adapter)
            entered.set()
            time.sleep(.035)
            self.assertIs(alist.requests,adapter)
            return SimpleNamespace(to_dict=lambda _: [])
        with patch.object(alist.AList,"list_a_list_daily",side_effect=daily):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(research.leaderboard,DAY,[])
                self.assertTrue(entered.wait(1))
                second = pool.submit(research.leaderboard,DAY,[])
                for result in (first,second):
                    self.assertEqual(result.result(timeout=3)[0],{})
        self.assertEqual(len(adapters),2)
        self.assertIsNot(adapters[0],adapters[1])
        self.assertIs(alist.requests,original)


    def test_risk_provider_context_isolated_across_calls(self):
        from adata.sentiment import mine_clearance
        original=mine_clearance.requests
        adapters=[]
        entered=threading.Event()
        def lookup(_):
            adapter=mine_clearance.requests
            adapters.append(adapter)
            entered.set()
            time.sleep(.035)
            self.assertIs(mine_clearance.requests,adapter)
            return []
        def call():
            with closing(open_database(Path(":memory:"))) as db:
                db.execute("INSERT INTO detail VALUES(?,?,?)",(STAMP,"sh600000",'{"announcements":[]}'))
                return research.risks(db,DAY,[{"symbol":"sh600000","code":"600000"}])
        with (patch.object(research.dt,"datetime",Clock),
              patch.object(mine_clearance.MineClearance,"mine_clearance_tdx",side_effect=lookup)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first=pool.submit(call)
                self.assertTrue(entered.wait(1))
                second=pool.submit(call)
                for item in (first,second):
                    self.assertTrue(item.result(timeout=3)["sh600000"]["checked"])
        self.assertIsNot(adapters[0],adapters[1])
        self.assertIs(mine_clearance.requests,original)


    def test_new_capacity_chart_retries_current_stock_after_socket_reconnect(self):
        stock={"symbol":"sz300369","code":"300369","name":"样本"}
        session={"date":STAMP,"stocks":[],"seatBoard":[stock],"capacity":[stock]}
        first,second=Mock(),Mock()
        with closing(open_database(Path(":memory:"))) as db:
            with (patch.object(stock_details,"bao_connection",side_effect=[first,second]),
                  patch.object(stock_details,"financial_data",side_effect=[RuntimeError("test"),{"day":[[STAMP]],"movingAverages":{}}]) as daily,
                  patch.object(stock_details,"web_details",return_value=(stock["symbol"],{"intraday":[["0931"]]}))):
                stock_details.extend_details(db,session)
            self.assertEqual([call.args[0] for call in daily.call_args_list],[first,second])
            detail=json.loads(db.execute("SELECT payload FROM detail").fetchone()[0])
            self.assertEqual(detail["day"],[[STAMP]])
            self.assertEqual(detail["intraday"],[["0931"]])
