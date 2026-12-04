import datetime as dt
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.core.models import Bar
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.review import details
from market_ladder.review.details import fast_adjusted, save_stock_detail, tencent_adjusted
from market_ladder.sprite.store import write_bars
from market_ladder.workbench.details import completed_archive, stock_detail_response, watch_stock_snapshot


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
                         (self.prior, old, old, saved["intraday"]))

    def test_live_minutes_override_only_on_the_requested_watch_session(self):
        fresh = {"stamp": self.now.timestamp(), "slot": 601, "price": 25, "vwap": 24.8, "amount": 50_000}
        with self.db:
            bars = [(self.today, Bar(600, 24, 25, 24, 24.5, 100_000, 5000, "live")),
                    (self.today, Bar(602, 25, 25, 25, 25, 100_000, 5000, "live"))]
            write_bars(self.db, self.symbol, 1, bars)
        payload = {"intraday": [["0931", 23, None, 100_000]]}
        live = stock_detail_response(self.db, self.symbol, self.prior, payload, {},
                                     requested=self.today, now=self.now, watching=True, partial=fresh)
        self.assertEqual((live["intradayDay"], live["intradaySource"]), (self.today, "短线精灵分时"))
        self.assertEqual(live["intraday"], [["1000", 24.5, None, 100_000], ["1001", 25, 24.8, 50_000]])
        historical = stock_detail_response(self.db, self.symbol, self.prior, payload, {},
                                           requested=self.prior, now=self.now)
        self.assertEqual((historical["intradayDay"], historical["intraday"]), (self.prior, payload["intraday"]))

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
