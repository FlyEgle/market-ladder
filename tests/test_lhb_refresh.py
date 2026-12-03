import datetime as dt
import json
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from market_ladder.core.db import open_database
from market_ladder.core.locks import database_lock
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.review import commands, lhb, pulse
from market_ladder.workbench import refresh

DAY = dt.date(2026, 12, 3)
STAMP = DAY.isoformat()
OPEN = {"state": "provisional", "day": STAMP}


def at(hour, minute):
    return dt.datetime.combine(DAY, dt.time(hour, minute), SHANGHAI)


def entry(name, checked):
    return {"name": name, "listed": True, "seatChecked": checked,
            "reports": [{"reason": "涨幅偏离", "multiday": False, "amount": 100}]}


def archived(rows=None, *, when=None, provisional=True):
    return {"date": STAMP, "captured": (when or at(15, 16)).isoformat(timespec="seconds"),
            "publishComplete": True, "provisional": provisional, "lhb": rows or {}}


class DisclosureTests(unittest.TestCase):
    def test_completeness_requires_both_markets_and_all_eligible_seats(self):
        cases = (
            ({}, {"expected": 0, "checked": 0, "complete": False}),
            ({"300001": entry("深市", True), "600002": entry("ST 警示", False)},
             {"expected": 1, "checked": 1, "complete": False}),
            ({"688001": entry("科创", True), "301002": entry("创业", False), "920003": entry("北交", False)},
             {"expected": 2, "checked": 1, "complete": False}),
            ({"688001": entry("科创", True), "301002": entry("创业", True), "600003": entry("手工排除", False)},
             {"expected": 2, "checked": 2, "complete": True}),
        )
        for rows, expected in cases:
            with self.subTest(rows=rows):
                self.assertEqual(lhb.seat_coverage(lhb.archive_lhb(archived(rows), {"600003"})), expected)

    def test_seat_limit_prioritizes_requested_symbols_and_counts_all_eligible_stocks(self):
        from adata.sentiment import alist

        codes = [str(600000 + n) for n in range(73)] + ["300001", "688001"]
        daily = Mock()
        daily.to_dict.return_value = [
            {"trade_date": STAMP, "stock_code": code, "short_name": code, "reason": "涨幅偏离"}
            for code in codes
        ] + [
            {"trade_date": STAMP, "stock_code": code, "short_name": name, "reason": "涨幅偏离"}
            for code, name in (("600100", "ST 测试"), ("920001", "北交"), ("600101", "排除"))
        ]
        detail = Mock()
        detail.to_dict.return_value = [
            {"trade_date": STAMP, "reason": "涨幅偏离", "operate_name": "机构专用", "a_net_amount": 10}
        ]
        with (patch.object(alist.AList, "list_a_list_daily", return_value=daily),
              patch.object(alist.AList, "get_a_list_info", return_value=detail) as fetch,
              patch.object(lhb.ThreadPoolExecutor, "map", lambda _, func, candidates: map(func, candidates))):
            rows, issue = lhb.leaderboard(DAY, ["688001", "300001", "920001", "688001"], excluded={"600101"})
        self.assertIsNone(issue)
        requested = [call.args[0] for call in fetch.call_args_list]
        self.assertEqual(requested[:2], ["688001", "300001"])
        self.assertEqual(set(requested), {"688001", "300001", *codes[:68]})
        eligible = lhb.eligible_lhb(rows, {"600101"})
        self.assertEqual(lhb.seat_coverage(eligible), {"expected": 75, "checked": 70, "complete": False})

    def test_later_exchange_batch_keeps_earlier_verified_records_and_clears_gap(self):
        from market_ladder.review.lhb import DISCLOSURE_PENDING

        shenzhen = entry("示例深股", True)
        shanghai = entry("示例沪股", True)
        with closing(open_database(":memory:")) as db, db:
            db.execute("INSERT INTO session VALUES(?,?)", (STAMP, json.dumps(archived({"300001": shenzhen}))))
            initial = {"date": STAMP, "stocks": [], "membership": [], "observationQuotes": {}, "coverage": {"expected": 0},
                       "issues": [{"label": DISCLOSURE_PENDING, "count": None}], "sources": {}}
            with (patch.object(pulse, "leaderboard", return_value=({"688001": shanghai}, None)) as fetch,
                  patch.object(pulse, "risks", return_value={}), patch.object(pulse, "index_archive", return_value={}),
                  patch.object(pulse, "market_pulse", return_value={"change": 0})):
                result = pulse.enrich_review(db, initial, Mock(), None, {"600010"})
        self.assertEqual(fetch.call_args.kwargs["previous"], {"300001": shenzhen})
        self.assertEqual(fetch.call_args.kwargs["excluded"], {"600010"})
        self.assertEqual(set(result["lhb"]), {"300001", "688001"})
        self.assertNotIn(DISCLOSURE_PENDING, [item["label"] for item in result["issues"]])
        self.assertEqual(lhb.merge_lhb({"300001": shenzhen}, {"300001": entry("更新名称", False)})["300001"],
                         entry("更新名称", True))

    def test_partial_listing_marks_issue_and_counts_the_complete_denominator(self):
        with (closing(open_database(":memory:")) as db,
              patch.object(pulse, "leaderboard", return_value=({"300001": entry("深股", False)}, None)),
              patch.object(pulse, "risks", return_value={}), patch.object(pulse, "index_archive", return_value={}),
              patch.object(pulse, "market_pulse", return_value={"change": 0})):
            initial = {"date": STAMP, "stocks": [], "membership": [], "observationQuotes": {}, "coverage": {"expected": 0},
                       "issues": [], "sources": {}}
            result = pulse.enrich_review(db, initial, Mock(), None, set())
        labels = [item["label"] for item in result["issues"]]
        self.assertIn(lhb.DISCLOSURE_PENDING, labels)
        self.assertIn("龙虎榜席位已核 0/1", labels)


class RefreshTests(unittest.TestCase):
    def test_incomplete_provisional_archive_checks_both_windows_independently(self):
        edition = archived({"300001": entry("先披露深市", True)})
        plan = lambda now, attempted=None, retry=None, current=edition: refresh.scheduled_job(
            now, current, OPEN, retry, attempted, set())
        self.assertIsNone(plan(at(16, 34)))
        self.assertEqual(plan(at(16, 35), retry=at(17, 30)), ("lhb", at(16, 35)))
        self.assertIsNone(plan(at(16, 45), attempted=at(16, 35)))
        self.assertEqual(plan(at(17, 0), attempted=at(16, 35)), ("lhb", at(17, 0)))
        self.assertIsNone(plan(at(17, 5), current=archived(edition["lhb"], when=at(17, 1))))
        self.assertIsNone(plan(at(17, 5), current=archived({"300001": entry("深市", True),
                                                          "688001": entry("沪市", True)})))
        self.assertEqual(plan(at(17, 30)), ("verify", None))
        self.assertIsNone(plan(at(17, 31), retry=at(17, 45)))
        self.assertIsNone(plan(at(17, 31), current=archived(provisional=False)))

    def test_external_archive_lock_waits_and_status_exposes_new_captured_time(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "market.sqlite3"
            with closing(open_database(path)) as db:
                old = archived()
                newer = archived(when=at(16, 39))
                with db:
                    db.execute("INSERT INTO session VALUES(?,?)", (STAMP, json.dumps(old)))
                controller = refresh.ArchiveRefresh(path, Event(), Mock(), automatic=True)
                self.assertEqual(controller.status(at(16, 34))["archivedAt"], old["captured"])
                with database_lock(path, "archive"):
                    accepted, status = controller.start(now=at(16, 38))
                    self.assertEqual((accepted["state"], status), ("busy", 202))
                    self.assertIn("完成后自动更新页面", accepted["message"])
                    self.assertNotIn("nextRetry", controller.status(at(16, 39)))
                    with db:
                        db.execute("UPDATE session SET payload=? WHERE day=?", (json.dumps(newer), STAMP))
                    self.assertEqual(controller.status(at(16, 39))["state"], "busy")
                settled = controller.status(at(16, 39))
                self.assertEqual((settled["state"], settled["archivedAt"]), ("provisional", newer["captured"]))

    def test_child_lock_race_preserves_busy_state_and_allows_the_same_slot_after_release(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "market.sqlite3"
            controller = refresh.ArchiveRefresh(path, Event(), Mock(), automatic=True)
            slot = at(16, 35)
            controller.lhb_attempted = slot

            def busy(command, **_):
                progress = Path(command[command.index("--progress-file") + 1])
                progress.write_text(json.dumps({"message": "已有归档任务运行", "reason": "archive_busy"}))
                raise subprocess.CalledProcessError(75, command)

            with patch.object(refresh.subprocess, "run", side_effect=busy) as run:
                controller.run(slot, "lhb", slot, "existing")
            self.assertIn("--skip-push", run.call_args.args[0])
            self.assertEqual(controller.state["state"], "busy")
            self.assertIsNone(controller.lhb_attempted)
            self.assertIsNone(controller.retry)

    def test_details_background_writes_while_main_lock_is_held_and_skips_offline_render(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "market.sqlite3"
            with closing(open_database(path)):
                pass
            document = {"date": STAMP}

            def details(db, _session, **_options):
                with db:
                    db.execute("INSERT INTO detail VALUES(?,?,?)", (STAMP, "sh600000", "{}"))

            with (database_lock(path, "archive"),
                  patch.object(commands, "run_command", return_value=(document, {})),
                  patch("market_ladder.review.details.extend_details", side_effect=details),
                  patch.object(commands, "render") as render):
                commands.main(["details", "--db", str(path), "--day", STAMP, "--db-only"])
            render.assert_not_called()
            with closing(open_database(path)) as db:
                self.assertEqual(db.execute("SELECT symbol FROM detail").fetchall(), [("sh600000",)])

            controller = refresh.ArchiveRefresh(path, Event(), Mock(), automatic=True)
            with patch.object(refresh.subprocess, "run") as run:
                controller.run_details(STAMP)
            self.assertIn("--db-only", run.call_args.args[0])
            self.assertNotIn("--output", run.call_args.args[0])
