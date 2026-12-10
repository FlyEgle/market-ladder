"""The archive never waits for the observation feed; the web and CLI share one flight."""
import datetime as dt
import json
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.workbench import qualification_jobs as jobs


class ClosingObservations(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "market.db"
        self.now = dt.datetime.now(SHANGHAI).replace(hour=17)
        self.day = self.now.date().isoformat()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE session(day TEXT PRIMARY KEY, payload TEXT)")
            db.execute("INSERT INTO session VALUES(?,?)", (self.day, '{"provisional":false}'))

    def test_market_window_and_historical_repairs(self):
        self.assertTrue(jobs.can_collect(self.day, self.now))
        self.assertFalse(jobs.can_collect(self.day, self.now.replace(hour=10)))
        yesterday = (self.now.date() - dt.timedelta(days=1)).isoformat()
        with patch.object(jobs.subprocess, "Popen") as child:
            jobs.after_archive(self.path, yesterday)
            child.assert_not_called()
        with self.assertRaisesRegex(ValueError, "当日"):
            jobs.start(self.path, yesterday, background=False, now=self.now)

    def test_archive_handoff_has_separate_stdio_and_handles_spawn_error(self):
        with patch.object(jobs, "can_collect", return_value=True), patch.object(jobs.subprocess, "Popen") as child:
            jobs.after_archive(self.path, self.day)
            args, kwargs = child.call_args
            self.assertIn("qualification-collect", args[0])
            self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
            self.assertTrue(kwargs["start_new_session"])
            self.assertTrue(Path(kwargs["stdout"].name).is_file())
            child.side_effect = OSError("launch unavailable")
            with self.assertLogs(jobs.LOG, "WARNING"):
                jobs.after_archive(self.path, self.day)

    def test_status_and_cross_caller_single_flight(self):
        running, release = threading.Event(), threading.Event()
        def sample(*_):
            running.set()
            release.wait(5)
            return {"members": 1, "warnings": []}
        with patch("market_ladder.feeds.qualification_obs.collect_day", side_effect=sample) as collect:
            self.assertEqual(jobs.start(self.path, self.day, now=self.now)["state"], "running")
            try:
                self.assertTrue(running.wait(5))
                self.assertEqual(jobs.start(self.path, self.day, now=self.now, background=False)["state"], "running")
                self.assertEqual(jobs.status(self.path)["state"], "running")
            finally:
                release.set()
                with jobs.database_lock(self.path, jobs.LOCK, blocking=True):
                    pass
            self.assertEqual(jobs.status(self.path)["state"], "done")
            again = jobs.start(self.path, self.day, automatic=True, now=self.now, background=False)
            self.assertEqual(again["result"]["members"], 1)
            collect.assert_called_once()

    def test_interrupted_batch_status(self):
        jobs._save(self.path, {"state":"running", "day":self.day})
        self.assertEqual(jobs.status(self.path)["state"], "error")
