import datetime as dt
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.review import judgments


class JudgmentTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(open_database(path / "test.sqlite3")))
        self.days = ("2026-04-03", "2026-04-07", "2026-04-08")
        self.now = dt.datetime.fromisoformat(self.days[-1] + "T16:00:00").replace(tzinfo=SHANGHAI)
        self.origin = self.now.replace(day=3)
        self.market = judgments.ledger_config()["marketTarget"]
        self.baseline = dict(day=self.days[0], author="user", scope="stock", target="600000", direction="up",
                             confidence="high", timeframe_days=2, reasoning="独立样本", band_pct=1)
        for day, price, previous, index, sector, excess in zip(
            self.days, (20, 11, 12.1), (20, 10, 11), (100, 101, 101), (2, 10, -10), (1,5,-5)
        ):
            self.db.execute("INSERT INTO sprite_sessions VALUES(?)", (day,))
            self.db.execute("INSERT INTO session VALUES(?,?)", (day, json.dumps({"pulse":{"index":{"close":index}}})))
            self.db.execute("INSERT INTO market_daily_quotes(day,symbol,close,previous,amount) VALUES(?,?,?,?,?)",
                            (day, "sh600000",price,previous,2e7))
            self.db.execute("INSERT INTO rotation_day VALUES(?,?,?)", (day,"concept:研究样本",json.dumps(
                {"name":"研究样本","ret":sector,"excess":excess},ensure_ascii=False)))
        self.db.commit()

    def save(self, now=None, **overrides):
        return judgments.save(self.db, self.baseline | overrides, now or self.now)

    def test_custom_horizon_exrights_refinement_counters_and_revisions(self):
        record = self.save(now=self.origin)
        self.assertEqual(self.save(now=self.now),record)
        ai_record = self.save(author="ai",direction="down")
        before = judgments.report(self.db, self.now.replace(hour=14))
        self.assertEqual({row["result"]["status"] for row in before["rows"]},{"pending"})
        first = judgments.report(self.db,self.now)
        user = next(row for row in first["rows"] if row["id"]==record)
        self.assertEqual(user["result"]["endDay"],self.days[-1])
        self.assertAlmostEqual(user["result"]["changePct"],21)
        self.assertEqual(user["result"]["status"],"hit")
        self.assertEqual(first["summary"]["user"]["sameDayN"],1)
        self.assertEqual(first["summary"]["ai"]["backfilledN"],1)
        self.assertEqual(first["summary"]["ai"]["hitRate"],0)
        changes = self.db.total_changes
        judgments.settle(self.db, self.now)
        self.assertEqual(self.db.total_changes,changes)
        self.db.execute("UPDATE market_daily_quotes SET close=8 WHERE day=?", (self.days[-1],))
        updated = judgments.report(self.db,self.now)
        self.assertEqual(updated["summary"]["ai"]["hitRate"],100)
        self.assertEqual(json.loads(self.db.execute("SELECT result FROM judgments WHERE id=?", (ai_record,)).fetchone()[0])["status"],"hit")

    def test_market_neutral_band_sector_compounding_and_multiple_authors(self):
        self.save(scope="market",target="",author="user",direction="up")
        self.save(scope="market",target=self.market,author="ai",direction="flat")
        self.save(scope="sector",target="研究样本",direction="down",author="ai",band_pct=.5)
        result = judgments.report(self.db,self.now)
        self.assertIn({"key":"concept:研究样本","name":"研究样本"},result["sectorTargets"])
        sector = next(row for row in result["rows"] if row["scope"]=="sector")
        self.assertAlmostEqual(sector["result"]["changePct"],-.75)
        self.assertEqual(result["summary"]["ai"]["hit"],2)
        self.assertEqual(result["summary"]["ai"]["n"],2)
        self.assertEqual(result["summary"]["user"]["neutral"],1)
        self.assertEqual(result["summary"]["user"]["n"],1)

    def test_missing_middle_candle_and_free_text_never_counted(self):
        self.save()
        self.save(criteria="观察期内先创新高再回落",scope="market",target="")
        self.db.execute("DELETE FROM market_daily_quotes WHERE day=?",(self.days[1],))
        result = judgments.report(self.db,self.now)
        self.assertEqual(result["summary"]["user"]["n"],0)
        self.assertIsNone(result["summary"]["user"]["hitRate"])
        for row in result["rows"]:
            self.assertEqual(row["result"]["status"],"unknown")
            self.assertIsNone(row["result"]["changePct"])
        self.assertTrue(any("文字" in r["result"]["reason"] for r in result["rows"]))

    def test_rejects_stale_index_candles_and_other_index_targets(self):
        self.save(scope="market",target="")
        self.db.execute("UPDATE session SET payload=? WHERE day=?", (
            json.dumps({"pulse":{"index":{"close":120,"day":[[self.days[0],100,110,90,100]]}}}),self.days[-1]))
        row, = judgments.settle(self.db,self.now)
        self.assertEqual(row["result"]["status"],"unknown")
        self.db.execute("UPDATE session SET payload=? WHERE day=?", (
            json.dumps({"pulse":{"index":{"close":104}}}), self.days[-1]))
        cfg = judgments.ledger_config() | {"marketTarget":"sh000001"}
        with patch.object(judgments, "ledger_config",return_value=cfg):
            self.save(scope="market",target="")
            rows=judgments.settle(self.db,self.now)
            other=next(r for r in rows if r["target"]=="sh000001")
            self.assertEqual(other["result"]["status"],"unknown")
            self.assertEqual(next(r for r in rows if r["target"] == self.market)["result"]["status"],"hit")

    def test_timeframe_validation_and_delete(self):
        for invalid in (True, 0, -2, 2.5, "1.5", "", None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.save(timeframe_days=invalid)
        for invalid in (None, True, float("nan"), float("inf"), -1):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.save(band_pct=invalid)
        for invalid in ("zz600000","sz600000","400000"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.save(target=invalid)
        n = 2**80
        record = self.save(timeframe_days=str(n))
        row, = judgments.settle(self.db,self.now)
        self.assertEqual(row["timeframe_days"],n)
        self.assertEqual(row["result"]["status"],"pending")
        judgments.remove(self.db,record)
        judgments.remove(self.db,record)
        self.assertFalse(judgments.settle(self.db,self.now))
