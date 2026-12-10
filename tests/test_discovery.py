import datetime as dt
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.review import discovery
from market_ladder.review.curated import ROTATION_POLICY
from market_ladder.review.rotation_history import store_closes


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(open_database(self.dir / "market.sqlite3")))
        self.codes = [f"sh{600000 + i}" for i in range(30)]
        self.groups = [
            {"kind": "industry", "name": "制造试验Ⅰ", "symbols": self.codes[:5]},
            {"kind": "industry", "name": "制造试验", "symbols": self.codes[:10]},
            {"kind": "concept", "name": "另一种技术", "symbols": self.codes[6:11]},
            {"kind": "concept", "name": "第三条细分", "symbols": self.codes[12:17]},
            {"kind": "concept", "name": "待审产业", "symbols": self.codes[17:22]},
        ]
        self.policy = discovery.discovery_policy() | {
            "minimumMembers": 2, "minimumChange": .1, "minimumExcess": .1,
            "minimumBaselineDays": 1, "minimumVolumeCoverage": 1, "previewLimit": 1,
        }
        self.day = dt.date.today()
        self.session = self.session_for(self.day, set(self.codes[:11] + self.codes[12:14] + self.codes[17:19]), 200)
        self.session["stocks"] = [{"symbol": symbol} for symbol in (self.codes[1], self.codes[7], self.codes[12])]
        self.baskets = {}
        self.enterContext(patch.object(discovery, "load_baskets", side_effect=lambda **_: self.baskets))
        self.enterContext(patch.dict(ROTATION_POLICY, minGroup=2))

    def session_for(self, day, strong, amount):
        quotes = {s: {"close": 10.5 if s in strong else 10, "previous": 10, "amount": amount,
                      "name": s} for s in self.codes}
        return {"date": day.isoformat(), "marketQuotes": quotes, "membership": self.groups,
                "marketExpected": len(self.codes), "stocks": []}

    def save_day(self, day, *, groups=None, strong=None, amount=100):
        session = self.session_for(day, set(self.codes[:11]) if strong is None else strong, amount)
        if groups is not None:
            session["membership"] = groups
        with self.db:
            self.db.execute("INSERT INTO session VALUES(?,?)", (session["date"], json.dumps(session)))
            store_closes(self.db, session["date"], session["marketQuotes"])

    def scan(self):
        return discovery.discover(self.db, self.session, policy=self.policy)

    def test_prior_memberships_only_no_parent_double_count_and_no_backend_display_cap(self):
        self.save_day(self.day-dt.timedelta(days=2), groups=[self.groups[0]])
        self.save_day(self.day-dt.timedelta(days=1))
        before = self.scan()
        self.assertEqual(before["status"], "READY")
        names = [r["name"] for r in before["proposals"]]
        self.assertIn("另一种技术", names)
        self.assertIn("制造试验Ⅰ", names)
        self.assertNotIn("制造试验", names)
        self.assertGreater(len(names), before["previewLimit"])
        rows = {r["name"]: r for r in before["proposals"]}
        self.assertEqual(rows["制造试验Ⅰ"]["priorPositiveDays"], 2)
        self.assertEqual(rows["另一种技术"]["historyDays"], 1)
        self.assertEqual(rows["另一种技术"]["volumeRatio"], 2)
        self.assertEqual(rows["制造试验Ⅰ"]["limitCount"], 1)
        self.assertEqual([r["score"] for r in before["proposals"]], sorted((r["score"] for r in before["proposals"]), reverse=True))
        self.save_day(self.day, strong=set(), amount=100000)
        self.save_day(self.day+dt.timedelta(days=1), strong=set(), amount=100000)
        self.assertEqual(self.scan(), before)

    def test_curated_custom_and_overlapping_covered_stocks_are_never_suggested(self):
        self.save_day(self.day-dt.timedelta(days=1))
        self.baskets["example"] = {"display_name":"原产业","members":[{"symbol":self.codes[0]}]}
        path = self.dir / "custom_clusters.local.json"
        path.write_text(json.dumps({"clusters":[{"name":"原用户产业", "keywords":["另一种技术"], "symbols":[]},
                                                {"name":"额外持有", "keywords":[], "symbols":[self.codes[3][2:]]}]}))
        original = path.read_bytes()
        # The archived data, stored rules and built-in configuration are read only inputs.
        self.db.execute("PRAGMA query_only=ON")
        changes = self.db.total_changes
        proposals = self.scan()["proposals"]
        partial = next(row for row in proposals if row["name"] == "制造试验Ⅰ")
        self.assertEqual(partial["symbols"], [self.codes[i][2:] for i in (1, 2, 4)])
        self.assertEqual(partial["keywords"], [])
        for row in proposals:
            self.assertTrue(set(row["symbols"]).isdisjoint({s[2:] for s in self.codes[:1] + self.codes[3:4] + self.codes[6:11]}))
            self.assertNotEqual(row["name"], "另一种技术")
        self.assertEqual(original, path.read_bytes())
        self.assertEqual(self.db.total_changes, changes)
        path.write_text("{")
        self.assertEqual(self.scan()["status"], "MISSING")

    def test_optional_amount_history_unavailable_and_no_lookahead_on_historical_repairs(self):
        result = self.scan()
        self.assertTrue(result["proposals"])
        self.assertIsNone(result["proposals"][0]["volumeRatio"])
        self.assertEqual(result["proposals"][0]["historyDays"], 0)
        frozen = discovery.discover(self.db, self.session, policy=self.policy, historical=True)
        self.assertEqual(frozen["status"], "MISSING")
        with self.db:
            self.db.execute("INSERT INTO session VALUES(?,?)",
                            (self.session["date"], json.dumps({"directionDiscovery": result})))
        (self.dir / "custom_clusters.local.json").write_text("{")
        self.assertEqual(discovery.discover(self.db, self.session, policy=self.policy, historical=True), result)

    def test_corrupt_curated_catalog_cannot_generate_uncovered_proposals(self):
        from market_ladder.review import curated
        path = self.dir / "curated.json"
        path.write_text("{")
        with patch.object(curated, "CATALOG", path), patch.object(discovery, "load_baskets", curated.load_baskets):
            result = self.scan()
        self.assertEqual(result["status"], "MISSING")
        self.assertEqual(result["proposals"], [])

    def test_known_and_observed_hierarchy_leave_real_siblings_independent(self):
        def row(name, members):
            return {"kind":"industry", "name":name, "key":"industry:"+name, "score":1, "excess":1,
                    "limitCount":1, "symbols":members}
        policy = self.policy | {"parentChildren":{"机电":["工控"]}}
        candidates = {name:row(name,members) for name,members in (
            ("机电", ["A","B","C"]), ("工控", ["D","E","F"]), ("食品", ["X","Y","Z"]),
            ("其他食品", ["X","Y"]), ("食品Ⅱ",["X","Y"]), ("材料一",["L","M"]), ("材料二",["N","O"]),
            ("磨料Ⅱ", ["P","Q"]), ("磨料Ⅲ",["R","S"]))}
        leaves = discovery.reduce_hierarchy(candidates, {k:set(v["symbols"]) for k,v in candidates.items()}, policy)
        by_name = {leaf["name"] for leaf in leaves}
        self.assertNotIn("机电", by_name)
        self.assertNotIn("食品", by_name)
        self.assertTrue({"材料一","材料二","工控"} <= by_name)
        self.assertEqual(len(by_name & {"食品Ⅱ","其他食品"}),1)
        self.assertEqual(len(by_name & {"磨料Ⅱ","磨料Ⅲ"}),1)
