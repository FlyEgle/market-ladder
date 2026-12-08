"""Schedule close archives and expose their progress to the workbench."""

import datetime as dt
import json
import logging
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread

from market_ladder.catalyst.manual import trading_day
from market_ladder.core.db import connect_sqlite
from market_ladder.core.locks import database_lock
from market_ladder.core.settings import read_excluded_codes
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.paths import DATABASE, EXCLUDED_STOCKS, ROOT
from market_ladder.review.lhb import archive_lhb, seat_coverage

LOG = logging.getLogger("workbench")
CLOSE_START = dt.time(15, 15)
CLOSE_VERIFY = dt.time(17, 30)
CLOSE_STOP = dt.time(22)
LHB_SLOTS = (dt.time(16, 35), dt.time(17))
BUSY_MESSAGE = "后台正在归档，完成后自动更新页面"


def at_time(now, wall):
    return dt.datetime.combine(now.date(), wall, now.tzinfo)


def lhb_slot(now, edition, attempted, excluded):
    """Return the current disclosure window when this edition still needs it."""
    slot = next((at_time(now, wall) for wall in reversed(LHB_SLOTS) if wall <= now.time()), None)
    captured = edition.get("captured")
    if slot is None or slot == attempted:
        return None
    if captured:
        stamp = dt.datetime.fromisoformat(captured)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=SHANGHAI)
        if stamp >= slot:
            return None
    return slot if not seat_coverage(archive_lhb(edition, excluded))["complete"] else None


def scheduled_job(now, edition, state, retry, attempted, excluded):
    if now.weekday() >= 5 or not CLOSE_START <= now.time() < CLOSE_STOP:
        return None
    if state["state"] in ("running", "busy", "skipped"):
        return None
    if not edition.get("publishComplete"):
        return ("close", None) if retry is None or now >= retry else None
    if not edition.get("provisional"):
        return None
    if now.time() >= CLOSE_VERIFY:
        return ("verify", None) if retry is None or now >= retry else None
    slot = lhb_slot(now, edition, attempted, excluded)
    return ("lhb", slot) if slot is not None else None


def archive_is_busy(path):
    try:
        with database_lock(path, "archive"):
            return False
    except BlockingIOError:
        return True


def previous_target(db, today):
    """Prefer a known unfinished edition, otherwise use the exchange calendar when available."""
    pending = db.execute("""SELECT day FROM session WHERE day < ? AND json_extract(payload,'$.provisional')=1
                            ORDER BY day DESC LIMIT 1""",(today.isoformat(),)).fetchone()
    if pending:
        return pending[0]
    first,last = db.execute("SELECT MIN(day),MAX(day) FROM sprite_sessions").fetchone()
    day = today - dt.timedelta(days=1)
    while True:
        stamp = day.isoformat()
        if day.weekday() < 5:
            known = trading_day(db, stamp)
            if known is None and first and first <= stamp <= last:
                known = bool(db.execute("SELECT 1 FROM sprite_sessions WHERE day=?", (stamp,)).fetchone())
            if known is not False:
                return stamp
        day -= dt.timedelta(days=1)


class ArchiveRefresh:
    def __init__(self, path, stop, details_worker, *, automatic):
        self.path = path.resolve()
        self.stop = stop
        self.details_worker = details_worker
        self.automatic = automatic
        self.gate = Lock()
        self.state = {"state": "idle"}
        self.progress_file = None
        self.retry = None
        self.lhb_attempted = None
        self.details_jobs = {}

    def archived_edition(self, day):
        try:
            with closing(connect_sqlite(self.path)) as db:
                row = db.execute("SELECT payload FROM session WHERE day=?", (day,)).fetchone()
            return json.loads(row[0]) if row else {}
        except (sqlite3.Error, ValueError):
            return {}

    def progress(self):
        if self.progress_file is None:
            return {}
        try:
            return json.loads(self.progress_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def current(self, now):
        """Read or settle the coordinator state while holding the gate."""
        day = now.date().isoformat()
        if self.state.get("requestDate", self.state.get("day")) != day and self.state["state"] != "running":
            self.state = {"state": "idle"}
            self.retry = None
        request_day = day
        day = self.state.get("day", day)
        edition = self.archived_edition(day)
        if self.state["state"] == "busy" and not archive_is_busy(self.path):
            edition = self.archived_edition(day)
            if edition.get("captured") and edition["captured"] != self.state.get("archivedBefore"):
                self.state = {"state": "provisional" if edition.get("provisional") else "done",
                              "day": day, "message": "后台归档已更新"}
            else:
                self.state = {"state": "waiting", "day": day, "message": "后台任务已结束，本次未发现新归档"}
            self.state["requestDate"] = request_day
        return edition

    def status(self, now=None):
        now = now or dt.datetime.now(SHANGHAI)
        day = now.date().isoformat()
        with self.gate:
            edition = self.current(now)
            status = {key: value for key, value in self.state.items() if key != "archivedBefore"}
            if status["state"] == "running" and (message := self.progress().get("message")):
                status["message"] = message
            if edition.get("captured"):
                status.update(day=status.get("day",day), archivedAt=edition["captured"])
            if status.get("requestDate") and status["day"] != day:
                status["historical"] = True
                status["message"] = f"补刷 {status['day']} · {status.get('message') or status.get('error') or '正在核验'}"
                return status
            if status["state"] == "idle" and edition.get("provisional"):
                status.update(state="provisional", message="收盘初版已发布，等待 BaoStock 复核")
            if self.automatic and status["state"] not in ("running", "busy"):
                if self.retry and self.retry.time() < CLOSE_STOP and status["state"] in ("deferred", "error"):
                    status["nextRetry"] = self.retry.isoformat(timespec="seconds")
                if edition.get("provisional") and now.time() < CLOSE_VERIFY:
                    pending = not seat_coverage(archive_lhb(edition, read_excluded_codes(EXCLUDED_STOCKS)))["complete"]
                    upcoming = next((wall for wall in LHB_SLOTS if now.time() < wall), None) if pending else None
                    status.update(nextRetry=at_time(now, upcoming or CLOSE_VERIFY).isoformat(timespec="seconds"),
                                  nextStep="lhb" if upcoming else "verify")
            return status

    def start(self, *, now=None, job="manual", slot=None):
        now = now or dt.datetime.now(SHANGHAI)
        day = now.date().isoformat()
        repair = job == "manual" and (now.time() < CLOSE_START or now.weekday() >= 5)
        with self.gate:
            edition = self.current(now)
            if self.state["state"] in ("running", "busy"):
                return {"state": self.state["state"], "day": self.state["day"], "message": BUSY_MESSAGE}, 202
            if repair:
                with closing(connect_sqlite(self.path)) as db:
                    day = previous_target(db, now.date())
                job = "repair"
            edition = self.archived_edition(day)
            if repair and edition and not edition.get("provisional") and edition.get("publishComplete",True):
                return {"error":f"上一交易日（{day}）已完成终版归档，今日收盘归档将于 15:15 后开放"}, 409
            if job == "manual" and now.time() >= CLOSE_VERIFY and edition.get("provisional"):
                job = "verify"
            captured = edition.get("captured")
            if slot is not None:
                if lhb_slot(now, edition, self.lhb_attempted, read_excluded_codes(EXCLUDED_STOCKS)) != slot:
                    return dict(self.state), 202
                self.lhb_attempted = slot
            if archive_is_busy(self.path):
                if slot is not None:
                    self.lhb_attempted = None
                self.state = {"state": "busy", "day": day, "requestDate": now.date().isoformat(), "message": BUSY_MESSAGE, "archivedBefore": captured}
                return {"state": "busy", "day": day, "message": BUSY_MESSAGE}, 202
            self.state = {"state": "running", "day": day, "message": "刷新请求已受理"}
            self.state["requestDate"] = now.date().isoformat()
            if repair:
                self.state["message"] = f"正在补刷 {day} 终版归档"
            Thread(target=self.run, args=(now, job, slot, captured, day), name="close-refresh", daemon=False).start()
            return dict(self.state), 202

    def run(self, started, job, slot, captured, day=None):
        day = day or started.date().isoformat()
        state = {"state": "error", "day": day, "error": "刷新未完成，请查看启动工作台的终端。"}
        try:
            with TemporaryDirectory(prefix="market-refresh-") as directory:
                self.progress_file = Path(directory) / "status.json"
                output = (ROOT if self.path == DATABASE.resolve() else self.path.parent) / "index.html"
                command = [sys.executable, "-m", "market_ladder", "refresh", "--db", str(self.path),
                           "--output", str(output), "--progress-file", str(self.progress_file), "--skip-details"]
                if job == "repair":
                    command.extend(["--day", day, "--verify-close", "--skip-push"])
                elif job == "verify":
                    command.append("--verify-close")
                elif job == "lhb":
                    command.append("--skip-push")
                try:
                    subprocess.run(command, cwd=ROOT, timeout=600, check=True)
                except subprocess.CalledProcessError as error:
                    progress = self.progress()
                    message = progress.get("message")
                    if error.returncode == 75:
                        if progress.get("reason") == "archive_busy" or message == "已有归档任务运行":
                            state.update(state="busy", message=BUSY_MESSAGE, archivedBefore=captured)
                            state.pop("error", None)
                        else:
                            state.update(state="deferred", error=message or "收盘数据暂时未通过核验")
                    elif error.returncode == 76:
                        state.update(state="skipped", error=message or "今日为非交易日")
                    elif message and message.startswith("收盘数据已归档"):
                        state.update(state="warning", error=message)
                else:
                    edition = self.archived_edition(day)
                    state = {"state": "provisional" if edition.get("provisional") else "done",
                             "day": day, "message": self.progress().get("message") or "收盘归档已更新"}
                if state["state"] in ("done", "provisional", "warning") and not self.stop.is_set():
                    self.queue_details(day, bool(self.archived_edition(day).get("provisional")))
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            with self.gate:
                self.progress_file = None
                if state["state"] == "busy" and slot == self.lhb_attempted:
                    self.lhb_attempted = None
                if job != "lhb":
                    self.retry = started + dt.timedelta(minutes=15) if state["state"] in ("error", "deferred") else None
                self.state = dict(state, requestDate=started.date().isoformat())

    def queue_details(self, day, provisional):
        key = day, provisional
        for old in list(self.details_jobs):
            if old[0] != day and self.details_jobs[old].done():
                del self.details_jobs[old]
        if key not in self.details_jobs or self.details_jobs[key].done():
            self.details_jobs[key] = self.details_worker.submit(self.run_details, day)

    def run_details(self, day):
        command = [sys.executable, "-m", "market_ladder", "details", "--db", str(self.path),
                   "--day", day, "--db-only"]
        try:
            subprocess.run(command, cwd=ROOT, timeout=1800, check=True)
        except (OSError, subprocess.SubprocessError) as error:
            LOG.warning("%s 个股详情稍后可补档：%s", day, type(error).__name__)

    def schedule(self):
        while not self.stop.wait(10):
            now = dt.datetime.now(SHANGHAI)
            if now.weekday() >= 5 or not CLOSE_START <= now.time() < CLOSE_STOP:
                continue
            with self.gate:
                edition = self.current(now)
                if self.state.get("day", now.date().isoformat()) != now.date().isoformat():
                    edition = self.archived_edition(now.date().isoformat())
                plan = scheduled_job(now, edition, self.state, self.retry, self.lhb_attempted,
                                     read_excluded_codes(EXCLUDED_STOCKS))
            if plan is not None:
                self.start(now=now, job=plan[0], slot=plan[1])
