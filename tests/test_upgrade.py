import datetime as dt
import json
import subprocess
import threading
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, closing
from decimal import Decimal as D
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import dashboard
import market_data
import observation
import research
import sprite
import sprite_feeds
import stock_details
from db_config import connect_sqlite
from dragon import RESEAL, SWEEP, classify_auction
from market_data import SHANGHAI
from seat_registry import seat_key
from sprite_alerts import AlertWorker
from sprite_signals import Bar, Snapshot, Tape
from sprite_store import open_store, queue_alerts, write_bars
from workbench import ChartCache


DAY = dt.date(2026, 12, 2)
STAMP = DAY.isoformat()
NEXT = "2026-12-03"


class Clock(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 2, 15, 20, tzinfo=tz)


class CloseTests(unittest.TestCase):
    def collect(self, count, *, source="tdx", official=False, candidate_count=20):
        with TemporaryDirectory() as directory, ExitStack() as mocks:
            path = Path(directory) / "market.sqlite3"
            provider = path.parent / "provider"
            provider.mkdir()
            symbols = [f"sh{600000+index}" for index in range(candidate_count)]
            (provider / f"bao-master-{DAY}.json").write_text(json.dumps([
                {"code":f"sh.{symbol[2:]}", "status":"1", "type":"1", "ipoDate":"2000-01-01",
                 "outDate":"", "code_name":symbol} for symbol in symbols]))
            fake_bao = Mock()
            fake_bao.query_trade_dates.return_value = [
                {"calendar_date":(DAY-dt.timedelta(days=n)).isoformat(), "is_trading_day":"1"} for n in range(30,-1,-1)]
            quote = {"stamp":"20261202150100", "lots":D(5), "close":D(11), "high":D(11), "open":D(10),
                     "low":D(10), "previous":D(10), "upper":D(11), "amount":D(10000)}
            quotes = {symbol:dict(quote,name=symbol) for symbol in symbols}
            conflicts = set(symbols[:count])
            compare = {symbol:(D("10.99") if symbol in conflicts and source=="tdx" else D(11),D(10)) for symbol in symbols}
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
                "full_industries": lambda *_: {}, "current_annotations":lambda *_:{}, "prior_concepts":lambda *_:(None,None),
                "day_history": daily, "enrich_review":lambda _, result,*rest: result,
            }.items():
                mocks.enter_context(patch.object(dashboard,attr,side_effect=value))
            mocks.enter_context(patch.object(dashboard.dt, "datetime", Clock))
            mocks.enter_context(patch.object(dashboard.concurrent.futures, "ThreadPoolExecutor", return_value=executor))
            args = SimpleNamespace(day=DAY, db=path, tdx=None, block_file=None, quote_folder=None,
                                   reference_pool=None, previous_pool=None, verify_close=official)
            with closing(dashboard.archive(path)) as db:
                result = dashboard.collect(args, db, set())
            return result, close_result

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


class StrategyTests(unittest.TestCase):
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

    def test_direct_seal_fractional_poll_gaps(self):
        stamp = dt.datetime(2026,12,2,10,0,tzinfo=SHANGHAI).timestamp()
        for seconds,expected in ((3.05,True),(6,True),(6.01,False)):
            with self.subTest(seconds=seconds):
                tape = Tape([{"symbol":"sh600000"}],{})
                tape.ingest(Snapshot("sh600000",stamp,10.8,100e6,10e6,11,"test",10,10.8))
                _, events = tape.ingest(Snapshot("sh600000",stamp+seconds,11,104e6,10.35e6,11,"test",10,11))
                self.assertEqual(any(row["kind"] == SWEEP for row in events),expected)

    def test_sparse_seal_keeps_close_requirement(self):
        slots = [f"{n//60:02}:{n%60:02}" for n in [*range(571,691),*range(781,901)]]
        def check(missing, last=11):
            ticks = [SimpleNamespace(datetime=f"{STAMP} {slot}:00",close=10.8 if i<10 else last if slot=="15:00" else 11,
                                     low=10.8 if i<11 else 10.9 if i==13 else 11)
                     for i,slot in enumerate(slots) if slot not in missing]
            mock = Mock()
            mock.bars.return_value = SimpleNamespace(columns=("datetime","close","low"),itertuples=lambda: iter(ticks))
            return observation.minute_seals(mock,{"code":"000001","upper":11},STAMP)
        self.assertEqual(check({"14:58","14:59"}),("09:41",1))
        self.assertIsNotNone(check(set(slots[14:24])))
        self.assertIsNone(check(set(slots[14:25])))
        self.assertIsNone(check({"15:00"}))
        self.assertIsNone(check(set(),last=10.99))

    def test_auction_limits_by_board_and_highest_tick_boundaries(self):
        def tone(symbol, gap):
            q = {"stamp":"20261202092510","name":"样本","previous":100,"close":100+gap,"amount":10_000_000}
            return classify_auction([{"symbol":symbol,"code":symbol[2:],"name":"样本","amount":100_000_000,
                                      "streak":1}],{symbol:q},"20261202")[0]
        for symbol,top,low,hard in (("sh600000",7,-3,-7),("sz300001",12,-5,-10),("sh688001",12,-5,-10)):
            with self.subTest(symbol=symbol):
                self.assertEqual(tone(symbol,top)["tone"],"positive")
                self.assertEqual(tone(symbol,top+.01)["tone"],"neutral")
                self.assertEqual(tone(symbol,low+.01)["tone"],"neutral")
                self.assertIn("低开风险",tone(symbol,low)["label"])
                self.assertIn("核按钮风险",tone(symbol,hard)["label"])

    def test_lunch_half_open_primary_is_replaced_without_closing_healthy(self):
        good, bad, fresh = Mock(), Mock(), Mock()
        good.quotes.return_value = SimpleNamespace(empty=False,to_dict=lambda _: [
            {"last_close":10,"servertime":"11:30:00","vol":0}])
        bad.quotes.side_effect = TimeoutError
        with patch.object(sprite_feeds,"connect_best",return_value=fresh) as connect:
            self.assertIs(sprite_feeds.restore_primary("provider",None,good),good)
            good.close.assert_not_called()
            self.assertIs(sprite_feeds.restore_primary("provider",None,bad),fresh)
            bad.close.assert_called_once()
            connect.assert_called_once_with("provider",None)

    def test_monitor_runs_lunch_probe_with_existing_connection(self):
        minute = dt.datetime(2026,12,2,12,58,tzinfo=SHANGHAI)
        elapsed = [0]
        class LunchClock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return minute + dt.timedelta(seconds=elapsed[0])
        class InlineThread:
            def __init__(self, target, args=(), **_):
                self.target,self.args=target,args
            def start(self):
                self.target(*self.args)
            def is_alive(self):
                return False
        old, restored = Mock(), Mock()
        feed=Mock(tdx=old,round_trip=None)
        pool={"sourceDate":"2026-12-01","sectors":[],"issues":[],"stocks":[
            {"symbol":"sh600000","code":"600000","name":"样本","close":10,"tags":[]}]}
        args=SimpleNamespace(day=DAY,db=Path("archive.sqlite3"),source="auto",tdx=None,seconds=4,output=None,send=False)
        with closing(open_store(":memory:")) as db:
            db.execute("INSERT INTO sprite_sessions VALUES(?)",(STAMP,))
            with (patch.object(sprite,"QuotesFeed",return_value=feed),patch.object(sprite,"warm_references"),
                  patch.object(sprite,"restore_primary",return_value=restored) as probe,patch.object(sprite,"AlertWorker"),
                  patch.object(sprite,"Thread",InlineThread),patch.object(sprite.dt,"datetime",LunchClock),
                  patch.object(sprite.time,"monotonic",side_effect=lambda:elapsed[0]),
                  patch.object(sprite.time,"sleep",side_effect=lambda delay:elapsed.__setitem__(0,elapsed[0]+delay))):
                sprite.run(db,args,pool,view=[{}])
        self.assertIs(probe.call_args.args[-1],old)
        self.assertIs(feed.tdx,restored)

    def test_mootdx_constructor_serializes_shared_configuration(self):
        using=[]
        def factory(**kwargs):
            using.append(kwargs["server"])
            started_depth=len(using)
            time.sleep(.025)
            self.assertEqual(len(using),started_depth)
            return kwargs["server"]
        quotes=SimpleNamespace(factory=factory)
        servers=[("first",7709),("second",7709)]
        with ThreadPoolExecutor(max_workers=2) as workers:
            result=list(workers.map(lambda server:market_data.open_tdx_client(quotes,server,2),servers))
        self.assertEqual(result,servers)


class RuntimeTests(unittest.TestCase):
    def test_warm_only_recomputes_after_own_minute_writes(self):
        args = SimpleNamespace(db="archive",day=DAY)
        for changed in (0,1):
            updates, stopped = Queue(), threading.Event()
            cached = ({"b":({1:3},{})},{"a":0,"b":12})
            ready = ({"a":({1:4},{})},{"a":12})
            with (patch.object(sprite,"open_store",return_value=Mock()),
                  patch.object(sprite,"references",side_effect=[cached,ready]) as load,
                  patch.object(sprite,"prepare",return_value=changed) as prepare):
                sprite.warm_references(args,["a","b"],updates,stopped)
            self.assertEqual(updates.get_nowait(),cached)
            self.assertEqual(updates.qsize(),changed)
            self.assertEqual(load.call_count,1+changed)
            self.assertEqual(prepare.call_args.args[-1],["a"])
            if changed:
                self.assertEqual(updates.get_nowait(),ready)

    def test_sqlite_settings_old_schema_and_real_only_upsert(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "market.sqlite3"
            with closing(connect_sqlite(path)) as db:
                db.execute("CREATE TABLE sprite_alert_jobs(id INTEGER PRIMARY KEY, day TEXT, stamp REAL, payload TEXT)")
            for factory in (connect_sqlite, dashboard.archive,open_store):
                with closing(factory(path)) as db:
                    self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone(),(15000,))
                    self.assertEqual(db.execute("PRAGMA synchronous").fetchone(),(1,))
            with closing(open_store(path)) as db:
                self.assertIn("priority",[row[1] for row in db.execute("PRAGMA table_info(sprite_alert_jobs)")])
                bar=Bar(600,10,11,10,11,4000,None,"腾讯分时")
                self.assertEqual(write_bars(db,"sh600000",1,[(STAMP,bar)]),1)
                self.assertEqual(write_bars(db,"sh600000",1,[(STAMP,bar)]),0)
                improved=Bar(600,10,11,10,11,4000,None,"通达信1分K")
                self.assertEqual(write_bars(db,"sh600000",1,[(STAMP,improved)]),1)
                self.assertEqual(write_bars(db,"sh600000",1,[(STAMP,bar)]),0)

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
            with closing(dashboard.archive(Path(":memory:"))) as db:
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

    def test_cache_bound_expiry_recovers_empty_and_avoids_queued_flood(self):
        cache = ChartCache(2,10)
        def submit(code,_):
            future=Future()
            if code != "pending":
                future.set_result([] if code=="empty" else [code])
            return future
        key=("a",STAMP)
        first=cache.fetch(key,0,submit)
        self.assertIs(cache.fetch(key,9,submit),first)
        self.assertIsNot(cache.fetch(key,10,submit),first)
        cache.fetch(("b",STAMP),11,submit)
        cache.fetch(("c",STAMP),12,submit)
        self.assertEqual(len(cache.entries),2)
        old=cache.fetch(("empty",NEXT),13,submit)
        self.assertIsNot(cache.fetch(("empty",NEXT),13.1,submit),old)
        self.assertTrue(all(key[1]==NEXT for key in cache.entries))
        cache=ChartCache(1)
        running=cache.fetch(("pending",STAMP),0,submit)
        self.assertIsNone(cache.fetch(("blocked",STAMP),1,submit))
        self.assertIs(cache.fetch(("pending",STAMP),2,submit),running)

    def test_priority_card_bypasses_regular_aggregation(self):
        with closing(open_store(":memory:")) as db:
            worker = object.__new__(AlertWorker)
            worker.day = STAMP
            worker.stocks = {"sh600000":{"name":"试验","code":"600000"}}
            worker.channel = lambda: ("https://open.feishu.cn/open-apis/bot/v2/hook/test","")
            alert={"symbol":"sh600000","time":1000,"gain":1,"multiple":2,"amount":4e6,"price":11,"vwap":10,"source":"测试"}
            with patch("sprite_store.time.time",return_value=1000), db:
                queue_alerts(db,STAMP,[{**alert,"kind":"半路点火"},{**alert,"kind":SWEEP},{**alert,"kind":RESEAL}])
            worker.stage_cards(db,1000.49)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sprite_cards").fetchone()[0],0)
            worker.stage_cards(db,1000.5)
            self.assertEqual(db.execute("SELECT priority FROM sprite_card_delivery").fetchall(),[(1,)])
            self.assertEqual(db.execute("SELECT priority FROM sprite_alert_jobs").fetchall(),[(0,)])
            worker.stage_cards(db,1003)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sprite_cards").fetchone()[0],2)
            worker.post=Mock(return_value=("sent",0))
            worker.deliver_next(Mock(),db,1003)
            payload=worker.post.call_args.args[1]
            self.assertIn(SWEEP,json.dumps(payload,ensure_ascii=False))
            self.assertNotIn("半路点火",json.dumps(payload,ensure_ascii=False))

    def test_shell_opens_on_deferred_and_holiday_but_not_other_error(self):
        root=Path(dashboard.__file__).parent
        with TemporaryDirectory() as directory:
            folder=Path(directory)
            launcher=folder/"update.command"
            # The absolute curl binary is replaced only inside the isolated fixture.
            launcher.write_text((root/"更新看板.command").read_text().replace("/usr/bin/curl","fake-health"))
            python=folder/".venv/bin/python"
            python.parent.mkdir(parents=True)
            script = {python:"#!/bin/sh\nexit 99\n",folder/"caffeinate":'#!/bin/sh\nexit "$CLOSE_CODE"\n',
                      folder/"fake-health":'#!/bin/sh\nprintf \'{"version":10}\'\n',
                      folder/"open":'#!/bin/sh\nprintf "opened"\n'}
            for file,code in script.items():
                file.write_text(code)
                file.chmod(0o755)
            (folder/"requirements.txt").touch()
            (folder/".venv/.market-ladder-ready").touch()
            for code,marker in ((75,"仍在核验"),(76,"非交易日"),(12,None)):
                result=subprocess.run(["/bin/zsh",str(launcher)],capture_output=True,text=True,env={
                    "PATH":f"{folder}:/usr/bin:/bin","MARKET_LADDER_PYTHON":str(python),"CLOSE_CODE":str(code)})
                self.assertEqual(result.returncode,0 if marker else code)
                if marker:
                    self.assertIn(marker,result.stdout)
                    self.assertIn("opened",result.stdout)
                else:
                    self.assertNotIn("opened",result.stdout)

    def test_manual_watch_edits_persist_and_do_not_change_base(self):
        with TemporaryDirectory() as directory:
            path=Path(directory)/"market.sqlite3"
            first={"symbol":"sh600000","code":"600000","tags":[]}
            second={"symbol":"sz000001","code":"000001","tags":[]}
            baseline={"targetDate":NEXT,"sourceDate":STAMP,"stocks":[first,second],"issues":[],"sectors":[]}
            valid={"name":"测试","close":"11","upper":"12","previous":"10","amount":"30"}
            snapshot={"observationQuotes":{"sz300001":valid,"sz300002":valid},"risk":{"sz300002":{"excluded":True}}}
            with closing(dashboard.archive(path)) as db, db:
                db.execute("INSERT INTO session VALUES(?,?)",(STAMP,json.dumps(snapshot)))
                db.execute("INSERT INTO observation_pool VALUES(?,?,?)",(STAMP,NEXT,json.dumps(baseline)))
            with closing(dashboard.archive(path)) as db:
                self.assertEqual(observation.adjust_watch_pool(db,set(),NEXT,"000001","pin")["stocks"][0]["code"],"000001")
                self.assertEqual(observation.adjust_watch_pool(db,set(),NEXT,"000001","unpin")["stocks"][0]["code"],"600000")
                observation.adjust_watch_pool(db,set(),NEXT,"600000","remove")
                observation.adjust_watch_pool(db,set(),NEXT,"300001","add")
                with self.assertRaises(ValueError):
                    observation.adjust_watch_pool(db,set(),NEXT,"300002","add")
                with self.assertRaises(ValueError):
                    observation.adjust_watch_pool(db,{"300001"},NEXT,"300001","add")
            with closing(dashboard.archive(path)) as db:
                pool=observation.read_pool(db,set(),target=NEXT)
                self.assertEqual([item["code"] for item in pool["stocks"]],["300001","000001"])
                self.assertEqual(json.loads(db.execute("SELECT payload FROM observation_pool").fetchone()[0]),baseline)

    def test_manual_extension_preserves_40_automatic_names_and_loads_46_for_monitor(self):
        with TemporaryDirectory() as folder, closing(dashboard.archive(Path(folder)/"market.sqlite3")) as db:
            base = [{"symbol":f"sh{600000+i}","code":str(600000+i),"tags":[]} for i in range(40)]
            quotes = {f"sh{600000+i}":{"name":f"测试{i}","close":"10.50","previous":"10","upper":"11",
                                         "turnover":"3","amount":"200000000"} for i in range(40,47)}
            with db:
                db.execute("INSERT INTO session VALUES(?,?)",(STAMP,json.dumps({"observationQuotes":quotes})))
                db.execute("INSERT INTO observation_pool VALUES(?,?,?)",(STAMP,NEXT,json.dumps(
                           {"stocks":base,"sectors":[],"issues":[]})))
            for i in range(40,46):
                observation.adjust_watch_pool(db,set(),NEXT,str(600000+i),"add")
            with self.assertRaisesRegex(ValueError,"已满 46 只"):
                observation.adjust_watch_pool(db,set(),NEXT,"600046","add")
            with patch.object(sprite,"read_excluded_codes",return_value=set()):
                live = sprite.load_pool(db,dt.date.fromisoformat(NEXT))
            self.assertEqual(len(live["stocks"]),46)
            self.assertEqual(observation.read_pool(db,set(),target=NEXT,adjusted=False)["stocks"],base)

    def test_manual_extension_can_use_only_valid_current_quote_for_missing_archive_stock(self):
        with TemporaryDirectory() as folder, closing(dashboard.archive(Path(folder)/"market.sqlite3")) as db:
            day=dt.datetime.now(SHANGHAI).date().isoformat()
            with db:
                db.execute("INSERT INTO session VALUES(?,?)",("2026-12-01","{}"))
                db.execute("INSERT INTO observation_pool VALUES(?,?,?)",("2026-12-01",day,
                           json.dumps({"stocks":[],"sectors":[],"issues":[]})))
            current={"name":"测试","close":"10","previous":"10","upper":"11","stamp":day.replace("-","")+"102010"}
            with self.assertRaises(ValueError):
                observation.adjust_watch_pool(db,set(),day,"600001","add",live_quote={**current,"stamp":"20000101102010"})
            with self.assertRaises(ValueError):
                observation.adjust_watch_pool(db,set(),day,"600001","add",live_quote={**current,"name":"*ST测试"})
            result=observation.adjust_watch_pool(db,set(),day,"600001","add",live_quote=current)
            self.assertEqual(result["stocks"][0]["primaryRole"],"手动自选")

    def test_watch_reads_legacy_pool_dates_from_sql_columns(self):
        with closing(dashboard.archive(Path(":memory:"))) as db:
            with db:
                db.execute("INSERT INTO observation_pool VALUES(?,?,?)",(STAMP,NEXT,'{"stocks":[],"sectors":[],"issues":[]}'))
            pool=observation.read_pool(db,set(),target=NEXT)
            self.assertEqual((pool["sourceDate"],pool["targetDate"]),(STAMP,NEXT))

    def test_new_capacity_chart_retries_current_stock_after_socket_reconnect(self):
        stock={"symbol":"sz300369","code":"300369","name":"样本"}
        session={"date":STAMP,"stocks":[],"seatBoard":[stock],"capacity":[stock]}
        first,second=Mock(),Mock()
        with closing(dashboard.archive(Path(":memory:"))) as db:
            with (patch.object(stock_details,"bao_connection",side_effect=[first,second]),
                  patch.object(stock_details,"financial_data",side_effect=[RuntimeError("test"),{"day":[[STAMP]],"movingAverages":{}}]) as daily,
                  patch.object(stock_details,"web_details",return_value=(stock["symbol"],{"intraday":[["0931"]]}))):
                stock_details.extend_details(db,session)
            self.assertEqual([call.args[0] for call in daily.call_args_list],[first,second])
            detail=json.loads(db.execute("SELECT payload FROM detail").fetchone()[0])
            self.assertEqual(detail["day"],[[STAMP]])
            self.assertEqual(detail["intraday"],[["0931"]])


if __name__ == "__main__":
    unittest.main()
