import gzip
import tempfile
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.workbench import server
from market_ladder.workbench.response_cache import install_versions, radar_version, session_version


class ResponseVersions(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root/"market.sqlite"
        self.excluded = root/"excluded.txt"
        self.custom = root/"clusters.json"
        self.db = self.enterContext(closing(open_database(self.path)))
        install_versions(self.db)
        self.day = "2026-12-09"

    def signature(self):
        return session_version(self.db, None, self.excluded, self.custom, server.WEB_DIR)

    def test_committed_dependencies_including_same_size_updates(self):
        self.db.execute("INSERT INTO session VALUES(?, '{}')", (self.day,))
        self.db.execute("INSERT INTO observation_pool VALUES(?, '2026-12-10','{}')", (self.day,))
        operations = [
            "INSERT INTO watch_adjustment VALUES('2026-12-10','sh600000','add','{}')",
            """UPDATE watch_adjustment SET payload='{"rank":1}'""",
            """UPDATE watch_adjustment SET payload='{"rank":2}'""",
            "INSERT INTO detail VALUES('2026-12-09','sh600000','{}')",
            "UPDATE detail SET payload='[]'",
            "INSERT INTO lhb_seat VALUES('a','seat','retail')",
            "INSERT INTO lhb_seat_alias(seat_key,alias,source,source_url,source_date,checked_on,style) VALUES('a','alias','s','','','','retail')",
            "UPDATE lhb_seat_alias SET style='negative'",
            "INSERT INTO lhb_seat_record VALUES('2026-12-09','600000','n','why','a','broker','buy',1,1,2,3,'s','')",
            "UPDATE lhb_seat_record SET reported_name='other'",
            "INSERT INTO market_attention(day,updated_at) VALUES('2026-12-09','updated')",
        ]
        sig = self.signature()
        for sql in operations:
            self.db.execute(sql)
            self.assertNotEqual(sig, self.signature(), sql)
            sig = self.signature()
        self.excluded.write_text("600000\n")
        self.assertNotEqual(sig, self.signature())
        sig = self.signature()
        self.custom.write_text("{}")
        self.assertNotEqual(sig, self.signature())

    def test_daily_replacement_and_compacted_quote_dependencies(self):
        from market_ladder.review.rotation_history import store_closes

        day = self.day
        base = dict(close=10, previous=9, amount=200, turnover=1, open=9, low=8, upper=11)
        other = dict(base, close=15, previous=14)
        store_closes(self.db, day, {"sh600000":base,"sz000001":other})
        stamp = lambda: session_version(self.db, day, self.excluded, self.custom, server.WEB_DIR)
        first = stamp()
        # Raw quotes cannot affect rendering until this session has been compacted.
        store_closes(self.db, day, {"sh600000":dict(base, amount=205)})
        self.assertEqual(first, stamp())
        self.assertEqual(self.db.execute("SELECT symbol,amount FROM market_daily_quotes").fetchall(),
                         [("sh600000",205)])
        self.db.execute("INSERT INTO archive_quote_extras VALUES(?,?)", (day, b"fixture"))
        compacted = stamp()
        store_closes(self.db, day, {"sh600000":dict(base, amount=205)})
        self.assertEqual(compacted, stamp())
        store_closes(self.db, day, {"sh600000":base})
        self.assertNotEqual(compacted, stamp())
        compacted = stamp()
        self.db.execute("UPDATE market_daily_quotes SET previous=8.8")
        self.assertNotEqual(compacted, stamp())

    def test_radar_rewrite_even_same_length_same_timestamp(self):
        version = lambda: radar_version(self.db,self.day,False,False)
        self.db.execute("INSERT INTO limit_radar_day VALUES(?,?)",(self.day,'{"updated":1,"floors":[1]}'))
        before = version()
        self.db.execute("UPDATE limit_radar_day SET payload=?", ('{"updated":1,"floors":[2]}',))
        self.assertNotEqual(before,version())
        before = version()
        self.db.execute("INSERT INTO intraday_limit_event(day,symbol,stamp,kind,source,payload) VALUES(?,?,?,?,?,?)",
                        (self.day,"sh600000",4,"test","test","{}"))
        self.assertNotEqual(before,version())

    def test_http_validators_vary_and_conditional_host_check(self):
        with patch.object(server.IFindSession, "verify_restored"):
            http = server.make_server(0,[{}],self.path)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        self.addCleanup(http.stop_schedule.set)
        def request(path, **headers):
            with closing(HTTPConnection("127.0.0.1",http.server_port,timeout=3)) as client:
                client.request("GET",path,headers=headers); res=client.getresponse()
                return res.status,res.headers,res.read()
        for path in ("/assets/base.css", "/vendor/lightweight-charts.js", "/"):
            code, meta, body=request(path)
            self.assertEqual(code,200)
            code, _, empty=request(path,**{"If-None-Match":meta["ETag"]})
            self.assertEqual((code,empty),(304,b""))
            self.assertEqual(request(path,Host="bad",**{"If-None-Match":"*"})[0],403)
        code, zipped, raw=request("/", **{"Accept-Encoding":"gzip"})
        self.assertEqual(zipped["Vary"],"Accept-Encoding")
        self.assertNotEqual(zipped["ETag"],meta["ETag"])
        self.assertEqual(gzip.decompress(raw),body)
        self.assertEqual(request("/", **{"Accept-Encoding":"gzip;q=0"})[2],body)
