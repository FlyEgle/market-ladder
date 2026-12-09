"""Schedule close archives by trading day, publication state and upstream evidence."""
import datetime as dt
import json
import logging
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory
from threading import Lock, Thread

from market_ladder.catalyst.manual import trading_day
from market_ladder.core.db import connect_sqlite
from market_ladder.core.locks import database_lock
from market_ladder.core.settings import read_excluded_codes
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.market import decimal, market_board
from market_ladder.paths import DATABASE, EXCLUDED_STOCKS, ROOT
from market_ladder.review.close_inputs import valid_close_quote
from market_ladder.review.lhb import archive_lhb, seat_coverage
from market_ladder.workbench.archive_logs import file_log, run_logged
from market_ladder.workbench.operations import public_text
from market_ladder.workbench.readiness import probe

LOG = logging.getLogger("workbench")
CLOSE = dt.time(15)
RETRY_MINUTES = (5, 15, 30, 60)
WAKE_GRACE = dt.timedelta(seconds=30)
BUSY_MESSAGE = "后台正在归档，完成后自动更新页面"


def archive_is_busy(path):
    try:
        with database_lock(path, "archive"):
            return False
    except BlockingIOError:
        return True


def previous_trading_day(db, today):
    first, last = db.execute("SELECT MIN(day),MAX(day) FROM sprite_sessions").fetchone()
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


@lru_cache(maxsize=128)
def _contains_close(path, stamp, file_version):
    # The scheduler ticks every 10s. Decode again only if the snapshot changes.
    with path.open(encoding="utf-8") as stream:
        try:
            rows = json.load(stream)
        except ValueError:
            return False
    return isinstance(rows, dict) and any(
        market_board(symbol) and isinstance(row, dict) and isinstance(row.get("stamp"), str)
        and valid_close_quote(row, stamp) and (decimal(row.get("close")) or 0) > 0
        for symbol, row in rows.items())


def has_close_cache(provider, day):
    path = provider / f"tencent-close-{day}.json"
    try:
        stat = path.stat()
        return S_ISREG(stat.st_mode) and stat.st_size > 2 and _contains_close(
            path, day.replace("-", ""), (stat.st_ino, stat.st_ctime_ns, stat.st_size))
    except OSError:
        return False


def latest_due_day(db, now):
    today = now.date().isoformat()
    trading = trading_day(db, today)
    if now.time() >= CLOSE and (trading is True or trading is None and now.weekday() < 5):
        return today
    return previous_trading_day(db, now.date())


def targets(db, now):
    today = now.date().isoformat()
    latest = latest_due_day(db, now)
    # Read only indexed metadata. Extracting each label also handles JSON Unicode escapes.
    pending = [day for day, in db.execute("""SELECT day FROM session INDEXED BY session_repair_inputs WHERE day < ? AND
        (json_extract(payload,'$.publishComplete')=0 OR json_extract(payload,'$.provisional')=1
         OR EXISTS (SELECT 1 FROM json_each(json_extract(payload,'$.issues')) AS issue
                    WHERE instr(CASE WHEN issue.type='object' THEN json_extract(issue.value,'$.label')
                                     ELSE issue.atom END,'龙虎榜仍在分批披露')>0))
        ORDER BY (json_extract(payload,'$.publishComplete') IS 0 OR json_extract(payload,'$.provisional') IS 1) DESC, day DESC""", (today,))]
    if latest != today and not db.execute("SELECT 1 FROM session WHERE day=?", (latest,)).fetchone():
        pending.append(latest)
    days = [today] if latest == today else []
    if pending:
        db_file = db.execute("PRAGMA database_list").fetchone()[2]
        if db_file:
            provider = Path(db_file).parent / "provider"
            days.extend(day for day in pending if has_close_cache(provider, day))
    return days


class ArchiveRefresh:
    def __init__(self, path, stop, details_worker, *, automatic):
        self.path = path.resolve()
        self.log_path = self.path.parent / "logs" / "refresh.log"
        self.stop = stop
        self.details_worker = details_worker
        self.automatic = automatic
        self.gate = Lock()
        self.state = {"state": "idle"}
        self.progress_file = None
        self.backoff = {}
        self.seat_cursor = {}
        self.skipped = set()
        self.details_jobs = {}
        self.editions = {}
        self.last_tick = None
        self.resume_at = None

    def edition(self, db, day):
        meta = db.execute("""SELECT json_extract(payload,'$.captured'), json_extract(payload,'$.publishComplete'),
            json_extract(payload,'$.provisional') FROM session INDEXED BY session_archive_state WHERE day=?""", (day,)).fetchone()
        if meta is None:
            return {}
        key = (meta, EXCLUDED_STOCKS.stat().st_mtime_ns)
        cached = self.editions.get(day)
        if cached and cached[0] == key:
            return cached[1]
        raw = db.execute("SELECT payload FROM session WHERE day=?", (day,)).fetchone()
        archive = json.loads(raw[0])
        excluded = read_excluded_codes(EXCLUDED_STOCKS)
        rows = archive_lhb(archive, excluded)
        blocked = {s[2:] for s, evidence in archive.get("risk", {}).items() if evidence.get("excluded")}
        # Legacy backfills omit publishComplete. SQL NULL and JSON null both mean published.
        edition = {"captured": archive.get("captured"), "published": meta[1] != 0,
                   "provisional": bool(archive.get("provisional")), "coverage": seat_coverage(rows),
                   "seats": {code: bool(r.get("seatChecked")) for code, r in rows.items()},
                   "excluded": sorted(excluded | blocked | (archive.get("lhb", {}).keys() - rows.keys()))}
        if len(self.editions) >= 32:
            self.editions.pop(next(iter(self.editions)))
        self.editions[day] = key, edition
        return edition

    def archived_edition(self, day):
        with closing(connect_sqlite(self.path)) as db:
            return self.edition(db, day)

    def progress(self):
        path = self.progress_file
        if path is not None:
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return {}

    def current(self, now):
        today = now.date().isoformat()
        if self.state["state"] not in ("running", "busy") and self.state.get("requestDate", today) != today:
            self.state = {"state": "idle"}
        day = self.state.get("day", today)
        if day < today and self.state["state"] != "running" and not has_close_cache(self.path.parent / "provider", day):
            self.backoff.pop(day, None)
            self.state = dict(self.backoff[today][2]) if today in self.backoff else {"state": "idle"}
            day = today
        edition = self.archived_edition(day)
        if (self.state["state"] in ("deferred", "error", "provisional", "waiting")
                and edition.get("published") and not edition["provisional"] and edition["coverage"]["complete"]):
            self.state = {"state": "done", "day": day, "requestDate": today, "message": "终版与龙虎榜已齐备"}
            self.backoff.pop(day, None)
        if self.state["state"] == "busy" and not archive_is_busy(self.path):
            if edition.get("captured") and edition["captured"] != self.state.get("archivedBefore"):
                self.state.update(state="provisional" if edition["provisional"] else "done", message="后台归档已更新")
            else:
                self.state.update(state="waiting", message="后台任务已结束，本次未发现新归档")
        return edition

    def status(self, now=None):
        now = now or dt.datetime.now(SHANGHAI)
        with self.gate:
            edition = self.current(now)
            status = {k: v for k, v in self.state.items() if k != "archivedBefore"}
            day = status.get("day", now.date().isoformat())
            if status["state"] == "running" and (message := self.progress().get("message")):
                status["message"] = public_text(message, (), 320)
            if edition.get("captured"):
                status.update(day=day, archivedAt=edition["captured"])
            if day != now.date().isoformat():
                status["historical"] = True
            if status["state"] == "idle" and edition.get("provisional"):
                status.update(state="provisional", message="收盘初版已发布，等待数据复核")
            if self.automatic and day in self.backoff and status["state"] not in ("running", "busy"):
                status["nextRetry"] = self.backoff[day][1].isoformat(timespec="seconds")
            return status

    def start(self, *, now=None, automatic=False):
        now = now or dt.datetime.now(SHANGHAI)
        today = now.date().isoformat()
        with self.gate:
            self.current(now)
            if self.state["state"] in ("running", "busy") or self.stop.is_set():
                return dict(self.state), 202
            waiting = None
            with closing(connect_sqlite(self.path)) as db:
                for day in targets(db, now):
                    if day in self.skipped:
                        continue
                    edition = self.edition(db, day)
                    if edition.get("published") and not edition["provisional"] and edition["coverage"]["complete"]:
                        self.backoff.pop(day, None)
                        continue
                    if day in self.backoff and now < self.backoff[day][1]:
                        waiting = waiting or self.backoff[day][2]
                        continue
                    break
                else:
                    if waiting:
                        if not automatic or waiting.get("day") == today:
                            self.state = dict(waiting, requestDate=today)
                        return dict(waiting), 202
                    if not automatic:
                        latest = latest_due_day(db, now)
                        if latest != today:
                            edition = self.edition(db, latest)
                            if edition.get("published") and not edition["provisional"] and edition["coverage"]["complete"]:
                                return {"error": f"上一交易日（{latest}）已完成终版归档，今日收盘归档将于 15:00 后开放"}, 409
                    return {"state": "done", "day": today, "message": "当前没有可自动补刷的收盘归档"}, 200
            self.state = {"day": day, "requestDate": today}
            if archive_is_busy(self.path):
                self.state.update(state="busy", message=BUSY_MESSAGE, archivedBefore=edition.get("captured"))
            else:
                self.state.update(state="running", message=f"正在检查 {day} 收盘归档")
                Thread(target=self.run, args=(now, day, edition), name="close-refresh", daemon=False).start()
            return dict(self.state), 202

    def job_for(self, day, historical, edition):
        if not historical and not edition.get("published"):
            return "close", ""
        waits = []
        if historical or edition.get("provisional"):
            ready, reason = probe("BaoStock", day)
            if ready and (not edition.get("published") or edition.get("provisional")):
                return ("repair" if historical else "verify"), ""
            waits.append(reason)
            if historical and not ready:
                return None, reason
        if edition.get("published") and not edition["coverage"]["complete"]:
            cursor = self.seat_cursor.get(day, 0)
            self.seat_cursor[day] = cursor + 1
            ready, reason = probe("龙虎榜", day, known=edition["seats"], excluded=edition["excluded"], cursor=cursor)
            if ready:
                return ("repair" if historical else "lhb"), ""
            waits.append(reason)
        return None, "；".join(filter(None, waits)) or "等待收盘资料补齐"

    def run(self, started, day, before):
        elapsed_start = time.monotonic()
        state = {"day": day, "requestDate": started.date().isoformat(), "logPath": str(self.log_path)}
        progress_made = False
        try:
            with file_log(self.log_path) as log:
                job, message = self.job_for(day, day != started.date().isoformat(), before)
                if job is None:
                    state.update(state="deferred", message=message)
                    log.info("%s %s", day, message)
                elif job == "repair" and not has_close_cache(self.path.parent / "provider", day):
                    # A previously valid file may have disappeared during the upstream probes.
                    state.update(state="waiting", message="同日收盘快照暂不可用")
                elif not self.stop.is_set():
                    state.update(self.execute(day, job, before, log))
                    after = self.archived_edition(day)
                    progress_made = (after.get("published") and not before.get("published") or
                                     before.get("provisional") and not after.get("provisional") or
                                     before.get("coverage") != after.get("coverage"))
                    if state["state"] in ("done", "provisional", "warning") and not self.stop.is_set():
                        self.queue_details(day, bool(after.get("provisional")))
                else:
                    state.update(state="waiting", message="工作台正在停止")
        except Exception as exc:
            LOG.exception("%s 归档调度异常", day)
            try:
                with file_log(self.log_path) as log:
                    log.error("%s %s", day, public_text(f"{type(exc).__name__} · {exc}", (), 1500))
            except OSError:
                LOG.warning("无法写入归档日志 %s", self.log_path)
            state.update(state="error", error=public_text(f"{type(exc).__name__} · {exc}", (), 320))
        finally:
            with self.gate:
                self.progress_file = None
                finished = started + dt.timedelta(seconds=time.monotonic() - elapsed_start)
                if state["state"] == "skipped":
                    self.skipped.add(day)
                if progress_made or state["state"] == "skipped":
                    self.backoff.pop(day, None)
                elif state["state"] not in ("busy", "waiting"):
                    count = self.backoff.get(day, (0,))[0]
                    delay = RETRY_MINUTES[min(count, len(RETRY_MINUTES) - 1)]
                    due = finished + dt.timedelta(minutes=delay)
                    self.backoff[day] = count + 1, due, dict(state, nextRetry=due.isoformat(timespec="seconds"))
                self.state = state

    def execute(self, day, job, before, log):
        with TemporaryDirectory(prefix="market-refresh-") as directory:
            self.progress_file = Path(directory) / "status.json"
            output = (ROOT if self.path == DATABASE.resolve() else self.path.parent) / "index.html"
            command = [sys.executable, "-u", "-m", "market_ladder", "refresh", "--db", str(self.path),
                       "--day", day, "--output", str(output), "--progress-file", str(self.progress_file), "--skip-details"]
            if job in ("repair", "verify"):
                command.append("--verify-close")
            if job in ("repair", "lhb"):
                command.append("--skip-push")
            log.info("%s %s 开始归档", day, job)
            try:
                run_logged(command, ROOT, log, timeout=600)
            except subprocess.TimeoutExpired as exc:
                message = f"归档超过 {exc.timeout} 秒，已终止本次子进程"
                if exc.stderr or self.progress().get("message"):
                    message += " · " + (exc.stderr or self.progress()["message"])
                log.warning("%s %s", day, message)
                return {"state": "error", "reason": "timeout", "error": public_text(message, (), 400)}
            except subprocess.CalledProcessError as exc:
                progress = self.progress()
                message = progress.get("message") or exc.stderr
                if exc.returncode == 75 and progress.get("reason") == "archive_busy":
                    return {"state": "busy", "message": BUSY_MESSAGE, "archivedBefore": before.get("captured")}
                if exc.returncode in (75, 76):
                    return {"state": "deferred" if exc.returncode == 75 else "skipped",
                            "message": public_text(message or "上游数据待核验", (), 320)}
                if (progress.get("message") or "").startswith("收盘数据已归档"):
                    return {"state": "warning", "message": public_text(message, (), 320)}
                reason = public_text(exc.stderr or message or "无错误输出", (), 320)
                return {"state": "error", "reason": "child_exit", "error": f"归档进程退出码 {exc.returncode} · {reason}"}
            edition = self.archived_edition(day)
            return {"state": "provisional" if edition.get("provisional") else "done",
                    "message": self.progress().get("message") or "收盘归档已更新"}

    def queue_details(self, day, provisional):
        key = day, provisional
        for old in list(self.details_jobs):
            if old[0] != day and self.details_jobs[old].done():
                del self.details_jobs[old]
        if key not in self.details_jobs or self.details_jobs[key].done():
            self.details_jobs[key] = self.details_worker.submit(self.run_details, day)

    def run_details(self, day):
        command = [sys.executable, "-u", "-m", "market_ladder", "details", "--db", str(self.path),
                   "--day", day, "--db-only"]
        try:
            with file_log(self.log_path.with_name("refresh-details.log")) as log:
                run_logged(command, ROOT, log, timeout=1800)
        except (OSError, subprocess.SubprocessError) as error:
            LOG.warning("%s 个股详情稍后可补档：%s", day, type(error).__name__)

    def tick(self, now, monotonic):
        if self.last_tick:
            wall, mono = self.last_tick
            if abs((now - wall).total_seconds() - (monotonic - mono)) > 60:
                with self.gate:
                    self.backoff.clear()
                    self.resume_at = now + WAKE_GRACE
                LOG.info("检测到系统时钟跳变，网络恢复宽限 30 秒")
        self.last_tick = now, monotonic
        if self.resume_at and now < self.resume_at:
            return
        self.start(now=now, automatic=True)

    def schedule(self):
        while not self.stop.wait(10):
            try:
                self.tick(dt.datetime.now(SHANGHAI), time.monotonic())
            except (OSError, sqlite3.Error, ValueError):
                LOG.exception("归档巡检未完成")
