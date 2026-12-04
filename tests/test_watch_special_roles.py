import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.sprite.runner import load_pool
from market_ladder.watch import adjustments


class SpecialWatchRolesTests(unittest.TestCase):
    def test_old_oversized_pool_is_bounded_without_deleting_saved_adjustments(self):
        db = open_database(Path(":memory:"))
        self.addCleanup(db.close)
        target = "2026-12-04"
        stocks = [{"symbol":f"sh{600000+i}","code":str(600000+i),"tags":[]} for i in range(60)]
        with db:
            db.execute("INSERT INTO observation_pool VALUES(?,?,?)",("2026-12-03",target,
                       json.dumps({"stocks":stocks[:41],"sectors":[],"issues":[]})))
            db.executemany("INSERT INTO watch_adjustment VALUES(?,?,?,?)",
                           ((target,r["symbol"],"add",json.dumps(r)) for r in stocks[41:54]))
        active = adjustments.read_pool(db,set(),target=target)
        self.assertEqual({r["code"] for r in active["stocks"]},{r["code"] for r in stocks[:40]+stocks[41:53]})
        self.assertEqual(db.execute("SELECT COUNT(*) FROM watch_adjustment").fetchone()[0],13)
        self.assertIn("其余 1 只",active["issues"][-1])
        with patch("market_ladder.sprite.runner.read_pool",return_value={"stocks":stocks}):
            with self.assertRaisesRegex(RuntimeError,"52 只"):
                load_pool(db,date.fromisoformat(target))
    def test_manual_and_special_roles_share_twelve_slots_and_overlays_cost_no_slot(self):
        db = open_database(Path(":memory:"))
        self.addCleanup(db.close)
        today, prior = "2026-12-04","2026-12-03"
        base = [{"symbol":f"sh{600000+i}", "code":str(600000+i), "tags":[]} for i in range(40)]
        quotes = {f"sh{600000+i}":{"name":f"测试{i}","close":"10.50","previous":"10","upper":"11"}
                  for i in range(40,123)}
        with db:
            db.execute("INSERT INTO session VALUES(?,?)",(prior,json.dumps({"observationQuotes":quotes})))
            db.execute("INSERT INTO observation_pool VALUES(?,?,?)",
                       (prior,today,json.dumps({"stocks":base,"sectors":[],"issues":[]})))
        for n in range(40,44):
            adjustments.adjust_watch_pool(db,set(),today,str(600000+n),"add")
        for n in range(44,52):
            role = adjustments.CATALYST_ROLE if n%2 else adjustments.DEEPSEEK_ROLE
            pool = adjustments.adjust_watch_pool(db,set(),today,str(600000+n),"add",role=role,reason="板块共振")
        self.assertEqual(len(pool["stocks"]),52)
        self.assertEqual(len({row["symbol"] for row in pool["stocks"]}),52)
        for role in adjustments.CATALYST_ROLES | {adjustments.MANUAL_ROLE}:
            with self.assertRaisesRegex(ValueError,"请先移出"):
                adjustments.adjust_watch_pool(db,set(),today,"600052","add",role=role)
        self.assertEqual({row["symbol"] for row in pool["stocks"] if not row.get("pinned")},{row["symbol"] for row in base})
        self.assertEqual({row["primaryRole"] for row in pool["stocks"] if row.get("pinned")},
                         adjustments.CATALYST_ROLES | {adjustments.MANUAL_ROLE})
        promoted = adjustments.adjust_watch_pool(db,set(),today,"600040","add",role=adjustments.DEEPSEEK_ROLE,reason="二次核验")
        self.assertEqual(len(promoted["stocks"]),52)
        self.assertEqual(next(row for row in promoted["stocks"] if row["code"] == "600040")["primaryRole"],
                         adjustments.DEEPSEEK_ROLE)
        with db:
            db.execute("BEGIN IMMEDIATE")
            adjustments.write_watch_adjustment(db,set(),today,"600000","add",role=adjustments.DEEPSEEK_ROLE,
                                              reason="推荐关联",origin="note")
            self.assertTrue(adjustments.read_pool(db,set(),target=today)["stocks"][0]["pinned"])
            self.assertTrue(adjustments.undo_special_watch(db,today,"sh600000","note"))
        self.assertEqual(adjustments.read_pool(db,set(),target=today,adjusted=False)["stocks"],base)
