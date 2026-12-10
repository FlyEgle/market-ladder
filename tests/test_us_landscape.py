import copy
import datetime as dt
import sqlite3
import threading
import unittest
from unittest.mock import patch

from market_ladder.catalyst import results, store
from market_ladder.core.db import initialize
from market_ladder.feeds import us_landscape as us
from market_ladder.feeds.disclosures import SourceError
from market_ladder.feeds.market import SHANGHAI

NOW = dt.datetime(2025, 2, 5, 8, tzinfo=SHANGHAI)
SETTINGS = {
    "chains": [{"name": "测试组", "symbols": ["PN", "PC"], "aShareTopics": ["设备"]}],
    "macro": [{"symbol": "VX", "feed": "cboe", "unit": "点", "changeUnit": "%", "name": "波动率"}],
    "rotation": {"offense": {"name": "进攻", "symbols": ["PN"]}, "defense": {"name": "防御", "symbols": ["PF"]}},
    "policy": {"workers": 2, "sourceSeconds": 2, "quoteBatch": 8, "minimumCoverage": .6,
               "styleSpreadPoints": .4, "retryMinutes": 15}}


def fake_frame(symbol, stamp):
    fields = [""] * 31
    fields[3], fields[4], fields[30] = "102", "100", stamp
    return ('v_us' + symbol + '="' + '~'.join(fields) + '";').encode()


class USLandscapeTests(unittest.TestCase):
    def test_quotes_skip_off_session_premarket_future_and_unrequested_tickers(self):
        day = us.latest_closed_us(NOW)
        date = day.isoformat()
        stale = (day - dt.timedelta(days=1)).isoformat()
        data = b'\n'.join([fake_frame('PN', date+' 16:00:00'), fake_frame('PC', stale+' 16:00:01'),
                           fake_frame('PF', date+' 15:59:59'), fake_frame('FUT', date+' 23:00:00'),
                           fake_frame('UNREQUESTED', date+' 16:00:00')])
        with patch.object(us, 'Feed') as feed:
            feed.return_value.__enter__.return_value.read.return_value = data
            rows = us.fetch_quotes(['PN','PC','PF','FUT'], NOW, day, 1)
        self.assertEqual(set(rows), {'PN'})
        self.assertEqual(rows['PN']['change'], 2)
        self.assertEqual(rows['PN']['session'], date)

    def test_macro_bp_and_pct_use_published_sessions_with_no_future_rows(self):
        day = us.latest_closed_us(NOW)
        prior, future = day-dt.timedelta(days=1), day+dt.timedelta(days=1)
        buf = "Date,10 Yr,CLOSE\n" + "\n".join(
            f"{key:%m/%d/%Y},{yield_},{vix}" for key, yield_, vix in ((future, 3, 30), (day, 4.2, 22), (prior, 4.0, 20)))
        ust = [{"symbol": "D10", "column": "10 Yr", "changeUnit": "bp"}]
        with patch.object(us, "Feed") as source:
            source.return_value.__enter__.return_value.read.return_value = buf.encode()
            treas = us.macro_daily("treasury", ust, NOW, day, 1)
            cboe = us.macro_daily("cboe", SETTINGS["macro"], NOW, day, 1)
            self.assertEqual(treas["D10"]["change"], 20)
            self.assertEqual(cboe["VX"]["change"], 10)
            self.assertFalse(us.macro_daily("cboe", SETTINGS["macro"], NOW, future+dt.timedelta(days=1), 1))

    def test_slow_or_failed_source_cannot_block_or_fabricate_style(self):
        entered, release = threading.Event(), threading.Event()
        def unavailable(*_):
            entered.set()
            release.wait(1)
            raise SourceError('ReadTimeout')
        with patch.object(us, "fetch_quotes", side_effect=unavailable), patch.object(us, "macro_daily", side_effect=SourceError("HTTP 429")):
            scan = us.LandscapeScan(NOW, settings=SETTINGS)
            self.assertTrue(entered.wait(1))
            try:
                before = scan.report()
                self.assertFalse(scan.done.is_set())
                self.assertEqual(before["style"], "UNKNOWN")
                self.assertIsNone(before["groups"][0]["change"])
            finally:
                release.set()
            self.assertTrue(scan.done.wait(1))
            result = scan.report()
            self.assertEqual(result["state"], "error")
            self.assertEqual(result["macro"][0]["status"], "MISSING")
            cached = us.LandscapeScan(NOW+dt.timedelta(minutes=1), result, SETTINGS)
            self.assertTrue(cached.done.is_set())
            self.assertEqual(result, cached.report())

    def test_config_drives_members_groups_style_and_same_session_cache(self):
        settings=copy.deepcopy(SETTINGS)
        settings["macro"]=[]
        quotes = {k: {"change": n} for k,n in (("PN",3),("PC",1),("PF",.5))}
        with patch.object(us, "fetch_quotes", return_value=quotes) as source:
            scan=us.LandscapeScan(NOW, settings=settings)
            self.assertTrue(scan.done.wait(1))
            result=scan.report()
            self.assertEqual(result["style"], "进攻占优")
            self.assertEqual(result["groups"][0]["change"], 2)
            self.assertEqual(result,us.LandscapeScan(NOW,result,settings).report())
            source.assert_called_once()
            settings["chains"].append({"name":"新增", "symbols":["PC","XX","YY"]})
            fresh=us.LandscapeScan(NOW,result,settings)
            self.assertTrue(fresh.done.wait(1))
            self.assertEqual(len(fresh.report()["groups"]), len(settings["chains"]))
            self.assertEqual(fresh.report()["groups"][-1]["status"], "MISSING")
            self.assertEqual(source.call_count,2)

    def test_only_prelock_observations_can_appear_in_same_day_report(self):
        with sqlite3.connect(':memory:') as db:
            initialize(db)
            key=NOW.date().isoformat()
            for phase, minute, style in [('0850', 19, '早间已知'), ('manual', 20, '越过锁定线')]:
                store.write_scan(db,key,phase,"us-landscape",{"style":style,"state":"partial","quotes":{"raw":{}}},
                                 NOW.replace(hour=9,minute=minute))
            data=results.report(db,key,set())["usLandscape"]
            self.assertEqual(data,{"style":"早间已知"})

    def test_optional_config_and_render_failures_leave_target_draft_intact(self):
        from market_ladder.catalyst import pipeline
        from unittest.mock import Mock
        afternoon = NOW.replace(hour=16)
        tomorrow = (afternoon+dt.timedelta(days=1)).date()
        key = tomorrow.isoformat()
        cutoff = dt.datetime.combine(tomorrow, dt.time(9,20), SHANGHAI)
        with sqlite3.connect(":memory:") as db:
            initialize(db)
            store.write_scan(db,key,"manual","system",{"state":"ok","rows":[]},afternoon)
            with patch.object(us, "config", side_effect=FileNotFoundError), self.assertLogs(pipeline.LOG, "WARNING"):
                scan = pipeline.begin_landscape(db, afternoon, afternoon)
            self.assertIsNone(scan)
            failure = Mock()
            failure.report.side_effect = ValueError("optional data malformed")
            with self.assertLogs(pipeline.LOG, "WARNING"), patch.object(pipeline,"clock",return_value=afternoon):
                pipeline.record_landscape(db,key,"manual",failure,cutoff)
            self.assertEqual(results.report(db,key,set())["usLandscape"]["style"], "UNKNOWN")
            self.assertIsNone(results.report(db,afternoon.date().isoformat(),set())["usLandscape"])
            self.assertEqual(store.state(db,key,"manual"), {"state":"ok","rows":[]})

    def test_malformed_cache_timestamp_is_ignored_and_refetched(self):
        with patch.object(us,"fetch_quotes",return_value={}) as quotes, patch.object(us,"macro_daily",return_value={}):
            scan=us.LandscapeScan(NOW,settings=SETTINGS)
            self.assertTrue(scan.done.wait(1))
            damaged={**scan.report(),"asOf":"not a timestamp"}
            next_scan=us.LandscapeScan(NOW,damaged,SETTINGS)
            self.assertTrue(next_scan.done.wait(1))
            self.assertEqual(quotes.call_count,2)


    def test_writer_wait_crossing_lock_deadline_keeps_earlier_observation(self):
        from market_ladder.catalyst import pipeline
        from unittest.mock import Mock
        before=NOW.replace(hour=9, minute=19, second=59)
        cutoff=before+dt.timedelta(seconds=1)
        key=NOW.date().isoformat()
        with sqlite3.connect(":memory:") as db:
            initialize(db)
            with db:
                store.write_scan(db,key,"manual","us-landscape",{"state":"ok", "style":"旧记录"},before)
            acquired=[]
            db.set_trace_callback(lambda sql: acquired.append(sql) if sql=="BEGIN IMMEDIATE" else None)
            with patch.object(pipeline,"clock",side_effect=lambda: cutoff if acquired else before):
                pipeline.record_landscape(db,key,"manual",Mock(report=lambda:{"state":"ok","style":"过时记录"}),cutoff)
            self.assertTrue(acquired)
            self.assertEqual(store.state(db,key,"manual","us-landscape")["style"],"旧记录")

    def test_default_catalyst_route_previews_next_day_only_for_measured_landscape(self):
        import json
        import tempfile
        from contextlib import closing
        from http.client import HTTPConnection
        from pathlib import Path
        from unittest.mock import Mock
        from market_ladder.core.db import open_database
        from market_ladder.workbench import server

        now=NOW.replace(hour=16)
        today=now.date().isoformat()
        target=(now.date()+dt.timedelta(days=1)).isoformat()
        path=Path(self.enterContext(tempfile.TemporaryDirectory()))/"market.sqlite3"
        db=self.enterContext(closing(open_database(path)))
        fake_time=Mock(wraps=dt)
        fake_time.datetime.now.return_value=now
        self.enterContext(patch.object(server,"dt",fake_time))
        self.enterContext(patch.object(server.IFindSession,"verify_restored"))
        http=server.make_server(0,[{}],path)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        def get(query=""):
            with closing(HTTPConnection("127.0.0.1",http.server_port,timeout=3)) as client:
                client.request("GET","/catalyst"+query)
                response=client.getresponse()
                self.assertEqual(response.status,200)
                return json.loads(response.read())
        for payload, default in (
                ({"groups":[{"status":"MISSING","change":None}]},today),
                ({"groups":[{"status":"OK","change":0.0}]},target),
                ({"macro":[{"status":"OK","level":20.2}]},target)):
            with db:
                store.write_scan(db,target,"manual","us-landscape",{"state":"partial",**payload},now)
            with self.subTest(payload=payload):
                automatic=get()
                self.assertEqual(automatic["day"],default)
                self.assertFalse(automatic["draftReady"])
                self.assertEqual(get("?day="+today)["day"],today)
