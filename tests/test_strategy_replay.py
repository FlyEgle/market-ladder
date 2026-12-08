import json
import unittest

from market_ladder.core.db import open_database
from market_ladder.review.replay import strategy_replay


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.days = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07"]
        self.stocks = [dict(symbol=f"sh60000{i}", code=f"60000{i}", name=f"测试{i}", primaryRole="前排连板") for i in range(7)]
        for ix,day in enumerate(self.days):
            self.db.execute("INSERT INTO session VALUES(?,?)",(day,json.dumps({"stocks":[self.stocks[0]]})))
            for j,stock in enumerate(self.stocks):
                previous = 5 if ix > 1 else 10
                change = [10,-5,0,0,0,0,20][j]
                self.db.execute("INSERT INTO market_daily_quotes(day,symbol,close,previous,amount,turnover) VALUES(?,?,?,?,10000,3)",
                                (day,stock["symbol"],previous*(1+change/100),previous))

    def signal(self, day, key, members, state):
        self.db.execute("INSERT INTO rotation_day VALUES(?,?,?)",(day,key,json.dumps({
            "name":key,"members":members,"state":state,"confirmed":state=="承接确认"})))

    def test_watch_accounts_for_adjustments_market_median_and_missing_quotes(self):
        target = self.days[1]
        self.db.execute("INSERT INTO observation_pool VALUES(?,?,?)",(self.days[0],target,json.dumps({
            "stocks":self.stocks[:3], "sectors":[]})))
        self.db.execute("INSERT INTO watch_adjustment VALUES(?,?,'remove','{}')",(target,self.stocks[2]["symbol"]))
        extra = dict(self.stocks[6],primaryRole="DS研判")
        self.db.execute("INSERT INTO watch_adjustment VALUES(?,?,'add',?)",(target,extra['symbol'],json.dumps(extra)))
        report = strategy_replay(self.db)
        roles = {r["role"]:r for r in report["roles"]}
        front=roles["前排连板"]
        self.assertEqual([front[k] for k in ("samples","covered","change","excess","winRate","lossRate","limitRate")],
                         [2,2,2.5,2.5,50,50,50])
        self.assertEqual(roles["DS研判"]["excess"],20)
        self.assertEqual(len(report["daily"][0]["stocks"]),3)
        self.db.execute("DELETE FROM market_daily_quotes WHERE day=? AND symbol=?",(target,extra["symbol"]))
        ds = next(r for r in strategy_replay(self.db)["roles"] if r["role"]=="DS研判")
        self.assertEqual((ds["samples"],ds["covered"],ds["winRate"]), (1,0,None))

    def test_open_premium_and_buyable_return_use_dated_quotes_and_skip_one_price_limit(self):
        target=self.days[1]
        a,b,c=self.stocks[:3]
        self.db.execute("INSERT INTO observation_pool VALUES(?,?,?)",(self.days[0],target,json.dumps({
            "stocks":[a,b,c],"sectors":[]})))
        self.db.execute("UPDATE session SET payload=json_set(payload,'$.observationQuotes',json(?)) WHERE day=?",
            (json.dumps({a["symbol"]:{"open":"11","low":"11","upper":"11"},
                         b["symbol"]:{"open":10,"low":9,"upper":11}}),target))
        self.db.execute("UPDATE market_daily_quotes SET open=9.5,low=9,upper=11 WHERE day=? AND symbol=?",
                        (target,b["symbol"]))
        data=strategy_replay(self.db)
        role=next(r for r in data["roles"] if r["role"]=="前排连板")
        self.assertEqual((role["openPremium"],role["tradableReturn"],role["unbuyableCount"],role["tradableCount"]),
                         (2.5,0,1,1))
        stocks={r["symbol"]:r for r in data["daily"][0]["stocks"]}
        self.assertIsNone(stocks[a["symbol"]]["tradableReturn"])
        self.assertIsNone(stocks[c["symbol"]]["openPremium"])
        self.assertIsNone(stocks[c["symbol"]]["unbuyable"])
        self.db.execute("UPDATE market_daily_quotes SET open=11,low=10.9 WHERE day=? AND symbol=?",(target,a["symbol"]))
        reopened=strategy_replay(self.db)["daily"][0]
        self.assertEqual((reopened["unbuyableCount"],reopened["tradableCount"]),(0,2))

    def test_frozen_members_compound_each_day_and_require_four_of_five(self):
        self.signal(self.days[0],"首次",self.stocks[:5],"承接确认")
        self.signal(self.days[1],"首次",self.stocks[2:],"承接确认")
        self.signal(self.days[-1],"新信号",self.stocks,"承接确认")
        for day in self.days[:3]:
            self.signal(day,"窗口之前已确认",self.stocks,"承接确认")
        self.db.execute("DELETE FROM market_daily_quotes WHERE day=? AND symbol=?",(self.days[1],self.stocks[4]["symbol"]))
        report = strategy_replay(self.db)
        row = next(s for s in report["signals"] if s["key"]=="首次")
        self.assertEqual(len([s for s in report["signals"] if s["key"]=="首次"]),1)
        for n in (1,3,5):
            data=row["horizons"][str(n)]
            expected=((1.1**n+.95**n+2)/4-1)*100
            self.assertAlmostEqual(data["return"],expected,places=4)
            self.assertAlmostEqual(data["excess"],expected,places=4)
            self.assertEqual(data["covered"],4)
        self.assertEqual(row["members"][0]["symbol"],self.stocks[0]["symbol"])
        self.assertEqual(report["signals"][0]["horizons"]["3"],{"covered":0,"excess":None,"return":None,"remaining":3})
        self.assertFalse(any(s["key"]=="窗口之前已确认" for s in strategy_replay(self.db,4)["signals"]))
        self.db.execute("DELETE FROM market_daily_quotes WHERE day=? AND symbol=?",(self.days[2],self.stocks[3]["symbol"]))
        row=next(s for s in strategy_replay(self.db)["signals"] if s["key"]=="首次")
        self.assertIsNone(row["horizons"]["3"]["return"])
        self.assertIsNotNone(row["horizons"]["1"]["return"])
