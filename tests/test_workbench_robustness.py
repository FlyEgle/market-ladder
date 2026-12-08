import datetime as dt
import json
import re
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from market_ladder.core.db import open_database
from market_ladder.core.retention import WINDOWS, decode_archive, maintain
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.limit import runner as radar
from market_ladder.sprite.commands import terminate_as_interrupt
from market_ladder.workbench import renderer, server


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "archive.sqlite3"
        self.db = open_database(self.path)
        self.addCleanup(self.db.close)

    def archive(self, day, **fields):
        row = dict(date=day, coverage={}, issues=[], membership=[], stocks=[], schemaVersion=2, **fields)
        self.db.execute("INSERT INTO session VALUES (?,?)", (day, json.dumps(row)))
        return row

    def test_http_day_stubs_dates_and_offline_limit(self):
        days = [f"2026-11-{i:02d}" for i in (2,3,4,5,6,9,10,11,12,13,16)]
        for day in days:
            self.archive(day)
        symbol = "sh600000"
        pool = {"sectors": [], "stocks": [{"primaryRole": "前排连板", "symbol": symbol, "code": symbol[2:],
                                          "amount": 200, "tags": []}]}
        self.db.execute("INSERT INTO observation_pool VALUES(?,?,?)", (days[-1],"2026-11-17",json.dumps(pool)))
        bars = [[(dt.date.fromisoformat(days[-1])-dt.timedelta(days=i)).isoformat(),1,1,1,1,100]
                for i in range(19,-1,-1)]
        self.db.execute("INSERT INTO detail VALUES(?,?,?)", (days[-1],symbol,json.dumps({"day":bars})))
        self.db.commit()
        with (patch.object(server,"Thread"), patch.object(server,"ThreadingHTTPServer") as transport,
              patch.object(server,"ifind_keychain"), patch.object(server,"deepseek_keychain")):
            instance = server.make_server(0,[{}],self.path)
        for executor in (instance.chart_executor,instance.details_executor,instance.demand_executor):
            self.addCleanup(executor.shutdown)
        handler = transport.call_args.args[1]
        def get(path):
            req = handler.__new__(handler)
            req.path, req.allowed = path, lambda: True
            req.out = lambda body, status=200: (status, body)
            return req.do_GET()
        def embedded(html):
            return json.loads(re.search(r'<script id="data" type="application/json">(.*?)</script>',html,re.S)[1])
        code, html = get("/")
        self.assertEqual(code, 200)
        live = embedded(html)
        self.assertEqual(live[0]["details"], {})
        self.assertEqual(live[0]["observation"]["stocks"][0]["volumeRatio"], 2)
        self.assertEqual(live[1:], [{"date": d, "_stub": True} for d in reversed(days[:-1])])
        status, older = get("/session?day=" + days[0])
        self.assertEqual((status, older["date"], older["details"]), (200,days[0],{}))
        for query, expected in (("",400),("20261102",400),("2026-02-30",400),("2026-01-01",404)):
            self.assertEqual(get("/session?day="+query)[0], expected)
        offline = embedded(renderer.render_page(self.db, set()))
        self.assertEqual([r["date"] for r in offline], days[:-11:-1])
        self.assertEqual(offline[0]["details"][symbol]["day"], bars)
        self.assertTrue(all("_stub" not in s for s in offline))

    def test_retention_counts_exchange_days_and_rehydrates_only_complete_snapshots(self):
        now = dt.datetime(2026,12,7,16,tzinfo=SHANGHAI)
        days = [(now.date()-dt.timedelta(days=i)).isoformat() for i in range(110)
                if (now.date()-dt.timedelta(days=i)).weekday()<5 and i not in (5,6,7)][:65]
        for d in days:
            self.db.execute("INSERT INTO sprite_sessions VALUES(?)",(d,))
            self.db.execute("INSERT INTO sprite_ticks VALUES(?,'s',1,'tdx',1,1,1,1,NULL,NULL)", (d,))
            self.db.execute("INSERT INTO detail VALUES(?,'s','{}')",(d,))
            self.db.execute("INSERT INTO intraday_limit_event VALUES(NULL,?,'s',1,'hit','tdx','{}')",(d,))
            self.db.execute("INSERT INTO sprite_events VALUES(?,'s','event',1,'{}')",(d,))
        quotes = {"s":{"close":1,"amount":2,"name":"样本","upper":"1.10"}}
        good, partial, recent = days[30], days[31], days[29]
        original = self.archive(good, marketQuotes={**quotes, "suspended":{"amount":"0","name":"停牌"}}, observationQuotes={"s":{"amount":2,"previous":None}})
        self.archive(recent, marketQuotes=quotes)
        self.archive(partial, marketQuotes={**quotes, "missing":{}})
        for d in (partial, good, recent):
            self.db.execute("INSERT INTO market_daily_quotes(day,symbol,close,previous,amount,turnover) VALUES(?,'s',1,1,2,NULL)",(d,))
        self.db.commit()
        self.assertIn("skipped", maintain(self.db, now=now.replace(hour=14), scheduled_day=days[0]))
        self.assertEqual(maintain(self.db, now=now, scheduled_day=days[0])["compacted"],1)
        for table,n in WINDOWS.items():
            kept = self.db.execute(f"SELECT day FROM {table} ORDER BY day DESC").fetchall()
            self.assertEqual([d for d, in kept],days[:n])
        def raw(day):
            return self.db.execute("SELECT payload FROM session WHERE day=?",(day,)).fetchone()[0]
        self.assertNotIn("marketQuotes",json.loads(raw(good)))
        self.assertEqual(decode_archive(self.db,raw(good)),original)
        for day in (partial, recent):
            self.assertIn("marketQuotes",json.loads(raw(day)))
        self.assertIn("skipped",maintain(self.db,now=now,scheduled_day=days[0]))


class ShutdownTests(unittest.TestCase):
    def test_confirmed_holiday_suppresses_relaunch_until_next_date(self):
        first = dt.datetime(2026,10,1,10,tzinfo=SHANGHAI)
        times = [first, first+dt.timedelta(minutes=2), first+dt.timedelta(hours=2),
                 first+dt.timedelta(days=1), first+dt.timedelta(days=1,minutes=2)]
        stop = Mock()
        stop.is_set.side_effect = [False]*len(times)+[True]
        clock = Mock()
        clock.now.side_effect = times
        process = Mock()
        process.poll.return_value = 76
        with (patch.object(radar.dt,"datetime",clock), patch.object(radar.time,"monotonic",side_effect=range(0,5000,120)),
              patch.object(radar.subprocess,"Popen",return_value=process) as start):
            radar.supervise(Path("test.sqlite3"), stop)
        self.assertEqual(start.call_count,2)
        with patch.object(radar, "context", return_value=None):
            self.assertEqual(radar.run_day(Path("test.sqlite3"), None,first.date()),76)

    def test_term_interrupts_and_restores_handler(self):
        original = signal.getsignal(signal.SIGTERM)
        with self.assertRaises(KeyboardInterrupt):
            with terminate_as_interrupt():
                signal.raise_signal(signal.SIGTERM)
        self.assertEqual(signal.getsignal(signal.SIGTERM), original)
