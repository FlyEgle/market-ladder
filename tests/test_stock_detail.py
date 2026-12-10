import datetime as dt
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.core.models import Bar
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds import history as minute_feed
from market_ladder.review import details
from market_ladder.review.details import fast_adjusted, save_stock_detail, tencent_adjusted
from market_ladder.sprite.store import write_bars
from market_ladder.workbench.series import series
from market_ladder.workbench.details import completed_archive, local_minutes, stock_detail_response, watch_stock_snapshot


class StockDetailTests(unittest.TestCase):
    def test_failure_and_successful_empty_feed_are_distinguished_and_retry_recovers(self):
        day = dt.date(2026,12,3)
        chart = {"day":[[day.isoformat()]],"adjustment":"2","week":[1],"year":[1],"movingAverages":{"day":{}},
                 "intraday":[["0931",10,10,10]]}
        with (patch.object(details,"announcements",return_value=[]),
              patch.object(details,"related_news",side_effect=OSError)):
            result = details.on_demand_detail(self.symbol,day,existing=chart)
        self.assertEqual((result["news"],result["announcements"]),([],[]))
        self.assertEqual(result["sourceStatus"],{"news":"unavailable","announcements":"ok"})
        with (patch.object(details,"announcements") as notices,
              patch.object(details,"related_news",return_value=[{"title":"进展"}])):
            recovered = details.on_demand_detail(self.symbol,day,existing=result)
        notices.assert_not_called()
        self.assertEqual(recovered["sourceStatus"],{"news":"ok","announcements":"ok"})
        self.assertEqual(recovered["news"],[{"title":"进展"}])
    def setUp(self):
        self.db = open_database(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.symbol = "sh600105"
        self.prior, self.today = "2026-12-03", "2026-12-04"
        self.now = dt.datetime.fromisoformat(self.today + "T10:00:04").replace(tzinfo=SHANGHAI)
        session = {
            "marketQuotes": {self.symbol: {
                "name": "永鼎股份", "close": "24.23", "previous": "24.01",
                "amount": "2577855424", "turnover": "7.24", "floatCap": "35424000000"}},
            "observationQuotes": {self.symbol: {"floatCap": None, "turnover": ""}},
            "membership": [
                {"kind": "industry", "name": "电气机械", "symbols": [self.symbol]},
                {"kind": "concept", "name": "光通信", "symbols": [self.symbol]}],
            "lhb": {},
        }
        with self.db:
            self.db.executemany("INSERT INTO session VALUES(?,?)", [
                (self.prior, json.dumps(session)),
                (self.today, "{}"),
                ("2026-12-07", "{}"),
            ])

    def test_today_and_forward_requests_fall_back_to_completed_archive_with_six_fields(self):
        for requested in (self.today, "2026-12-07"):
            day, archived = completed_archive(self.db, dt.date.fromisoformat(requested), self.now)
            self.assertEqual(day, self.prior)
            row = watch_stock_snapshot(self.db, {"symbol": self.symbol}, archived, ())
            self.assertEqual((row["turnover"], row["amount"], row["floatCap"]), (7.24, 2577855424, 35424000000))
            self.assertEqual((row["industry"], row["groups"], row["lhbKnown"], row["lhb"]),
                             ("电气机械", ["industry:电气机械", "concept:光通信"], True, {"listed": False}))

    def test_fallback_minute_and_qfq_dates_do_not_use_future_data(self):
        old = "2026-12-02"
        saved = {"adjustment": "2", "day": [[old]], "week": [[old]], "year": [[old]],
                 "intraday": [["0931", 23, None, 100_000]]}
        save_stock_detail(self.db, old, self.symbol, saved)
        save_stock_detail(self.db, self.today, self.symbol, {"intraday": [["0931", 30, None, 100_000]]})
        result = stock_detail_response(self.db, self.symbol, self.prior, {}, {},
                                       requested=self.today, now=self.now)
        self.assertEqual((result["detailDay"], result["chartDay"], result["intradayDay"], result["intraday"]),
                         (self.prior, old, self.today, []))

    def test_live_minutes_override_only_on_the_requested_watch_session(self):
        fresh = {"stamp": self.now.timestamp(), "slot": 601, "price": 25, "vwap": 24.8, "amount": 50_000}
        with self.db:
            bars = [(self.today, Bar(600, 24, 25, 24, 24.5, 100_000, 5000, "live")),
                    (self.today, Bar(602, 25, 25, 25, 25, 100_000, 5000, "live"))]
            write_bars(self.db, self.symbol, 1, bars)
        payload = {"intraday": [["0931", 23, None, 100_000]]}
        live = stock_detail_response(self.db, self.symbol, self.prior, payload, {},
                                     requested=self.today, now=self.now, realtime=True, partial=fresh)
        self.assertEqual((live["intradayDay"], live["intradaySource"]), (self.today, "短线精灵分时"))
        self.assertEqual(live["intraday"], [["1000", 24.5, None, 100_000], ["1001", 25, 24.8, 50_000]])
        historical = stock_detail_response(self.db, self.symbol, self.prior, payload, {},
                                           requested=self.prior, now=self.now)
        self.assertEqual((historical["intradayDay"], historical["intraday"]), (self.prior, payload["intraday"]))

    def test_minute_union_uses_each_cash_increment_once_and_does_not_bridge_gaps(self):
        now = self.now.replace(hour=14, minute=48)
        cash_ticks = [("10:00:58",100), ("10:01:12",110), ("10:01:57",140),
                      ("10:02:57",230), ("10:03:57",270), ("10:06:58",420)]
        with self.db:
            for stamp,amount in cash_ticks:
                observed = dt.datetime.fromisoformat(self.today+"T"+stamp).replace(tzinfo=SHANGHAI)
                self.db.execute("""INSERT INTO sprite_ticks(day,symbol,stamp,source,price,amount,shares,upper)
                                  VALUES(?,?,?,?,?,?,?,?)""",
                                (self.today, self.symbol, observed.timestamp(),"通达信",10,amount,amount/10,11))
            write_bars(self.db,self.symbol,1,[(self.today,Bar(603,10,10,10,10,90,9,"通达信1分K"))])
        remote = [["1000",10,10,17], ["1001",10,10,49], ["1005",10,10,80]]
        points = local_minutes(self.db,self.symbol,self.today,now=now.timestamp(),remote=remote)
        self.assertEqual([(r[0],r[3]) for r in points],
                         [("1000",17),("1001",49),("1002",40),("1003",90),("1004",40),("1005",80),("1007",None)])
        rows = series(self.db,self.today,self.symbol,remote,now=now.timestamp())["minute"]
        self.assertEqual([r[3] for r in rows],[r[3] for r in points])

    def test_live_day_week_year_use_snapshot_and_never_mutate_archived_detail(self):
        old = [self.prior, 19, 22, 18, 20, 300]
        history = {"adjustment":"2", "day":[old], "week":[old], "year":[old],
                   "movingAverages":{"day":{}}, "dailySource":"BaoStock"}
        save_stock_detail(self.db, self.prior, self.symbol, history)
        saved = self.db.execute("SELECT day,payload FROM detail").fetchall()
        quote = {"reference":20, "open":20.2, "high":21.9, "low":19.7, "close":21.6, "quoteTime":"100004",
                 "amount":170, "minute":[["0930",20.1,None,60],["1000",21.5,None,100]]}
        def response(requested, remote):
            return stock_detail_response(self.db, self.symbol, self.prior, history, {},
                                         requested=requested, now=self.now, remote=remote)
        for _ in range(2):
            live = response(self.today, quote)
            self.assertTrue(live["klineLive"])
            self.assertEqual(live["chartDay"], self.today)
            self.assertEqual(live["day"][-1], [self.today,20.2,21.9,19.7,21.6,170])
            self.assertEqual(live["week"], [[self.today,19,22,18,21.6,470]])
            self.assertEqual(live["year"], live["week"])
            self.assertFalse(live.get("movingAverages"))
        for reference, appended in [(20.1,True),(19.9,True),(20.101,False),(19.899,False),(None,False)]:
            guarded = response(self.today, {**quote,"reference":reference})
            self.assertEqual(bool(guarded.get("klineLive")), appended)
            if not appended:
                self.assertEqual(guarded["day"], [old])
                self.assertIn("klineLiveSkipped", guarded)
        past = response(self.prior, {})
        self.assertNotIn("klineLive", past)
        self.assertEqual(past["day"], [old])
        self.assertEqual(history["week"], [old])
        self.assertEqual(self.db.execute("SELECT day,payload FROM detail").fetchall(), saved)

    def test_new_week_year_and_minute_only_candle(self):
        from market_ladder.workbench.live_kline import live_klines
        old = ["2026-12-31",19,21,18,20,100]
        history = {"day":[old], "week":[old], "year":[old], "adjustment":"2"}
        today = "2027-01-04"
        live = live_klines(history,today,[["0930",20.1,None,10],["0931",20.8,None,20]],{},{"previous":20})
        for field in ("day","week","year"):
            self.assertEqual(live[field], [old,[today,20.1,20.8,20.1,20.8,30]])
        self.assertEqual(live_klines({**history,"day":live["day"]},today,[],{},{}),{})
        # Calendar years may change inside the same ISO week.
        same_iso = live_klines(history,"2027-01-01",[],{"reference":20,"close":20.5,"amount":30}, {})
        self.assertEqual(len(same_iso["week"]),1)
        self.assertEqual(len(same_iso["year"]),2)

    def test_tencent_only_attaches_same_day_quote_to_minute_data(self):
        day = dt.date.fromisoformat(self.prior)
        quote = [""] * 48
        quote[2], quote[4], quote[30], quote[37], quote[47] = self.symbol[2:], "24", "20261203150500", "99", "26.40"
        result = {"data":{self.symbol:{"qt":{self.symbol:quote},
                  "data":[{"date":"20261203","data":["0931 24.10 100 241000","0932 24.20 200 483000"]}]}}}
        with patch.object(minute_feed, "http_json", return_value=result):
            captured = minute_feed.intraday(self.symbol, day, include_quote=True)
            self.assertEqual((captured["upper"],captured["reference"],captured["amount"]), (26.4,24,990000))
            self.assertEqual(captured["minute"], minute_feed.intraday(self.symbol, day))
            self.assertEqual(captured["minute"][-1][3],242000)
            quote[3], quote[5], quote[33], quote[34], quote[35] = "24.2","23.5","24.8","23.2","24.2/200/483032.72"
            exact = minute_feed.intraday(self.symbol, day, include_quote=True)
            self.assertEqual([exact[k] for k in ("open","high","low","close","amount")],
                             [23.5,24.8,23.2,24.2,483032.72])
            quote[30] = "20261204150500"
            self.assertEqual(minute_feed.intraday(self.symbol, day, include_quote=True), {"minute":captured["minute"]})
            with self.assertRaises(ValueError):
                minute_feed.intraday(self.symbol, dt.date(2026,12,2), include_quote=True)

    def test_tencent_adjusted_preview_requires_qfq_and_excludes_future_partial_month(self):
        def response(url, params, referer):
            if ",day," in params["param"]:
                values = {"day": [["2026-11-30", "99", "99", "99", "99"]],
                          "qfqday": [["2026-11-30", "22", "22.1", "23", "22", "100000"],
                                     ["2026-12-03", "24", "24.2", "25", "23", "200000"],
                                     ["2026-12-04", "99", "99", "99", "99", "123"]]}
            else:
                values = {"qfqmonth": [["2026-11-30", "20", "22.1", "23", "19", "300000"],
                                       ["2026-12-03", "22", "99", "99", "20", "999999"]]}
            return {"data": {self.symbol: values}}
        with patch("market_ladder.review.details.http_json", side_effect=response):
            payload = fast_adjusted({"symbol": self.symbol}, dt.date.fromisoformat(self.prior), {}, {})
        self.assertEqual((payload["adjustment"], payload["dailySource"]), ("2", "腾讯前复权"))
        self.assertEqual(payload["day"][-1], ["2026-12-03", 24, 25, 23, 24.2, None])
        self.assertEqual(payload["year"][-1], ["2026-12-03", 20, 25, 19, 24.2, None])
        with patch("market_ladder.review.details.http_json",
                   return_value={"data": {self.symbol: {"day": [["2026-12-03", "24", "24", "24", "24"]]}}}):
            self.assertEqual(tencent_adjusted(self.symbol, "day", "2026-11-30", self.prior), [])
