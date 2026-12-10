"""Closing evidence is same-day only; retries and human decisions share no lost updates."""
import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.feeds import qualification_obs as obs
from market_ladder.review.qualification import report
from market_ladder.workbench.renderer import render_page


class ClosingEvidence(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.tmp) / "market.sqlite3"
        self.db = self.enterContext(closing(open_database(self.path)))
        self.today = dt.date(2024, 2, 5)
        self.next = self.today + dt.timedelta(days=1)
        self.day = self.today.isoformat()
        self.now = dt.datetime.combine(self.today, dt.time(17, 0))
        self.rules = obs.rules_for_collection()
        self.rules["sources"]["members"]["preferredSources"] = ["EASTMONEY", "SINA"]
        self.catalog = {"private-basket": {"display_name":"私有确认指纹", "members_version":self.day,
                        "members":[{"symbol":"sh600000","code":"600000","node":"test","role":"core"},
                                   {"symbol":"sz000001","code":"000001","node":"test","role":"core"}],
                        "aggregation_roles":{"core"}}}
        self.enterContext(patch.object(obs, "rules_for_collection", return_value=self.rules))
        self.enterContext(patch.object(obs, "load_baskets", return_value=self.catalog))
        for day in (self.today, self.next):
            archive = {"date":str(day),"schemaVersion":2,"stocks":[],"membership":[],"coverage":{},"issues":[],
                       "pulse":{"cycle":"存量抱团"}}
            self.db.execute("INSERT INTO session VALUES(?,?)", (str(day), json.dumps(archive)))
        self.db.commit()
        self.file = obs.evidence_path(self.path)
        self.batch = {"families":{"raw:test":{"net":900,"changePct":2,"rank":1}},
                      "memberNet":{"sh600000":0, "sz000001":600.0},
                      "indexClose":{"sz399006":1234.5}, "issues":[],
                      "providerSources":{"families":"EASTMONEY","memberNet":"EASTMONEY","indexClose":"TENCENT"}}
        times = {"first":self.day+"T15:01:00+08:00","last":self.day+"T15:05:00+08:00"}
        self.batch["sourceTimes"]={k:dict(times) for k in self.batch["providerSources"]}

    def collect(self, *, day=None, now=None):
        with patch("market_ladder.feeds.qualification_sources.fetch_observations", return_value=self.batch):
            return obs.collect_day(self.path, day or self.day, now=now or self.now)

    def stored(self):
        return json.loads(self.file.read_text())

    def test_closing_gate_and_idempotent_multiday_snapshots(self):
        with patch("market_ladder.feeds.qualification_sources.fetch_observations") as upstream:
            for date, stamp in ((self.day, self.now.replace(hour=14)),(self.next,self.now)):
                with self.assertRaises(ValueError):
                    obs.collect_day(self.path, date, now=stamp)
            upstream.assert_not_called()
        self.assertFalse(self.file.exists())
        result = self.collect()
        self.assertEqual((result["families"],result["members"],result["memberTarget"]),(1,2,2))
        self.assertFalse(result["marketDown"])
        self.assertEqual(result["indices"],self.batch["indexClose"])
        first = self.file.read_bytes()
        self.collect(now=self.now.replace(hour=18))
        self.assertEqual(self.file.read_bytes(),first)
        self.batch["sourceTimes"] = {k: {edge:stamp.replace(self.day, str(self.next)) for edge,stamp in times.items()}
                                     for k,times in self.batch["sourceTimes"].items()}
        self.collect(day=self.next,now=self.now+dt.timedelta(days=1))
        self.assertEqual(set(self.stored()["days"]),{self.day,str(self.next)})

    def test_degraded_batches_preserve_the_verified_route_and_unknown(self):
        del self.batch["memberNet"]["sz000001"]
        self.collect()
        self.assertNotIn("sz000001",self.stored()["days"][self.day]["memberNet"])
        self.assertEqual(self.stored()["days"][self.day]["memberNet"]["sh600000"],0)
        initial = self.stored()["days"][self.day]["snapshotId"]
        # An equally large, disjoint fallback batch must not create fake simultaneous coverage.
        self.batch["memberNet"]={"sz000001":-550}
        self.batch["providerSources"]["memberNet"]="SINA"
        self.assertEqual(self.collect()["snapshotId"],initial)
        # A strictly earlier source timestamp cannot overwrite even with all keys present.
        self.batch["memberNet"]={"sh600000":12,"sz000001":40}
        self.batch["providerSources"]["memberNet"]="EASTMONEY"
        self.batch["sourceTimes"]["memberNet"]["last"] = self.day+"T15:02:00+08:00"
        self.assertEqual(self.collect()["snapshotId"],initial)
        self.batch["sourceTimes"]["memberNet"]["last"] = self.day+"T15:06:00+08:00"
        self.assertNotEqual(self.collect()["snapshotId"],initial)
        self.batch["memberNet"] = dict.fromkeys(self.batch["memberNet"], -12345)
        self.batch["providerSources"]["memberNet"]="SINA"
        self.collect()
        stored = self.stored()["days"][self.day]
        self.assertEqual(stored["providerSources"]["memberNet"],"EASTMONEY")
        self.assertEqual(stored["memberNet"]["sh600000"],12)

    def test_catalog_revision_during_outage_cannot_erase_or_relabel_previous_funds(self):
        self.collect()
        previous=self.file.read_bytes()
        self.catalog["private-basket"]["members_version"]=str(self.today-dt.timedelta(days=1))
        del self.batch["memberNet"]["sh600000"]
        result=self.collect()
        self.assertTrue(result["warnings"])
        self.assertEqual(self.file.read_bytes(),previous)

    def test_manual_confirmation_asof_validation_and_offline_privacy(self):
        def confirm(day, action, level=None):
            with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True)) as db:
                return obs.confirm_level(db, str(day),"curated:private-basket",action,level,
                                         now=self.now+dt.timedelta(days=1))
        with self.assertRaisesRegex(ValueError,"人工确认"):
            confirm(self.day,"confirm","WATCH")
        with self.assertRaisesRegex(ValueError,"未来"):
            confirm(self.next+dt.timedelta(days=1),"confirm","73")
        self.assertTrue(confirm(self.day,"confirm","82")["changed"])
        self.assertFalse(confirm(self.day,"confirm","82")["changed"])
        self.assertTrue(confirm(self.next,"revoke")["changed"])
        self.assertFalse(confirm(self.next,"revoke")["changed"])
        self.collect()
        for day, expected in ((self.day,"82"),(str(self.next),None)):
            card = report(self.db,day,rules=self.rules,baskets=self.catalog)["cards"][0]
            self.assertEqual(card["confirmedLevel"],expected)
        offline = render_page(self.db,set(),service=False)
        self.assertNotIn("private-basket",offline)
        self.assertNotIn("私有确认指纹",offline)
        self.assertNotIn("confirmedLevels",offline)
        records = self.stored()["confirmedLevels"]
        self.assertEqual({(r["membersVersion"],r["ruleVersion"]) for r in records},
                         {(self.day,self.rules["version"])})

    def test_collection_does_not_undo_concurrent_manual_decision(self):
        started, resume = Event(), Event()
        def fetch(*args, **kwargs):
            started.set()
            self.assertTrue(resume.wait(5))
            return self.batch
        result=[]
        with patch("market_ladder.feeds.qualification_sources.fetch_observations",side_effect=fetch):
            thread=Thread(target=lambda:result.append(obs.collect_day(self.path,self.day,now=self.now)))
            thread.start()
            try:
                self.assertTrue(started.wait(5))
                obs.confirm_level(self.db,self.day,"private-basket","confirm","73",now=self.now)
            finally:
                resume.set()
                thread.join(5)
        self.assertEqual(result[0]["day"],self.day)
        self.assertEqual(self.stored()["confirmedLevels"][0]["level"],"73")
