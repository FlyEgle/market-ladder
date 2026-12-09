import datetime as dt
import json
import subprocess
import sys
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
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "market.sqlite3"
        self.db = open_database(self.path)
        self.addCleanup(self.db.close)
        self.controller = refresh.ArchiveRefresh(self.path, Event(), Mock(), automatic=True)

    def save(self, day, archive):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO session VALUES(?,?)", (day, json.dumps(archive)))

    def tick(self, now):
        with patch.object(refresh, "Thread") as thread:
            self.controller.start(now=now, automatic=True)
        if thread.called:
            self.controller.run(*thread.call_args.kwargs["args"])

    def close_cache(self, day):
        path = self.path.parent / "provider" / f"tencent-close-{day}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"sh600000": {"stamp": day.replace("-", "")+"150001", "close": "10.27"}}))
        return path

    def test_legacy_archives_are_published_even_without_the_new_flags(self):
        old = "2026-11-30"
        for fields in ({}, {"publishComplete": None, "provisional": None}):
            self.save(old, fields)
            self.assertTrue(self.controller.archived_edition(old)["published"])
            self.assertEqual(refresh.targets(self.db, at(16, 0)), [STAMP])
            self.close_cache(old)
            self.assertEqual(refresh.targets(self.db, at(16, 0)), [STAMP])
        for pending in ({"publishComplete": 0}, {"issues": [{"label": lhb.DISCLOSURE_PENDING}]}):
            self.save(old, pending)
            self.assertEqual(refresh.targets(self.db, at(16, 0)), [STAMP, old])

    def test_missing_or_invalid_historical_cache_never_probes_and_is_rechecked_after_import(self):
        old = "2026-12-02"
        self.save(old, archived(provisional=True))
        cache = self.path.parent / "provider" / f"tencent-close-{old}.json"
        cache.parent.mkdir()
        morning = at(9, 0)
        with patch.object(refresh, "Thread") as thread, patch.object(refresh, "probe") as probe:
            for content in (None, "", "{}", "[]", "broken", '{"sh600000":{"stamp":"20261203150000","close":10}}',
                            '{"sh600000":{"stamp":"20261202110000","close":10}}'):
                if content is not None:
                    cache.write_text(content)
                self.assertEqual(refresh.targets(self.db, morning), [])
                for _ in range(2):
                    self.controller.start(now=morning, automatic=True)
                    self.assertFalse(self.controller.status(morning).get("historical"))
            thread.assert_not_called()
            probe.assert_not_called()
        self.close_cache(old)
        with patch.object(refresh, "probe", return_value=(True,"")), patch.object(refresh, "run_logged") as child:
            self.tick(morning)
        cmd = child.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--day")+1], old)
        self.assertIn("--verify-close", cmd)
        self.assertIn("--skip-push", cmd)

    def test_after_close_today_runs_first_and_lost_historical_cache_cannot_mask_today(self):
        old = "2026-12-02"
        self.save(old, archived(provisional=True))
        self.save(STAMP, archived(provisional=True))
        cache = self.close_cache(old)
        with patch.object(refresh, "probe", return_value=(False,"等待当日日线")), patch.object(refresh, "run_logged") as child:
            self.tick(at(15, 20))
            status = self.controller.status(at(15, 20))
            self.assertEqual((status["day"], status["state"]), (STAMP, "deferred"))
            child.assert_not_called()
            self.tick(at(15, 21))  # Today's backoff permits a different repairable day to run.
            self.assertEqual(self.controller.status(at(15, 21))["day"],old)
            cache.unlink()
            self.assertEqual(self.controller.status(at(15, 21))["day"],STAMP)
            self.assertEqual(self.controller.status(at(15, 21))["message"],status["message"])

    def test_cache_removed_during_probe_does_not_start_full_repair(self):
        old = "2026-12-02"
        self.save(old, archived())
        path = self.close_cache(old)
        def ready(*args):
            path.unlink()
            return True, ""
        with patch.object(refresh, "probe", side_effect=ready), patch.object(refresh, "run_logged") as child:
            self.tick(at(9, 5))
            child.assert_not_called()
            self.assertEqual(self.controller.status(at(9, 5))["state"],"idle")

    def test_late_evening_midnight_and_weekend_repair_unfinished_archives(self):
        for when in (at(22, 15), at(0, 3) + dt.timedelta(days=1), at(9, 12) + dt.timedelta(days=2)):
            with self.subTest(when=when):
                self.controller = refresh.ArchiveRefresh(self.path, Event(), Mock(), automatic=True)
                target = "2026-12-02"
                self.close_cache(target)
                self.save(STAMP, archived({"300001": entry("深", True), "600001": entry("沪", True)}, provisional=False))
                archive = archived(provisional=when.hour != 9)
                archive["publishComplete"] = when.hour != 9
                self.save(target, archive)
                with patch.object(refresh, "probe", return_value=(True, "")), patch.object(refresh, "run_logged") as child:
                    self.tick(when)
                cmd = child.call_args.args[0]
                self.assertEqual(cmd[cmd.index("--day")+1], target)
                self.assertIn("--verify-close", cmd)
                self.assertIn("--skip-push", cmd)
                self.assertTrue(self.controller.status(when)["historical"])

    def test_probes_backoff_without_errors_then_verify_as_soon_as_observed(self):
        self.save(STAMP, archived())
        now = at(15, 1)
        with patch.object(refresh, "probe", return_value=(False, "上游尚未披露")) as check, patch.object(refresh, "run_logged") as child:
            for n, minutes in enumerate([5, 15, 30, 60, 60], 1):
                self.tick(now)
                status = self.controller.status(now)
                self.assertEqual(status["state"], "deferred")
                self.assertNotIn("error", status)
                due = dt.datetime.fromisoformat(status["nextRetry"])
                self.assertAlmostEqual((due-now).total_seconds(), minutes * 60, delta=1)
                self.tick(due-dt.timedelta(seconds=1))
                self.assertEqual(check.call_count, n*2)
                now = due + dt.timedelta(seconds=1)
            child.assert_not_called()
            check.return_value = (True, "")
            self.tick(now)
            self.assertIn("--verify-close", child.call_args.args[0])

    def test_final_with_incomplete_seats_still_probes_and_complete_archive_stops(self):
        self.save(STAMP, archived({"300001": entry("测试", False)}, provisional=False))
        with patch.object(refresh, "probe", return_value=(True, "")) as check, patch.object(refresh, "run_logged") as child:
            self.tick(at(22, 15))
            self.assertEqual(check.call_args.args, ("龙虎榜", STAMP))
            self.assertIn("--skip-push", child.call_args.args[0])
            self.save(STAMP, archived({"300001": entry("深", True), "600001": entry("沪", True)},
                                      provisional=False, when=at(22, 16)))
            self.tick(at(22, 17))
            self.assertEqual(child.call_count, 1)
            self.assertEqual(check.call_count, 1)

    def test_sleep_resets_backoff_and_leaves_network_grace_period(self):
        self.controller.backoff[STAMP] = (4, at(23, 0), {})
        with patch.object(self.controller, "start") as start:
            self.controller.tick(at(19, 0), 100)
            self.controller.tick(at(20, 0), 110)
            self.controller.tick(at(20, 0) + dt.timedelta(seconds=29), 139)
            self.assertEqual(start.call_count, 1)
            self.assertFalse(self.controller.backoff)
            self.controller.tick(at(20, 0) + dt.timedelta(seconds=30), 140)
            self.assertEqual(start.call_count, 2)

    def test_deferred_history_does_not_starve_todays_close_or_run_before_close(self):
        self.save("2026-12-02", archived())
        self.close_cache("2026-12-02")
        with patch.object(refresh, "probe", return_value=(False, "等待日线")), patch.object(refresh, "run_logged") as child:
            self.tick(at(14, 59))
            self.tick(at(14, 59))
            child.assert_not_called()
            self.tick(at(15, 0))
            cmd = child.call_args.args[0]
            self.assertEqual(cmd[cmd.index("--day")+1], STAMP)
            self.assertNotIn("--verify-close", cmd)
            self.assertNotIn("--skip-push", cmd)

    def test_real_child_streams_and_timeout_are_logged_with_specific_status(self):
        from market_ladder.workbench.archive_logs import run_logged
        for script, reason in (("import sys; print('out'); print('bad data',file=sys.stderr); sys.exit(9)", "child_exit"),
                               ("import time; print('before timeout'); time.sleep(8)", "timeout")):
            with self.subTest(reason=reason):
                def run(command, cwd, log, timeout):
                    run_logged([sys.executable, "-u", "-c", script], cwd, log, 0.4)
                with patch.object(refresh, "run_logged", side_effect=run):
                    self.controller.run(at(15, 10), STAMP, {})
                status = self.controller.status(at(15, 12))
                self.assertEqual(status["reason"], reason)
                self.assertIn("bad data" if reason == "child_exit" else "before timeout", status["error"])
                output = Path(status["logPath"]).read_text()
                self.assertIn("[stdout] out", output)
                self.assertIn("[stderr] bad data", output)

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

    def test_child_lock_race_preserves_busy_state_and_can_retry_after_release(self):
        def busy(command, *_args, **_options):
            progress = Path(command[command.index("--progress-file") + 1])
            progress.write_text(json.dumps({"message": "已有归档任务运行", "reason": "archive_busy"}))
            raise subprocess.CalledProcessError(75, command)
        with patch.object(refresh, "run_logged", side_effect=busy):
            self.controller.run(at(16, 35), STAMP, {})
        self.assertEqual(self.controller.state["state"], "busy")
        self.assertFalse(self.controller.backoff)
        self.assertEqual(self.controller.status(at(16, 36))["state"], "waiting")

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
            with patch.object(refresh, "run_logged") as run:
                controller.run_details(STAMP)
            self.assertIn("--db-only", run.call_args.args[0])
            self.assertNotIn("--output", run.call_args.args[0])


class ReadinessTests(unittest.TestCase):
    def test_bao_requires_target_dates_positive_close_and_releases_connection(self):
        from market_ladder.workbench import readiness
        with (patch.object(readiness, "bao_connection") as connect,
              patch.object(readiness, "day_history") as query):
            for rows, expected in (({}, False), ({"2026-12-02": {"close": "12"}}, False),
                                   ({STAMP: {"close": "NaN"}}, False), ({STAMP: {"close": "12.34"}}, True)):
                query.return_value = rows
                self.assertIs(readiness.bao_ready(STAMP), expected)
                query.assert_called_with(connect.return_value, "sh600000", DAY, DAY)
            self.assertEqual(connect.return_value.logout.call_count, 4)

    def test_lhb_reports_only_new_eligible_names_or_actual_unchecked_seat_evidence(self):
        from adata.sentiment import alist
        from market_ladder.workbench.readiness import lhb_ready
        with patch.object(alist, "AList") as provider:
            sdk = provider.return_value
            sdk.list_a_list_daily.return_value.to_dict.return_value = [
                {"trade_date": STAMP, "short_name": "沪股", "stock_code": "600001"},
                {"trade_date": STAMP, "short_name": "深股", "stock_code": "300001"},
                {"trade_date": "2026-12-02", "short_name": "旧榜", "stock_code": "300002"}]
            self.assertTrue(lhb_ready(STAMP, {"600001": True}, [], 0))
            self.assertFalse(lhb_ready(STAMP, {"600001": True}, ["300001"], 0))
            sdk.get_a_list_info.assert_not_called()
            known = {"300001": False, "600001": False}
            sdk.get_a_list_info.return_value.to_dict.return_value = []
            self.assertFalse(lhb_ready(STAMP, known, [], 0))
            sdk.get_a_list_info.assert_called_with("300001", STAMP)
            sdk.get_a_list_info.return_value.to_dict.return_value = [
                {"trade_date": STAMP, "operate_name": "机构专用", "a_net_amount": 10}]
            self.assertTrue(lhb_ready(STAMP, known, [], 1))
            sdk.get_a_list_info.assert_called_with("600001", STAMP)

    def test_historical_quote_gap_does_not_scan_todays_market_to_fill_older_date(self):
        from market_ladder.review import close_inputs
        with TemporaryDirectory() as folder, patch.object(close_inputs, "fetch_quotes") as upstream:
            upstream.return_value = {"sh600000": {"stamp": "20261208150001"}}
            self.assertEqual(close_inputs.close_snapshot(Path(folder), {"sh600000", "sz300001"}, DAY), {})
            upstream.assert_called_once_with(["sh600000"])

    def test_network_fault_is_deferred_and_local_error_propagates(self):
        for error, expected in ((ConnectionResetError("连接中断"), commands.ArchiveDeferred),
                                (RuntimeError("BaoStock 10002007: 网络接收错误"), commands.ArchiveDeferred),
                                (ValueError("归档结构损坏"), ValueError)):
            with TemporaryDirectory() as folder, patch.object(commands, "run_command", side_effect=error):
                progress = Path(folder) / "progress.json"
                with self.assertRaises(expected):
                    commands.main(["refresh", "--db", str(Path(folder) / "market.sqlite3"),
                                   "--progress-file", str(progress)])
                if expected == commands.ArchiveDeferred:
                    self.assertIn(str(error), json.loads(progress.read_text())["message"])

    def test_workbench_root_log_handler_rotates_and_is_removed_after_shutdown(self):
        import logging
        from market_ladder.workbench.archive_logs import file_log
        with TemporaryDirectory() as folder:
            path = Path(folder) / "logs" / "workbench-8766.log"
            log = logging.getLogger()
            previous = log.handlers[:]
            with file_log(path, root=True):
                log.warning("运行验证")
                handler = log.handlers[-1]
                handler.maxBytes = 8
                log.warning("完成验证")
            self.assertEqual(log.handlers, previous)
            self.assertIn("运行验证", path.with_suffix(".log.1").read_text())
            self.assertIn("完成验证", path.read_text())
