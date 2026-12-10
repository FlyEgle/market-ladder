"""The shipped registry is research-only, versioned and independent of trading baskets."""
import datetime as dt
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.review import curated
from market_ladder.review.rotation import curated_overlay, groups_for, rotation
from market_ladder.watch.selector import cluster_candidates


class CuratedBaskets(TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "registry.json"
        patcher = patch.object(curated, "CATALOG", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.day = dt.date(2026, 1, 16)
        self.members = [
            dict(code=f"600{i:03d}", symbol=f"sh600{i:03d}", name=f"企业{i}",
                 role="reference" if i == curated.ROTATION_POLICY["minGroup"] else "core", node="optical_module")
            for i in range(curated.ROTATION_POLICY["minGroup"] + 1)]
        self.basket = dict(display_name="光器件", members_version=self.day.isoformat(), members=self.members)
        self.market = {m["symbol"]:dict(name=m["name"], amount=2e8, close=11, previous=10)
                       for m in self.members}
        self.session = dict(date=str(self.day), marketQuotes=self.market, issues=[],
                            membership=[dict(kind="industry", name="光器件", symbols=list(self.market))])
        self.registry({"optics":self.basket})

    def registry(self, baskets):
        self.path.write_text(json.dumps(dict(baskets=baskets, aggregation_roles=["core","leader"],
                                             role_labels={"core":"核心"}, node_labels={"optical_module":"光模块"})))

    def test_catalogue_is_dynamic_versioned_and_custom_keyword_namespaces_are_isolated(self):
        self.assertFalse(curated.load_baskets(day=self.day-dt.timedelta(days=1)))
        self.assertEqual(set(curated.load_baskets(day=self.day)), {"optics"})
        tiny = dict(self.basket, display_name="只在研究包", members=self.members[:1])
        self.registry({"tiny":tiny})
        local = self.path.with_name("custom_clusters.local.json")
        local.write_text(json.dumps({"clusters":[dict(name="自定义",keywords=["只在研究包"],symbols=[])]}))
        groups = groups_for(self.session, local)
        self.assertIn("curated:tiny", groups)
        self.assertNotIn("curated:optics", groups)
        self.assertNotIn("custom:自定义", groups)
        self.assertEqual(groups["industry:光器件"][1],set(self.market))
        self.registry({})
        self.assertFalse(curated.load_baskets())

    def test_computation_preserves_reference_roles_gates_and_frozen_snapshots(self):
        for lag in range(1, curated.ROTATION_POLICY["minHistory"] + 1):
            date = str(self.day-dt.timedelta(days=lag))
            self.db.executemany("INSERT INTO market_daily_quotes(day,symbol,amount,close,previous) VALUES (?,?,?,?,?)",
                                [(date,s,1e8,10,10) for s in self.market])
        with patch("market_ladder.review.rotation.fill_core",side_effect=AssertionError("unexpected fetch")):
            result = rotation(self.db,self.session,None)
        row, = [r for r in result["clusters"] if r.get("researchOnly")]
        self.assertEqual(row["covered"],len(self.members)-1)
        self.assertEqual(row["registryMembers"][-1]["role"],"reference")
        self.assertEqual({m["role"] for m in row["members"]},{"core"})
        self.assertEqual(row["members"][0]["nodeLabel"],"光模块")
        self.assertEqual(self.db.execute("SELECT group_key FROM rotation_day").fetchall(),[("industry:光器件",)])
        self.session["clusterRotation"] = result
        changes = self.db.total_changes
        self.assertEqual(curated_overlay(self.db,self.session),[row])
        self.assertEqual(self.db.total_changes,changes)
        self.registry({})
        replay = rotation(self.db,self.session,None,historical=True,publish=False)
        self.assertEqual([r for r in replay["clusters"] if r.get("researchOnly")], [row])
        self.session["clusterRotation"] = dict(result, clusters=[dict(row,state="承接确认")])
        self.assertFalse(cluster_candidates(self.db,self.session,{},set(),[])[0])
        tiny=dict(self.basket,members=self.members[:1])
        self.registry({"tiny":tiny})
        narrow, = curated_overlay(self.db,self.session)
        self.assertIn("不在",narrow["coverageNote"])
        self.assertIsNone(narrow["excess"])

    def test_reference_member_is_visible_but_does_not_satisfy_aggregation_minimum(self):
        size = curated.ROTATION_POLICY["minGroup"]
        members = [*self.members[:size-1], self.members[-1]]
        self.registry({"mixed":dict(self.basket, members=members)})
        self.session["clusterRotation"] = {"dates":[str(self.day)]}
        row, = curated_overlay(self.db,self.session)
        self.assertEqual(len(row["registryMembers"]),size)
        self.assertEqual(row["members"],[])
        self.assertIn(f"可参与聚合的登记成分共 {size-1} 只",row["coverageNote"])
