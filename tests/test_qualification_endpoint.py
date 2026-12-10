"""The on-demand research route is date-specific and cannot write to market.sqlite3."""
import datetime as dt
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.workbench import server


class QualificationAPI(unittest.TestCase):
    def test_read_only_dated_route_and_offline_isolation(self):
        today = dt.date.today()
        day = today.isoformat()
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.db"
        session = {"date":day, "schemaVersion":2, "stocks":[], "membership":[], "coverage":{}, "issues":[]}
        with closing(open_database(path)) as db, db:
            db.execute("INSERT INTO session VALUES(?,?)", (day, json.dumps(session)))
            from market_ladder.workbench.renderer import render_page
            self.assertNotIn('id="qualification-view"', render_page(db,set()))
        self.enterContext(patch.object(server.IFindSession, 'verify_restored'))
        http = server.make_server(0, [{}], path)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)

        def call(route):
            with closing(HTTPConnection('127.0.0.1',http.server_port,timeout=8)) as con:
                con.request('GET',route)
                res=con.getresponse()
                return res.status,json.loads(res.read())

        def check(db, requested):
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM session")
            return {"day":requested,"cards":[]}

        with patch('market_ladder.review.qualification.report', side_effect=check) as build:
            code, result = call('/qualification?day='+day)
            self.assertEqual(code, 200)
            self.assertIsInstance(result.pop("canCollect"), bool)
            self.assertEqual(result, {"day":day, "cards":[]})
            build.assert_called_once()
            self.assertEqual(call('/qualification?day='+(today-dt.timedelta(days=1)).isoformat())[0],404)
            for invalid in ('','?day=invalid','?day='+day+'&day='):
                self.assertEqual(call('/qualification'+invalid)[0],400)

    def test_manual_actions_visible_in_online_report_and_private_on_export(self):
        from market_ladder.core.time_utils import SHANGHAI
        from market_ladder.feeds.qualification_obs import evidence_path, rules_for_collection, manual_levels
        from market_ladder.review.curated import load_baskets
        from market_ladder.workbench.renderer import render_page

        day = dt.datetime.now(SHANGHAI).date().isoformat()
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.db"
        with closing(open_database(path)) as db, db:
            db.execute("INSERT INTO session VALUES(?,?)", (day, json.dumps(
                {"date":day, "schemaVersion":2, "stocks":[], "membership":[], "coverage":{}, "issues":[]})))
        self.enterContext(patch.object(server.IFindSession, "verify_restored"))
        http = server.make_server(0, [{}], path)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        origin = f"http://127.0.0.1:{http.server_port}"

        def request(url, body=None, same_origin=True):
            headers = {"Content-Type":"application/json"}
            if same_origin:
                headers["Origin"] = origin
            with closing(HTTPConnection("127.0.0.1", http.server_port, timeout=10)) as client:
                client.request("POST" if body is not None else "GET", url,
                               json.dumps(body) if body is not None else None, headers)
                response = client.getresponse()
                return response.status, json.loads(response.read())

        key = "curated:" + next(iter(load_baskets(day=day, strict=True)))
        label = manual_levels(rules_for_collection())[-1]
        body = {"day":day, "key":key, "level":label, "action":"confirm"}
        self.assertEqual(request("/qualification-confirm", body, same_origin=False)[0], 403)
        self.assertEqual(request("/qualification-confirm", {**body, "level":"invalid"})[0], 400)
        status, report = request("/qualification-confirm", body)
        self.assertEqual(status, 200, report.get("error"))
        self.assertEqual(next(c for c in report["cards"] if c["key"]==key)["recordedLevel"], label)
        saved = evidence_path(path).read_text()
        self.assertIn("confirmedLevels", saved)
        with closing(open_database(path)) as db:
            html = render_page(db, set(), service=False)
            for marker in ('id="qualification-view"', '"confirmedLevels"', '"recordedAt"', '"recordedLevelSource":"人工确认"'):
                self.assertNotIn(marker, html)
        status, report = request("/qualification-confirm", {**body, "action":"revoke"})
        self.assertEqual(status, 200)
        self.assertIsNone(next(c for c in report["cards"] if c["key"]==key)["recordedLevel"])
        self.assertEqual(request("/qualification-collect")[1]["state"], "idle")
        self.assertEqual(request("/qualification-collect", {"day":str(dt.date.min)})[0], 409)
        with patch.object(server.qualification_jobs, "start", return_value={"day":day,"state":"running"}) as run:
            self.assertEqual(request("/qualification-collect", {"day":day}), (202, {"day":day,"state":"running"}))
            run.assert_called_once_with(path, day)
