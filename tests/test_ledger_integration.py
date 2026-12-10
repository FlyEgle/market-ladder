"""Private HTTP ledgers, archived public export, and strict local calendar boundaries."""
import datetime as dt
import json
import tempfile
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.review.ledger_history import LedgerMarket
from market_ladder.workbench import renderer, server


class PrivateLedgers(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "market.sqlite3"
        self.db = self.enterContext(closing(open_database(self.path)))

    def test_private_crud_only_on_loopback_routes_and_public_export_is_clean(self):
        day = '2020-03-02'
        symbol = 'sh600000'
        with self.db:
            payload = dict(date=day,schemaVersion=2,membership=[],issues=[],coverage={},stocks=[])
            self.db.execute("INSERT INTO session VALUES(?,?)", (day,json.dumps(payload)))
            self.db.execute("INSERT INTO holdings VALUES(?,?,?,?,?,?,?)",
                            (symbol,symbol[2:],"holding-private-marker",10,None,"holding-note-marker",day))
        self.enterContext(patch.object(server.IFindSession, "verify_restored"))
        http = server.make_server(0, [{}], self.path)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        origin = f"http://127.0.0.1:{http.server_port}"

        def call(method, route, data=None, source=origin):
            with closing(HTTPConnection("127.0.0.1", http.server_port, timeout=8)) as client:
                client.request(method, route, json.dumps(data) if data is not None else None,
                               {"Origin":source, "Content-Type":"application/json"})
                response = client.getresponse()
                self.assertEqual(response.getheader("Cache-Control"),"no-store")
                return response.status, json.loads(response.read())

        sale = {"code":symbol[2:],"day":day,"exit_price":10,"exit_reason":"sale-private-marker"}
        prediction = dict(day=day,author="ai",scope="stock",target=symbol,direction="up",confidence="medium",
                          timeframe_days=7,reasoning="judgment-private-marker")
        for route,data in (("/trade-outcomes",sale),("/judgments",prediction)):
            with self.subTest(route=route):
                self.assertEqual(call("POST",route,data,source="http://other.invalid")[0],403)
                self.assertEqual(call("GET",route,source="http://other.invalid")[0],403)
                self.assertEqual(call("POST",route,data)[0],200)
                code, report = call("GET",route)
                self.assertEqual((code,len(report["rows"])),(200,1))
        long_period = str(2**80 + 1)
        long_row = call("POST", "/judgments", prediction | {"timeframe_days":long_period})[1]["rows"][0]
        self.assertEqual(long_row["timeframe_days"], long_period)
        self.assertEqual(long_row["result"]["status"], "pending")
        self.assertEqual(call("DELETE", f"/judgments?id={long_row['id']}")[0], 200)
        offline = renderer.render_page(self.db,set())
        online = renderer.render_page(self.db,set(),service=True)
        self.assertNotIn('id="judgments-ledger"',offline)
        self.assertIn('id="judgments-ledger"',online)
        for marker in ("sale-private-marker","judgment-private-marker","holding-private-marker","holding-note-marker"):
            self.assertNotIn(marker,offline)
            self.assertNotIn(marker,online)
        for route in ("/trade-outcomes","/judgments"):
            identifier = call("GET",route)[1]["rows"][0]["id"]
            url = f"{route}?id={identifier}"
            self.assertEqual(call("DELETE",url,source="http://other.invalid")[0],403)
            self.assertEqual(call("DELETE",route+"?id=-1")[0],400)
            for _ in range(2):
                self.assertEqual(call("DELETE",url)[1]["rows"],[])

    def test_unknown_gaps_and_official_holiday_do_not_shift_horizon(self):
        today = dt.datetime(2026,5,8,16,tzinfo=SHANGHAI)
        days = ("2026-04-30", "2026-05-06", "2026-05-07", "2026-05-08")
        symbol = "sh600000"
        for day in (days[0], days[1], days[-1]):
            self.db.execute("INSERT INTO market_daily_quotes(day,symbol,close,previous,amount) VALUES(?,?,10,10,200)",
                            (day,symbol))
        self.assertEqual(LedgerMarket(self.db,today).path(days[0],1),("unknown",[]))
        self.db.executemany("INSERT INTO sprite_sessions VALUES(?)",((d,) for d in days))
        market = LedgerMarket(self.db,today)
        self.assertEqual(market.path(days[0],2),("ready",list(days[1:3])))
        self.assertIsNone(market.stock_factor(symbol,days[1:3]))
        self.assertFalse(market.known_day("2026-05-01"))
        self.assertEqual(LedgerMarket(self.db,today.replace(hour=10)).path(days[2],1),("pending",[]))
