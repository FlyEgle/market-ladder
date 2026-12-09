import datetime as dt
import fcntl
import subprocess
import unittest
from concurrent.futures import Future
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from market_ladder.core.locks import database_lock
from market_ladder.core.db import connect_sqlite, open_database
from market_ladder.paths import ROOT
from market_ladder.core.models import Bar
from market_ladder.sprite.store import open_store, write_bars
from market_ladder.review import details as review_details
from market_ladder.workbench.details import watch_stock_snapshot
from market_ladder.catalyst.store import write_scan
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.ifind import TOKEN_ENV
from market_ladder.workbench.server import ChartCache
from market_ladder.workbench.ifind_session import IFindSession


DAY = dt.date(2026, 12, 2)
STAMP = DAY.isoformat()
NEXT = "2026-12-03"


class WorkbenchTests(unittest.TestCase):
    def test_ifind_status_needs_current_credentials_even_after_a_success_today(self):
        session = IFindSession(None)
        now = dt.datetime.combine(DAY, dt.time(20), SHANGHAI)
        with TemporaryDirectory() as temp, closing(open_database(Path(temp)/"market.sqlite3")) as db:
            with patch.dict("os.environ", {TOKEN_ENV: " "}):
                self.assertEqual(session.status(db)["state"], "missing")
                write_scan(db, STAMP, "0850", "ifind", {"state": "ok", "rows": []}, now - dt.timedelta(days=1))
                write_scan(db, STAMP, "0905", "ifind", {"state": "error"}, now - dt.timedelta(minutes=5))
                self.assertFalse(session.status(db)["configured"])
                write_scan(db, NEXT, "manual", "ifind", {"state": "ok", "rows": []}, now)
                self.assertFalse(session.status(db)["configured"])
            with patch.dict("os.environ", {TOKEN_ENV: "env-key"}):
                self.assertTrue(session.status(db)["configured"])

    def test_on_demand_detail_reuses_local_fields_and_publishes_chart_before_feeds(self):
        symbol = "sz301666"
        stock = {"symbol":symbol, "code":"301666", "name":"大普微-UW"}
        close = {"name": stock["name"], "close":"30"}
        minute = [["0931", 30, 30, 500]]
        history = {"day":[[STAMP]], "week":[[STAMP]], "year":[[STAMP]], "adjustment":"2", "movingAverages":{"day":{}}}
        news = [{"title":"样例报道"}]
        saved = []
        with patch.object(review_details,"bao_connection"), patch.object(review_details,"financial_data",return_value=history) as chart,                 patch.object(review_details,"web_details",return_value=(symbol,{"announcements":[], "news":news})) as feeds:
            result = review_details.on_demand_detail(symbol,DAY,name=stock["name"],close_quote=close,
                existing={"intraday":minute}, save=saved.append)
        feeds.assert_called_once_with(stock,DAY,("announcements","news"))
        self.assertEqual(chart.call_args.args[-1],close)
        self.assertEqual(saved,[history,{"announcements":[],"news":news}])
        self.assertEqual((result["intraday"],result["announcements"],result["news"]),(minute,[],news))

    def test_watch_detail_hydrates_quote_and_archive_tags_and_preserves_saved_provider_data(self):
        with closing(open_database(Path(":memory:"))) as db:
            symbol = "sz301666"
            stock = {"symbol":symbol, "tags":[{"sector":"focus:手动自选"}]}
            entry = {"listed":True,"seatReports":[{"reason":"换手率","seats":[{"name":"机构专用"}]}]}
            session = {"observationQuotes":{symbol:{"name":"大普微-UW","close":"30","previous":"29","floatCap":"1200000000"}},
                       "membership":[{"name":"半导体","kind":"industry","symbols":[symbol]},
                                     {"name":"存储芯片","kind":"concept","symbols":[symbol]}],
                       "lhb":{"301666":entry}}
            meta = watch_stock_snapshot(db,stock,session,set())
            self.assertEqual((meta["close"],meta["floatCap"],meta["industry"]),(30,1_200_000_000,"半导体"))
            self.assertIn("concept:存储芯片",meta["groups"])
            self.assertIn("seatKey",meta["lhb"]["seatReports"][0]["seats"][0])
            review_details.save_stock_detail(db,STAMP,symbol,{"adjustment":"2","day":[[STAMP]],"news":[{"title":"已保存"}]})
            review_details.save_stock_detail(db,STAMP,symbol,{"day":[["2026-11-28"]],"news":None,"announcements":[]})
            saved = review_details.archived_detail(db,STAMP,symbol)
            self.assertEqual(saved["day"],[[STAMP]])
            self.assertEqual(saved["news"],[{"title":"已保存"}])
            self.assertEqual(saved["announcements"],[])

    def test_sqlite_settings_old_schema_and_real_only_upsert(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "market.sqlite3"
            with closing(connect_sqlite(path)) as db:
                db.execute("CREATE TABLE sprite_alert_jobs(id INTEGER PRIMARY KEY, day TEXT, stamp REAL, payload TEXT)")
            for factory in (connect_sqlite, open_database,open_store):
                with closing(factory(path)) as db:
                    self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone(),(15000,))
                    self.assertEqual(db.execute("PRAGMA synchronous").fetchone(),(1,))
            with closing(open_store(path)) as db:
                self.assertIn("priority",[row[1] for row in db.execute("PRAGMA table_info(sprite_alert_jobs)")])
                bar=Bar(600,10,11,10,11,4000,None,"腾讯分时")
                self.assertEqual(write_bars(db,"sh600000",1,[(STAMP,bar)]),1)
                self.assertEqual(write_bars(db,"sh600000",1,[(STAMP,bar)]),0)
                improved=Bar(600,10,11,10,11,4000,None,"通达信1分K")
                self.assertEqual(write_bars(db,"sh600000",1,[(STAMP,improved)]),1)
                self.assertEqual(write_bars(db,"sh600000",1,[(STAMP,bar)]),0)


    def test_intraday_ttl_and_historical_ttl_coexist(self):
        cache = ChartCache(ttl=300, live_ttl=18)
        wall = dt.datetime(2026,12,9,14,48,tzinfo=SHANGHAI)
        def fetch(day, elapsed, clock=wall):
            def submit(*key):
                f = Future()
                f.set_result({"minute":[key]})
                return f
            return cache.fetch(("sh600000",day), elapsed, submit, wall=clock)
        live, history = fetch("2026-12-09", 0), fetch("2026-12-08", 0)
        self.assertIs(live, fetch("2026-12-09", 17.9))
        self.assertIsNot(live, fetch("2026-12-09", 18))
        self.assertIs(history, fetch("2026-12-08", 299))
        self.assertIsNot(history, fetch("2026-12-08", 300))
        after_close = wall.replace(hour=15, minute=5)
        final = fetch("2026-12-09", 301, after_close)
        self.assertIs(final, fetch("2026-12-09", 600, after_close))

    def test_cache_bound_expiry_recovers_empty_and_avoids_queued_flood(self):
        cache = ChartCache(2,10)
        def submit(code,_):
            future=Future()
            if code != "pending":
                future.set_result([] if code=="empty" else [code])
            return future
        key=("a",STAMP)
        first=cache.fetch(key,0,submit)
        self.assertIs(cache.fetch(key,9,submit),first)
        self.assertIsNot(cache.fetch(key,10,submit),first)
        cache.fetch(("b",STAMP),11,submit)
        cache.fetch(("c",STAMP),12,submit)
        self.assertEqual(len(cache.entries),2)
        old=cache.fetch(("empty",NEXT),13,submit)
        self.assertIsNot(cache.fetch(("empty",NEXT),13.1,submit),old)
        self.assertTrue(all(key[1]==NEXT for key in cache.entries))
        cache=ChartCache(1)
        running=cache.fetch(("pending",STAMP),0,submit)
        self.assertIsNone(cache.fetch(("blocked",STAMP),1,submit))
        self.assertIs(cache.fetch(("pending",STAMP),2,submit),running)


    def test_lock_paths_are_shared_and_honor_a_running_legacy_process(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "market.sqlite3"
            legacy = path.with_suffix(".sprite.lock")
            with legacy.open("a") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError), database_lock(path, "sprite"):
                    self.fail("旧进程锁应阻止重复启动")
            with database_lock(path, "sprite"):
                self.assertTrue((path.parent / "locks/market.sprite.lock").is_file())
                with self.assertRaises(BlockingIOError), database_lock(path, "sprite"):
                    self.fail("新进程锁应阻止重复启动")
            with database_lock(path, "archive"):
                self.assertFalse(path.with_suffix(".archive.lock").exists())

    def test_shell_opens_on_deferred_and_holiday_but_not_other_error(self):
        root=ROOT
        with TemporaryDirectory() as directory:
            folder=Path(directory)
            launcher=folder/"update.command"
            # The absolute curl binary is replaced only inside the isolated fixture.
            launcher.write_text((root/"更新看板.command").read_text())
            shared = folder/"market_ladder"/"launch.zsh"
            shared.parent.mkdir()
            shared.write_text((root/"market_ladder"/"launch.zsh").read_text().replace("/usr/bin/curl","fake-health"))
            python=folder/".venv/bin/python"
            python.parent.mkdir(parents=True)
            script = {python:"#!/bin/sh\nexit 99\n",folder/"caffeinate":'#!/bin/sh\nexit "$CLOSE_CODE"\n',
                      folder/"fake-health":'#!/bin/sh\nprintf \'{"version":13}\'\n',
                      folder/"open":'#!/bin/sh\nprintf "opened"\n'}
            for file,code in script.items():
                file.write_text(code)
                file.chmod(0o755)
            (folder/"requirements.txt").touch()
            (folder/".venv/.market-ladder-ready").touch()
            for code,marker in ((75,"仍在核验"),(76,"非交易日"),(12,None)):
                result=subprocess.run(["/bin/zsh",str(launcher)],capture_output=True,text=True,env={
                    "PATH":f"{folder}:/usr/bin:/bin","MARKET_LADDER_PYTHON":str(python),"CLOSE_CODE":str(code)})
                self.assertEqual(result.returncode,0 if marker else code)
                if marker:
                    self.assertIn(marker,result.stdout)
                    self.assertIn("opened",result.stdout)
                else:
                    self.assertNotIn("opened",result.stdout)
