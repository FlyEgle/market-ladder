import datetime as dt
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from market_ladder.feeds import market as market_data
from market_ladder.sprite import preparation, runner as sprite
from market_ladder.feeds import live as sprite_feeds
from market_ladder.sprite.resonance import RESEAL, SWEEP, classify_auction
from market_ladder.feeds.market import SHANGHAI
from market_ladder.sprite.alerts import AlertWorker
from market_ladder.core.models import Snapshot
from market_ladder.sprite.engine import Tape
from market_ladder.sprite.store import open_store, queue_alerts


DAY = dt.date(2026, 12, 2)
STAMP = DAY.isoformat()


class MonitoringTests(unittest.TestCase):
    def test_waking_next_trading_day_exits_before_sampling_old_pool(self):
        start = dt.datetime(2026, 12, 2, 10, tzinfo=SHANGHAI)
        clock = Mock()
        clock.now.side_effect = [start, start + dt.timedelta(days=1)]
        pool = {"sourceDate": "2026-12-01", "issues": [], "sectors": [], "stocks": []}
        args = SimpleNamespace(day=DAY, db=Path(":memory:"), source="tencent",
                               seconds=None, output=None, send=False)
        with closing(open_store(":memory:")) as db:
            db.execute("INSERT INTO sprite_sessions VALUES(?)", (STAMP,))
            with (patch.object(sprite.dt, "datetime", clock), patch.object(sprite, "AlertWorker") as worker,
                  patch.object(sprite, "QuotesFeed") as feed):
                self.assertIs(sprite.run(db, args, pool, view=[{}]), False)
                feed.return_value.poll.assert_not_called()
                feed.return_value.close.assert_called_once()
                worker.return_value.close.assert_called_once()

    def test_fast_poll_only_for_healthy_eltdx_and_anchors_use_seconds(self):
        healthy = {"active":"eltdx", "primaryStocks":42, "failures":0}
        self.assertEqual(sprite.poll_interval(healthy), 2)
        for diff in ({"active":"legacy"},{"active":"tencent"},{"failures":1},{"primaryStocks":0}):
            self.assertEqual(sprite.poll_interval({**healthy, **diff}),3)
        start = dt.datetime(2026,12,2,10,tzinfo=SHANGHAI).timestamp()
        tape = Tape([{"symbol":"sh600000"}],{})
        for secs in range(0,63,2):
            point = Snapshot("sh600000",start+secs,10,10e6+secs*100,1e6+secs*10,11,"通达信",10)
            tape.ingest(point)
        for span in (30,60):
            self.assertEqual(tape.anchor(point,span).timestamp,point.timestamp-span)
        self.assertEqual(tape.rolling(point)[0],6000)

    def test_direct_seal_fractional_poll_gaps(self):
        stamp = dt.datetime(2026,12,2,10,0,tzinfo=SHANGHAI).timestamp()
        for seconds,expected in ((3.05,True),(6,True),(6.01,False)):
            with self.subTest(seconds=seconds):
                tape = Tape([{"symbol":"sh600000"}],{})
                tape.ingest(Snapshot("sh600000",stamp,10.8,100e6,10e6,11,"test",10,10.8))
                _, events = tape.ingest(Snapshot("sh600000",stamp+seconds,11,104e6,10.35e6,11,"test",10,11))
                self.assertEqual(any(row["kind"] == SWEEP for row in events),expected)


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


    def test_live_resubscribe_preserves_active_history_and_queued_alerts(self):
        kept, removed, added = "sh600000", "sh600001", "sz300005"
        def stock(symbol):
            return {"symbol":symbol,"name":"样本","code":symbol[2:],"close":10,"tags":[]}
        stocks = {symbol:stock(symbol) for symbol in (kept, removed)}
        original = list(stocks.values())
        old = Mock()
        feed = sprite_feeds.QuotesFeed(original, client=old)
        feed.validate_at = feed.partial_at = 50
        feed.validated.add(kept)
        tape = Tape(original,{})
        tape.cooldowns[(kept, SWEEP)] = 123
        tape.ticks[kept].append("keep")
        tape.ticks[removed].append("remove")
        groups = [{"kind":"concept","key":"raw","codes":[kept,removed]}]
        sector_tape = sprite.SectorTape(groups)
        sector_tape.hits["raw"] = {kept:123,removed:124}
        worker = SimpleNamespace(stocks=dict(stocks))
        latest = {kept:"live",removed:"old"}
        pool = {"stocks":[stock(kept),{**stock(added),"primaryRole":"DS研判"}],
                "sectors":[{**groups[0],"codes":[kept,added]}]}
        with closing(feed):
            changed = sprite.replace_subscriptions(stocks,latest,pool,feed,tape,sector_tape,worker)
            self.assertEqual(changed,{added})
            self.assertEqual(feed.symbols,[kept,added])
            self.assertIs(feed.tdx,old)
            old.close.assert_not_called()
            self.assertEqual(feed.validated,{kept})
            self.assertEqual((feed.validate_at,feed.partial_at),(0,0))
        self.assertEqual(latest,{kept:"live"})
        self.assertEqual(list(tape.ticks[kept]),["keep"])
        self.assertNotIn(removed,tape.ticks)
        self.assertEqual(tape.cooldowns[(kept, SWEEP)],123)
        self.assertEqual(sector_tape.hits["raw"],{kept:123})
        self.assertIn(removed,worker.stocks)
        self.assertEqual(worker.stocks[added]["primaryRole"],"DS研判")
        self.assertLess(sprite.POOL_CHECK_SECONDS,15)

    def test_intraday_run_polls_new_subscription_within_six_seconds(self):
        started = dt.datetime(2026,12,2,10,0,tzinfo=SHANGHAI)
        elapsed = [0]
        class TradeClock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                if elapsed[0]>=9:
                    return started.replace(hour=15,minute=5)
                return started+dt.timedelta(seconds=elapsed[0])

        def stock(symbol):
            return {"symbol":symbol,"code":symbol[2:],"name":"样本","close":10,"tags":[]}
        base = {"sourceDate":"2026-12-01","sectors":[],"issues":[],"stocks":[stock("sh600000")]}
        added = {**base,"stocks":[*base["stocks"],stock("sz300005")]}
        args = SimpleNamespace(day=DAY,db=Path(self.enterContext(tempfile.TemporaryDirectory())) / "archive.sqlite3",source="tencent",tdx=None,seconds=None,output=None,send=False)
        feed = sprite_feeds.QuotesFeed(base["stocks"], source=args.source)
        polled = []

        warm_started = threading.Event()
        warm_finished = threading.Event()
        threads = []

        def warm(_args, _symbols, _updates, stopped):
            threads.append(threading.current_thread())
            warm_started.set()
            stopped.wait(3)
            # Simulate final SQLite work after the monitor signals cancellation.
            with closing(open_store(args.db)) as local:
                local.execute("SELECT count(*) FROM sprite_bars").fetchone()
            warm_finished.set()

        def poll():
            self.assertTrue(warm_started.wait(2))
            polled.append((elapsed[0],tuple(feed.symbols)))
            return []

        with closing(open_store(":memory:")) as db:
            db.execute("INSERT INTO sprite_sessions VALUES(?)",(STAMP,))
            with (patch.object(sprite,"QuotesFeed",return_value=feed),patch.object(feed,"poll",side_effect=poll),
                  patch.object(sprite,"warm_references",side_effect=warm),patch.object(sprite,"load_pool",return_value=added) as load,
                  patch.object(sprite,"archive_tencent"),patch.object(sprite,"AlertWorker",return_value=Mock(stocks={})),
                  patch.object(sprite.dt,"datetime",TradeClock),
                  patch.object(sprite.time,"monotonic",side_effect=lambda:elapsed[0]),
                  patch.object(sprite.time,"sleep",side_effect=lambda delay:elapsed.__setitem__(0,elapsed[0]+delay))):
                sprite.run(db,args,base,view=[{}])
                self.assertTrue(warm_finished.is_set())
                self.assertFalse(any(worker.is_alive() for worker in threads))
        load.assert_called_once()
        self.assertEqual(polled,[(0,("sh600000",)),(3,("sh600000",)),(6,("sh600000","sz300005"))])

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
        args=SimpleNamespace(day=DAY,db=Path(self.enterContext(tempfile.TemporaryDirectory())) / "archive.sqlite3",source="auto",tdx=None,seconds=4,output=None,send=False)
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


    def test_warm_only_recomputes_after_own_minute_writes(self):
        args = SimpleNamespace(db="archive",day=DAY)
        for changed in (0,1):
            updates, stopped = Queue(), threading.Event()
            cached = ({"b":({1:3},{})},{"a":{"fullDays":0,"source":None},"b":{"fullDays":12,"source":"1分钟基准"}})
            ready = ({"a":({1:4},{})},{"a":12})
            with (patch.object(preparation,"open_store",return_value=open_store(":memory:")),
                  patch.object(preparation,"references",side_effect=[cached,ready]) as load,
                  patch.object(preparation,"prepare",return_value=changed) as prepare):
                preparation.warm_references(args,["a","b"],updates,stopped)
            self.assertEqual(updates.get_nowait(),cached)
            self.assertEqual(updates.qsize(),changed)
            self.assertEqual(load.call_count,1+changed)
            self.assertEqual(prepare.call_args.args[-1],["a"])
            if changed:
                self.assertEqual(updates.get_nowait(),ready)


    def test_priority_card_bypasses_regular_aggregation(self):
        with closing(open_store(":memory:")) as db:
            worker = object.__new__(AlertWorker)
            worker.day = STAMP
            worker.stocks = {"sh600000":{"name":"试验","code":"600000"}}
            worker.channel = lambda: ("https://open.feishu.cn/open-apis/bot/v2/hook/test","")
            alert={"symbol":"sh600000","time":1000,"gain":1,"multiple":2,"amount":4e6,"price":11,"vwap":10,"source":"测试"}
            with patch("market_ladder.sprite.store.time.time",return_value=1000), db:
                queue_alerts(db,STAMP,[{**alert,"kind":"半路点火"},{**alert,"kind":SWEEP},{**alert,"kind":RESEAL},{**alert,"kind":"5分钟持续放量"}])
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
            self.assertIn("半路点火",json.dumps(payload,ensure_ascii=False))
            self.assertNotIn("5分钟持续放量",json.dumps(payload,ensure_ascii=False))
