import datetime as dt
import fcntl
import subprocess
import unittest
from concurrent.futures import Future
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from market_ladder.core.locks import database_lock
from market_ladder.core.db import connect_sqlite, open_database
from market_ladder.paths import ROOT
from market_ladder.core.models import Bar
from market_ladder.sprite.store import open_store, write_bars
from market_ladder.workbench.server import ChartCache


DAY = dt.date(2026, 12, 2)
STAMP = DAY.isoformat()
NEXT = "2026-12-03"


class WorkbenchTests(unittest.TestCase):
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
                      folder/"fake-health":'#!/bin/sh\nprintf \'{"version":10}\'\n',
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
