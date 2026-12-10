import datetime as dt
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from market_ladder.core.db import open_database
from market_ladder.core.models import Bar, IndexQuote, Snapshot
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.sprite import runner, tick_writer
from market_ladder.sprite.resonance import INDEX
from market_ladder.sprite.store import index_record, tick_record, write_frames
from market_ladder.workbench.details import local_minutes
from market_ladder.workbench.series import series

DAY = "2026-12-10"
SYMBOL = "sh600000"
START = dt.datetime.fromisoformat(DAY+"T10:00:00").replace(tzinfo=SHANGHAI).timestamp()


def frame(offset):
    point = Snapshot(SYMBOL, START+offset, 10+offset, 100000+offset, 10000, 12, "通达信")
    index = IndexQuote(START+offset, 12000+offset, 10000+offset, 12000, "腾讯")
    return [tick_record(DAY, point)], index_record(DAY, index)


class TickWriterTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "market.sqlite3"
        self.db = self.enterContext(closing(open_database(self.path)))

    def records(self):
        return [self.db.execute(f"SELECT stamp FROM {table} ORDER BY stamp").fetchall()
                for table in ("sprite_ticks", "sprite_index")]

    def test_before_commit_http_chart_layers_match_durable_result_even_without_minute_anchor(self):
        writer = tick_writer.TickWriter(self.path, interval=30)
        self.addCleanup(writer.close)
        writer.submit(*frame(1))
        writer.submit(*frame(3))
        overlay = writer.overlay({})
        self.assertEqual(self.records(), [[], []])
        def charts(memory):
            chart = series(self.db, DAY, SYMBOL, [], now=START+4, live_minute=memory.get(SYMBOL),
                           pending_index=memory.get(INDEX, ()))
            detail = local_minutes(self.db, SYMBOL, DAY, now=START+4, partial=memory.get(SYMBOL))
            return chart, detail
        before = charts(overlay)
        self.assertEqual(before[0]["ticks"][-1][1], 13)
        self.assertEqual(before[1][-1][1], 13)
        self.assertAlmostEqual(before[0]["index"][-1][1], .025)
        writer.flush()
        self.assertEqual(before, charts(overlay))  # reader captured the old view across a commit
        self.assertEqual(before, charts({}))
        self.assertEqual(writer.overlay({}), {})

    def test_graceful_close_drains_final_partial_batch_before_restart(self):
        writer = tick_writer.TickWriter(self.path, interval=60)
        for offset in (1, 2, 3):
            writer.submit(*frame(offset))
        self.assertEqual(self.records(), [[], []])
        writer.close()
        writer.close()
        self.assertFalse(writer._thread.is_alive())
        expected = [(START+n,) for n in (1,2,3)]
        self.assertEqual(self.records(), [expected, expected])

    def test_bounded_backpressure_includes_active_transaction_without_dropping_frames(self):
        entered, release, submitted, started = (threading.Event() for _ in range(4))
        def blocked(db, frames):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("writer test gate timed out")
            write_frames(db, frames)

        with patch.object(tick_writer, "write_frames", side_effect=blocked):
            writer = tick_writer.TickWriter(self.path, capacity=1, interval=0)
            def produce():
                started.set()
                writer.submit(*frame(2))
                submitted.set()
            writer.submit(*frame(1))
            producer = threading.Thread(target=produce)
            try:
                self.assertTrue(entered.wait(1))
                producer.start()
                self.assertTrue(started.wait(1))
                self.assertFalse(submitted.wait(.05))
                self.assertEqual(len(writer.overlay({})[SYMBOL]["_ticks"]), 1)
            finally:
                release.set()
                producer.join(2)
                writer.close()
        self.assertTrue(submitted.is_set())
        self.assertEqual(self.records(), [[(START+1,), (START+2,)]]*2)

    def test_failed_transaction_rolls_back_and_replays_once_before_sync_fallback(self):
        def fail_worker(db, frames):
            write_frames(db, frames)
            if threading.current_thread().name == "sprite-ticks":
                raise sqlite3.OperationalError("simulated commit failure")
        with self.assertLogs("sprite", level="ERROR"), patch.object(tick_writer, "write_frames", side_effect=fail_worker):
            writer = tick_writer.TickWriter(self.path, capacity=1)
            try:
                writer.submit(*frame(1))
                writer.submit(*frame(2))
            finally:
                writer.close()
        self.assertEqual(self.records(), [[(START+1,), (START+2,)]]*2)

    def test_runner_signal_frame_commits_bar_event_jobs_and_preceding_ticks_before_sse(self):
        self.db.execute("INSERT INTO sprite_sessions VALUES(?)", (DAY,))
        self.db.commit()
        stock = dict(symbol=SYMBOL, code=SYMBOL[2:], name="测试", tags=[], close=10.)
        pool = dict(sourceDate="2026-12-09", issues=[], sectors=[], stocks=[stock])
        args = SimpleNamespace(day=dt.date.fromisoformat(DAY), db=self.path, source="tencent",
                               tdx=None, seconds=6, output=None, send=False)
        seen = []
        class View(list):
            def notify(view):
                rows = self.db.execute("SELECT COUNT(*) FROM sprite_ticks").fetchone()[0]
                if view[0]["events"]:
                    seen.append((rows, *(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                                         for table in ("sprite_bars","sprite_events","sprite_alert_jobs","sprite_index"))))
        feed = runner.QuotesFeed([stock], source="tencent")
        clock = Mock(wraps=dt.datetime)
        clock.now.return_value = dt.datetime.fromtimestamp(START, SHANGHAI)
        elapsed = [0.]
        def poll():
            offset = elapsed[0]
            feed.index = IndexQuote(START+offset,12000,100+offset,12000,"腾讯")
            return [Snapshot(SYMBOL,START+offset,10,100+offset,10,11,"腾讯")]
        bar = Bar(600,10,10,10,10,50,5,"本地采样")
        event = {"symbol":SYMBOL,"time":START+3,"kind":"半路点火"}
        with (patch.object(runner, "QuotesFeed", return_value=feed), patch.object(feed,"poll",side_effect=poll),
              patch.object(runner.Tape,"ingest",side_effect=[(None,[]),(bar,[event])]),
              patch.object(runner,"TickWriter",side_effect=lambda path: tick_writer.TickWriter(path,interval=60)),
              patch.object(runner,"AlertWorker"), patch.object(runner,"warm_references"),
              patch.object(runner.dt,"datetime",clock),
              patch.object(runner.time,"monotonic",side_effect=lambda: elapsed[0]),
              patch.object(runner.time,"sleep",side_effect=lambda delay: elapsed.__setitem__(0,elapsed[0]+delay))):
            runner.run(self.db, args, pool, view=View([{}]))
        self.assertEqual(seen, [(2,1,1,1,2)])

    def test_sigterm_runs_production_cleanup_and_flushes_last_ordinary_frame(self):
        script = """
import os, signal, sys
from market_ladder.sprite.commands import terminate_as_interrupt
from market_ladder.sprite.tick_writer import TickWriter
with terminate_as_interrupt():
    w = TickWriter(sys.argv[1], interval=60)
    try:
        w.submit([('2026-12-10','sh600000',1234,'test',10,100,10,11,1234,None)], None)
        os.kill(os.getpid(), signal.SIGTERM)
    except KeyboardInterrupt:
        pass
    finally:
        w.close()
"""
        subprocess.run([sys.executable, "-c", script, str(self.path)], check=True, timeout=8)
        self.assertEqual(self.records(), [[(1234,)], []])
