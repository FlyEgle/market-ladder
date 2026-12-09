import json
import tempfile
import threading
import time
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from market_ladder.core.db import connect_sqlite
from market_ladder.workbench import server
from market_ladder.workbench.events import LiveView


class StreamTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path, self.excluded = root/"market.sqlite", root/"excluded.txt"
        self.excluded.write_text("600000\n")
        self.enterContext(patch.object(server, "EXCLUDED_STOCKS", self.excluded))
        self.enterContext(patch.object(server.IFindSession, "verify_restored"))
        self.view = LiveView([{"rows":[{"symbol":"sh600000"},{"symbol":"sz000001"}], "fresh":2,
                               "events":[], "_liveMinutes":{"test":"private"}}])
        self.http = server.make_server(0,self.view,self.path)
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.addCleanup(self.http.stop_schedule.set)

    def get(self, path):
        client=self.enterContext(closing(HTTPConnection("127.0.0.1",self.http.server_port,timeout=3)))
        client.request("GET",path,headers={"Accept-Encoding":"gzip"})
        return self.enterContext(closing(client.getresponse()))

    def read_frame(self, res):
        line=res.readline()
        self.assertTrue(line.startswith(b"data: "))
        self.assertEqual(res.readline(),b"\n")
        return json.loads(line[6:])

    def test_sprite_filter_wake_capacity_and_shutdown(self):
        readers=[self.get("/events/sprite") for _ in range(16)]
        ref=json.loads(self.get("/state").read())
        for r in readers:
            self.assertEqual(r.status,200)
            self.assertEqual(r.headers["X-Accel-Buffering"],"no")
            self.assertIsNone(r.headers["Content-Length"])
            self.assertIsNone(r.headers["Content-Encoding"])
            self.assertEqual(self.read_frame(r),ref)
        self.assertEqual(self.get("/events/sprite").status,503)
        self.assertEqual(len(ref["rows"]),1)
        self.view[0]={**self.view[0],"phase":"监控中"}
        self.view.notify()
        self.assertEqual(self.read_frame(readers[0])["phase"],"监控中")
        self.excluded.write_text("")
        self.view.notify()
        self.assertEqual(len(self.read_frame(readers[0])["rows"]),2)
        start=time.monotonic()
        self.http.stop_schedule.set()
        self.assertEqual(readers[0].read(),b"")
        self.assertLess(time.monotonic()-start,.2)
        self.assertFalse(any(t.name=="sse-sprite" for t in threading.enumerate()))

    def test_shared_radar_reader_in_place_commit(self):
        with closing(connect_sqlite(self.path)) as db:
            day=server.dt.datetime.now(server.SHANGHAI).date().isoformat()
            db.execute("INSERT INTO limit_radar_day VALUES(?,?)",(day,json.dumps({"date":day,"metrics":{},"updated":1})))
            db.commit()
            a,b=self.get("/events/limit"),self.get("/events/limit")
            before=json.loads(self.get("/limit-live").read())
            self.assertEqual(self.read_frame(a),before)
            self.assertEqual(self.read_frame(b),before)
            self.assertEqual(sum(t.name=="sse-limit" for t in threading.enumerate()),1)
            db.execute("UPDATE limit_radar_day SET payload=json_set(payload,'$.groupQuoteArchive','verified')")
            db.commit()
            self.assertEqual(self.read_frame(a)["groupQuoteArchive"],"verified")
            self.assertEqual(self.read_frame(b),json.loads(self.get("/limit-live").read()))
