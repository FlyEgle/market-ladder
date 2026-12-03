import datetime as dt
import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from market_ladder.watch import selector as observation
from market_ladder.sprite import runner as sprite
from market_ladder.core.db import open_database
from market_ladder.watch import adjustments
from market_ladder.feeds.market import SHANGHAI


DAY = dt.date(2026, 12, 2)
STAMP = DAY.isoformat()
NEXT = "2026-12-03"


class ObservationPoolTests(unittest.TestCase):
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


    def test_manual_watch_edits_persist_and_do_not_change_base(self):
        with TemporaryDirectory() as directory:
            path=Path(directory)/"market.sqlite3"
            first={"symbol":"sh600000","code":"600000","tags":[]}
            second={"symbol":"sz000001","code":"000001","tags":[]}
            baseline={"targetDate":NEXT,"sourceDate":STAMP,"stocks":[first,second],"issues":[],"sectors":[]}
            valid={"name":"测试","close":"11","upper":"12","previous":"10","amount":"30"}
            snapshot={"observationQuotes":{"sz300001":valid,"sz300002":valid},"risk":{"sz300002":{"excluded":True}}}
            with closing(open_database(path)) as db, db:
                db.execute("INSERT INTO session VALUES(?,?)",(STAMP,json.dumps(snapshot)))
                db.execute("INSERT INTO observation_pool VALUES(?,?,?)",(STAMP,NEXT,json.dumps(baseline)))
            with closing(open_database(path)) as db:
                self.assertEqual(adjustments.adjust_watch_pool(db,set(),NEXT,"000001","pin")["stocks"][0]["code"],"000001")
                self.assertEqual(adjustments.adjust_watch_pool(db,set(),NEXT,"000001","unpin")["stocks"][0]["code"],"600000")
                adjustments.adjust_watch_pool(db,set(),NEXT,"600000","remove")
                adjustments.adjust_watch_pool(db,set(),NEXT,"300001","add")
                with self.assertRaises(ValueError):
                    adjustments.adjust_watch_pool(db,set(),NEXT,"300002","add")
                with self.assertRaises(ValueError):
                    adjustments.adjust_watch_pool(db,{"300001"},NEXT,"300001","add")
            with closing(open_database(path)) as db:
                pool=adjustments.read_pool(db,set(),target=NEXT)
                self.assertEqual([item["code"] for item in pool["stocks"]],["300001","000001"])
                self.assertEqual(json.loads(db.execute("SELECT payload FROM observation_pool").fetchone()[0]),baseline)


    def test_manual_extension_preserves_40_automatic_names_and_loads_46_for_monitor(self):
        with TemporaryDirectory() as folder, closing(open_database(Path(folder)/"market.sqlite3")) as db:
            base = [{"symbol":f"sh{600000+i}","code":str(600000+i),"tags":[]} for i in range(40)]
            quotes = {f"sh{600000+i}":{"name":f"测试{i}","close":"10.50","previous":"10","upper":"11",
                                         "turnover":"3","amount":"200000000"} for i in range(40,47)}
            with db:
                db.execute("INSERT INTO session VALUES(?,?)",(STAMP,json.dumps({"observationQuotes":quotes})))
                db.execute("INSERT INTO observation_pool VALUES(?,?,?)",(STAMP,NEXT,json.dumps(
                           {"stocks":base,"sectors":[],"issues":[]})))
            for i in range(40,46):
                adjustments.adjust_watch_pool(db,set(),NEXT,str(600000+i),"add")
            with self.assertRaisesRegex(ValueError,"已满 46 只"):
                adjustments.adjust_watch_pool(db,set(),NEXT,"600046","add")
            with patch.object(sprite,"read_excluded_codes",return_value=set()):
                live = sprite.load_pool(db,dt.date.fromisoformat(NEXT))
            self.assertEqual(len(live["stocks"]),46)
            self.assertEqual(adjustments.read_pool(db,set(),target=NEXT,adjusted=False)["stocks"],base)


    def test_manual_extension_can_use_only_valid_current_quote_for_missing_archive_stock(self):
        with TemporaryDirectory() as folder, closing(open_database(Path(folder)/"market.sqlite3")) as db:
            day=dt.datetime.now(SHANGHAI).date().isoformat()
            with db:
                db.execute("INSERT INTO session VALUES(?,?)",("2026-12-01","{}"))
                db.execute("INSERT INTO observation_pool VALUES(?,?,?)",("2026-12-01",day,
                           json.dumps({"stocks":[],"sectors":[],"issues":[]})))
            current={"name":"测试","close":"10","previous":"10","upper":"11","stamp":day.replace("-","")+"102010"}
            with self.assertRaises(ValueError):
                adjustments.adjust_watch_pool(db,set(),day,"600001","add",live_quote={**current,"stamp":"20000101102010"})
            with self.assertRaises(ValueError):
                adjustments.adjust_watch_pool(db,set(),day,"600001","add",live_quote={**current,"name":"*ST测试"})
            result=adjustments.adjust_watch_pool(db,set(),day,"600001","add",live_quote=current)
            self.assertEqual(result["stocks"][0]["primaryRole"],"手动自选")


    def test_watch_reads_legacy_pool_dates_from_sql_columns(self):
        with closing(open_database(Path(":memory:"))) as db:
            with db:
                db.execute("INSERT INTO observation_pool VALUES(?,?,?)",(STAMP,NEXT,'{"stocks":[],"sectors":[],"issues":[]}'))
            pool=adjustments.read_pool(db,set(),target=NEXT)
            self.assertEqual((pool["sourceDate"],pool["targetDate"]),(STAMP,NEXT))
