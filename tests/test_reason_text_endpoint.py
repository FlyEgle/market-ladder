import json
import tempfile
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.workbench import server
from market_ladder.workbench.renderer import render_page


class WatchReasonTextTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.excluded = root / "excluded.txt"
        self.excluded.touch()
        self.enterContext(patch.object(server, "EXCLUDED_STOCKS", self.excluded))
        path = root / "market.sqlite3"
        self.db = self.enterContext(closing(open_database(path)))
        self.symbol = "sh601579"
        self.day = "2026-12-10"
        self.body = "行业原因：黄酒\n公司原因：完整研报的最后一句。"
        for day in (self.day, "2026-12-09"):
            stock = dict(symbol=self.symbol, code="601579", name="会稽山", streak=1,
                         onePrice=False, close=11, upper=11, amount=30000)
            session = dict(date=day, stocks=[stock], membership=[], coverage={}, issues=[], schemaVersion=2)
            self.db.execute("INSERT INTO session VALUES (?,?)", (day, json.dumps(session)))
            self.db.execute("""INSERT INTO limit_reason_day VALUES (?,?, 'hithink','黄酒','["黄酒"]',
                            '行业原因：黄酒','[]',NULL,?)""", (day, self.symbol, day))
        self.db.execute("INSERT INTO limit_reason_text VALUES(?,?, 'hithink',?)",
                        (self.day, self.symbol, self.body))
        self.db.execute("INSERT INTO limit_reason_text VALUES(?,?, 'other', '其他来源')",
                        ("2026-12-09", self.symbol))
        self.db.commit()
        with patch.object(server.IFindSession, "verify_restored"):
            self.http = server.make_server(0, [{}], path)
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.addCleanup(self.http.stop_schedule.set)

    def get(self, path):
        with closing(HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)) as client:
            client.request("GET", path)
            response = client.getresponse()
            return response.status, response.read().decode()

    def test_lookup_is_date_symbol_and_source_specific(self):
        endpoint = "/reason-text?day={}&symbol={}"
        code, raw = self.get(endpoint.format(self.day, self.symbol))
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw), dict(day=self.day, symbol=self.symbol, body=self.body,
                                               summary="行业原因：黄酒", status="ok"))
        for day, symbol, summary in [("2026-12-09", self.symbol, "行业原因：黄酒"),
                                     (self.day, "sz000001", None)]:
            code, raw = self.get(endpoint.format(day, symbol))
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw), dict(day=day, symbol=symbol, status="missing",
                                                   summary=summary, body=None))
        self.assertEqual(self.get(endpoint.format("20261210", self.symbol))[0], 400)
        self.assertEqual(self.get(endpoint.format(self.day, "sh000001"))[0], 400)
        self.excluded.write_text("601579\n")
        self.assertEqual(self.get(endpoint.format(self.day, self.symbol))[0], 404)

    def test_full_text_is_loaded_only_on_demand(self):
        for route in ("/", "/session?day=" + self.day):
            code, body = self.get(route)
            self.assertEqual(code, 200)
            self.assertNotIn("完整研报的最后一句", body)
        offline = render_page(self.db, set(), service=False)
        self.assertIn("行业原因：黄酒", offline)
        self.assertNotIn("完整研报的最后一句", offline)
