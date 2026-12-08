import datetime as dt
import tempfile
import unittest
from pathlib import Path
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from market_ladder.core.models import Bar
from market_ladder.sprite import preparation
from market_ladder.sprite.resonance import SectorTape, RESONANCE
from market_ladder.sprite.store import LIVE_SLOTS, open_store, references, write_bars
from market_ladder.workbench.series import series


class MinuteReferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "archive.sqlite3"
        self.db = open_store(self.path)
        self.addCleanup(self.db.close)
        self.day = dt.date(2026,12,4)
        self.days = sorted((self.day-dt.timedelta(days=n)).isoformat() for n in range(1,21))
        with self.db:
            self.db.executemany("INSERT INTO sprite_sessions VALUES(?)", ((day,) for day in self.days))
        self.args = SimpleNamespace(day=self.day,db=self.path,source="auto",tdx=None,five=False,replay_history=False)

    @staticmethod
    def bar(slot, amount, source="BaoStock 5分K"):
        return Bar(slot,10,10,10,10,amount,amount/10,source)

    def test_tdx_down_triggers_twenty_prior_sessions_without_five_flag(self):
        symbol = "sz000858"
        native = "sh600000"
        with self.db:
            write_bars(self.db,native,1,((day,self.bar(slot,10,"通达信1分K"))
                       for day in self.days[-12:] for slot in LIVE_SLOTS))
        rows = [(day,self.bar(600,500)) for day in self.days]
        with (patch.object(preparation,"connect_best",side_effect=OSError()),
              patch.object(preparation,"archive_tencent",return_value=0),
              patch.object(preparation,"bao_connection",return_value=Mock()),
              patch.object(preparation,"archive_calendar"),
              patch.object(preparation,"bao_history",return_value=rows) as fetch):
            self.assertEqual(preparation.prepare(self.db,self.args,[symbol,native]),20)
        self.assertEqual(fetch.call_args.args[1:],(symbol,self.days[0],self.days[-1]))
        ref, counts = references(self.db,[symbol,native],self.day.isoformat())
        self.assertEqual(counts[symbol],{"fullDays":0,"source":"5分钟折算基准"})
        self.assertEqual(counts[native],{"fullDays":12,"source":"1分钟基准"})
        self.assertEqual(ref[symbol],(dict.fromkeys(range(596,601),100),{600:500}))
        chart = series(self.db,self.day.isoformat(),symbol,[])
        self.assertEqual(dict(chart["median"]),ref[symbol][0])
        self.assertEqual(chart["baselineSource"],counts[symbol]["source"])
        self.assertFalse(chart["minute"])

    def test_samples_do_not_cross_today_or_lunch_and_native_minute_wins(self):
        symbol = "sh600809"
        with self.db:
            write_bars(self.db,symbol,5,((day,self.bar(slot,500)) for day in self.days[-11:]
                       for slot in (690,780,785)))
            write_bars(self.db,symbol,5,[(self.day.isoformat(),self.bar(785,500))])
            write_bars(self.db,symbol,1,[(day,self.bar(782,90,"通达信1分K")) for day in self.days[-12:]])
        reference = lambda: references(self.db,[symbol],self.day.isoformat())[0][symbol]
        self.assertEqual(reference(),({782:90},{}))
        with self.db:
            write_bars(self.db,symbol,5,[(self.days[-12],self.bar(slot,500)) for slot in (690,780,785)])
        minutes, windows = reference()
        self.assertEqual((minutes[781],minutes[782],minutes[785],windows[785]),(100,90,100,500))
        self.assertFalse(set(range(691,781)).intersection(minutes))

    def test_empty_attempt_is_remembered_across_worker_restarts_and_next_day_retries(self):
        updates = Queue()
        with patch.object(preparation,"prepare",return_value=0) as fetch:
            preparation.warm_references(self.args,["a","b"],updates,Event())
            preparation.warm_references(self.args,["b","a","c","c"],updates,Event())
            preparation.warm_references(self.args,["a","c"],updates,Event())
            self.args.day += dt.timedelta(days=1)
            preparation.warm_references(self.args,["a"],updates,Event())
        self.assertEqual([c.args[2] for c in fetch.call_args_list],[["a","b"],["c"],["a"]])

    def test_sector_event_does_not_inherit_a_stock_stage(self):
        tape = SectorTape([{"key":"c","kind":"concept","codes":["a","b"],"name":"板块"}])
        event = {"symbol":"a","kind":"分歧转一致","stage":"2进3 换手回封","time":360}
        self.assertEqual(tape.ingest(event),[])
        resonance, = tape.ingest({**event,"symbol":"b","time":361})
        self.assertEqual(resonance["kind"],RESONANCE)
        self.assertNotIn("stage",resonance)
        self.assertEqual(event["stage"],"2进3 换手回封")

    def test_preopen_fetches_only_missing_and_reuses_complete_five_minute_baseline(self):
        for symbol in ("sh600000","sh600001"):
            with self.db:
                days = self.days if symbol=="sh600000" else self.days[-11:]
                write_bars(self.db,symbol,5,((day,self.bar(slot,500)) for day in days
                           for slot in (*range(575,691,5),*range(785,901,5))))
        with patch.object(preparation,"prepare") as fetch:
            self.assertFalse(preparation.prepare_missing(self.db,self.args,["sh600000","sh600001"]))
            self.assertEqual(fetch.call_args.args[2],["sh600001"])
            fetch.reset_mock()
            self.assertTrue(preparation.prepare_missing(self.db,self.args,["sh600000"]))
            preparation.warm_references(self.args,["sh600000"],Queue(),Event())
            fetch.assert_not_called()

    def test_preopen_scheduler_retries_failure_honors_target_and_picks_up_new_members(self):
        from market_ladder.sprite.preopen import PreopenWarmup
        self.args.command = "run"
        scheduler = PreopenWarmup()
        pool = {"targetDate":self.day.isoformat(),"stocks":[{"symbol":"a"}]}
        start = dt.datetime.combine(self.day,dt.time(8))
        def poll(seconds):
            return scheduler.poll(self.args,start+dt.timedelta(seconds=seconds),pool)
        with patch("market_ladder.sprite.preopen.subprocess.run",
                   side_effect=[Mock(returncode=1),Mock(returncode=0),Mock(returncode=0)]) as fetch:
            poll(-1)
            self.args.command = "serve"
            poll(0)
            self.args.command = "run"
            scheduler.poll(self.args,start,dict(pool,targetDate="2000-01-01"))
            fetch.assert_not_called()
            poll(0)
            scheduler.thread.join()
            self.assertTrue(poll(1))
            poll(599)
            self.assertEqual(fetch.call_count,1)
            poll(601)
            scheduler.thread.join()
            poll(602)
            poll(1300)
            self.assertEqual(fetch.call_count,2)
            pool["stocks"].append({"symbol":"b"})
            poll(1400)
            scheduler.thread.join()
            pool["stocks"].append({"symbol":"c"})
            poll(4800)
            self.assertEqual(fetch.call_count,3)
            self.assertIn("--missing-only",fetch.call_args.args[0])
