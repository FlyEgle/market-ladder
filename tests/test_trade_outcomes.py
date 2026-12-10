import datetime as dt
import json
import sqlite3
import unittest
from unittest.mock import patch

from market_ladder.core.db import initialize
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.review import trade_outcomes as sales
from market_ladder.watch import holdings


class SaleTiming(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.days = [f"2026-12-{d:02d}" for d in range(7, 12)]
        self.now = dt.datetime(2026, 12, 10, 16, tzinfo=SHANGHAI)
        self.db.executemany("INSERT INTO sprite_sessions VALUES(?)", [(d,) for d in self.days])
        self.code = "688787"
        self.symbol = "sh" + self.code
        self.policy = {"horizons": [1, 2, 4], "saleBandPct": 0, "minSamples": 99}
        self.enterContext(patch.object(sales, "ledger_config", return_value=self.policy))

    def bar(self, i, close, previous):
        self.db.execute("INSERT INTO market_daily_quotes(day,symbol,close,previous,amount) VALUES(?,?,?,?,?)",
                        (self.days[i], self.symbol, close, previous, 500000))

    def holding(self, cost):
        self.db.execute("INSERT INTO holdings(symbol,code,name,cost,created_at) VALUES(?,?,?,?,?)",
                        (self.symbol, self.code, "样本", cost, self.days[0]))
        self.db.commit()

    def test_daily_settlement_uses_fill_then_adjusted_ratios_and_real_denominators(self):
        self.bar(0, 20, 19)
        self.bar(1, 9, 10)  # Ex-rights reference 10 vs. previous unadjusted close 20.
        self.bar(2, 11, 9)
        sales.save(self.db, {"day": self.days[0], "code": self.code, "exit_price": 18}, self.now)
        sales.save(self.db, {"day": self.days[0], "code": self.code, "exit_reason": "按日收盘参考"}, self.now)
        report = sales.report(self.db, self.now)
        self.assertEqual(report["horizons"], self.policy["horizons"])
        proxy, fill = report["rows"]
        self.assertEqual((proxy["basis"], proxy["exitPrice"], proxy["referencePrice"]), ("day_close", None, 20))
        self.assertEqual(proxy["results"]["1"], {"day": self.days[1], "status": "avoided", "returnPct": -10.0})
        self.assertEqual(fill["results"]["1"]["status"], "neutral")
        self.assertEqual(fill["results"]["2"]["status"], "opportunity")
        self.assertAlmostEqual(fill["results"]["2"]["returnPct"], (22 / 18 - 1) * 100)
        self.assertEqual(report["summary"]["1"]["n"], 2)
        self.assertEqual(report["summary"]["1"]["avoidRate"], 50)
        self.assertEqual(report["summary"]["2"]["n"], 2)
        self.assertEqual(report["summary"]["4"]["n"], 0)
        self.assertIsNone(report["summary"]["4"]["avoidRate"])
        self.assertEqual(report["summary"]["4"]["pending"], 2)

    def test_missing_quotes_never_roll_forward_or_contribute_to_sample(self):
        self.bar(0, 20, None)  # Only the real close is needed on the execution date.
        self.bar(2, 11, 10)
        sales.save(self.db, {"day": self.days[0], "code": self.code}, self.now)
        result = sales.report(self.db, self.now)
        self.assertEqual(result["rows"][0]["results"]["1"]["status"], "unknown")
        self.assertIsNone(result["rows"][0]["results"]["2"]["returnPct"])
        self.assertEqual(result["summary"]["2"]["n"], 0)
        # Legacy session fills the missing ex-day close and exchange previous value.
        quote = {self.symbol: {"close": 10, "previous": 10, "amount": 100000}}
        self.db.execute("INSERT INTO session VALUES(?,?)", (self.days[1], json.dumps({"marketQuotes": quote})))
        after = sales.report(self.db, self.now)
        self.assertEqual(after["summary"]["1"]["neutral"], 1)
        self.assertEqual(after["rows"][0]["results"]["2"]["returnPct"], 10.0)

    def test_custom_neutral_band_and_only_completed_closes(self):
        self.policy.update(horizons=[1], saleBandPct=2.0)
        self.bar(2, 10, 9)
        self.bar(3, 10.1, 10)
        sale_day = self.days[2]
        sales.save(self.db, {"day": sale_day, "code": self.code, "exit_price": 10}, self.now)
        during = self.now.replace(hour=14)
        self.assertEqual(sales.report(self.db, during)["summary"]["1"]["pending"], 1)
        closed = sales.report(self.db, self.now)
        self.assertEqual(closed["summary"]["1"]["neutral"], 1)
        self.assertEqual(closed["rows"][0]["results"]["1"]["returnPct"], 1.0)

    def test_sale_intent_idempotency_and_invalid_inputs(self):
        sale = {"day": self.days[0], "code": self.code, "exit_price": 20, "request_id": "receipt-one"}
        sales.save(self.db, sale, self.now)
        sales.save(self.db, sale, self.now)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM trade_outcomes").fetchone()[0], 1)
        for changes in ({"exit_price": 19}, {"exit_price": float("inf")}, {"exit_price": False},
                        {"exit_price": 0}, {"day": self.days[-1]}, {"exit_reason": {}}, {"code": "bad"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                sales.save(self.db, {**sale, **changes}, self.now)
        report = sales.report(self.db, self.now)
        self.assertEqual(len(report["rows"]), 1)
        sales.remove(self.db, report["rows"][0]["id"])
        self.assertEqual(sales.report(self.db, self.now)["rows"], [])

    def test_legacy_holdings_remove_does_not_create_a_sale(self):
        self.holding(5)
        holdings.change(self.db, {"action": "remove", "code": self.code}, self.now)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM holdings").fetchone()[0], 0)
        self.assertFalse(sales.report(self.db, self.now)["rows"])

    def test_clear_with_reason_is_atomic_and_safe_to_retry_after_rebuy(self):
        self.holding(5)
        body = {"action": "remove", "code": self.code, "exit_day": self.days[0],
                "exit_reason": "退出持仓", "request_id": "sale-from-holding"}
        with self.assertRaises(ValueError):
            holdings.change(self.db, {**body, "exit_price": -2}, self.now)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM holdings").fetchone()[0], 1)
        holdings.change(self.db, body, self.now)
        holdings.change(self.db, body, self.now)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM holdings").fetchone()[0], 0)
        self.holding(25)
        holdings.change(self.db, body, self.now)
        self.assertEqual(self.db.execute("SELECT cost FROM holdings").fetchone()[0], 25)
        row, = sales.report(self.db, self.now)["rows"]
        self.assertEqual((row["day"], row["name"], row["basis"], row["exitReason"]),
                         (self.days[0], "样本", "day_close", "退出持仓"))
