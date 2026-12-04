"""Run small, isolated catalyst jobs without occupying the tape's polling thread."""

import datetime as dt
import logging
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, closing

from market_ladder.catalyst.manual import lock_busy
from market_ladder.catalyst.session import CUTOFF, lock_pool
from market_ladder.catalyst.store import candidates, paused_until, state
from market_ladder.core.locks import database_lock
from market_ladder.feeds.disclosures import clock as current_time
from market_ladder.feeds.ifind import child_environment
from market_ladder.paths import ROOT
from market_ladder.core.db import connect_sqlite, initialize

LOG = logging.getLogger("catalyst.schedule")
SCAN_PHASES = ((dt.time(8, 50), "0850"), (dt.time(9, 5), "0905"), (dt.time(9, 15), "0915"))
EVENING_SCAN = dt.time(21, 30)
EVENING_DAYS = (0, 1, 2, 3, 4, 6)
RISK_TIMES = ((dt.time(10), "risk1000"), (dt.time(11), "risk1100"), (dt.time(13, 5), "risk1305"),
              (dt.time(14), "risk1400"), (dt.time(14, 50), "risk1450"))
SETTLE_TIMES = ((dt.time(15, 20), "settle1520"), (dt.time(17, 45), "settle1745"), (dt.time(20, 30), "settle2030"))


def due(now, times, *, window=None):
    for starts, phase in reversed(times):
        since = now - now.replace(hour=starts.hour, minute=starts.minute, second=0, microsecond=0)
        if since >= dt.timedelta() and (window is None or since < window):
            return phase
    return None


def next_scan(now, upcoming=None):
    """Describe the next planned window without reaching out to the calendar feed."""
    for offset in range(7):
        day = now.date() + dt.timedelta(days=offset)
        times = list(SCAN_PHASES) if day.weekday() < 5 and (not upcoming or day == now.date() or day >= upcoming) else []
        if day.weekday() in EVENING_DAYS:
            times.append((EVENING_SCAN, "evening"))
        for starts, phase in times:
            stamp = dt.datetime.combine(day, starts, now.tzinfo)
            if stamp > now:
                target = day if phase != "evening" else upcoming if upcoming and upcoming > day else None
                return {"phase": phase, "at": stamp.isoformat(), "day": target.isoformat() if target else None}
    return None


def scheduled(db, now):
    clock = now.time()
    day = now.date().isoformat()
    locked = state(db, day, "lock")
    recent = dt.timedelta(minutes=12)
    if now.weekday() < 5:
        if dt.time(8, 50) <= clock < CUTOFF:
            if phase := due(now, SCAN_PHASES, window=dt.timedelta(minutes=17)):
                result = state(db, day, phase)
                if not result or result["state"] == "error":
                    yield "scan", phase, 150
        if locked and locked["state"] == "locked" and candidates(db, day):
            if dt.time(9, 25, 10) <= clock < dt.time(9, 30):
                result = state(db, day, "auction")
                if (not result or result["state"] != "ok") and not paused_until(db, "auction", now):
                    yield "auction", "auction", 12
            if phase := due(now, RISK_TIMES, window=recent):
                if not state(db, day, phase, "cninfo"):
                    yield "risk", phase, 50
        if phase := due(now, SETTLE_TIMES, window=dt.timedelta(minutes=75)):
            if not state(db, day, phase):
                yield "settle", phase, 140
    if clock >= EVENING_SCAN and now.weekday() in EVENING_DAYS:
        if not state(db, day, "evening_done"):
            yield "scan", "evening", 150


def serve(path, stop, excluded_codes, ifind_token=lambda: None):
    with ExitStack() as stack:
        while not stop.is_set():
            try:
                stack.enter_context(database_lock(path, "catalyst-scheduler"))
                break
            except BlockingIOError:
                stop.wait(5)
        if not stop.is_set():
            dispatch(path, stop, excluded_codes, ifind_token)

def dispatch(path, stop, excluded_codes, ifind_token=lambda: None):
    children = {}
    retry = {}
    retry_count = {}
    seen_day = None
    enabled = False
    try:
        while not stop.wait(.8):
            now = current_time()
            instant = time.monotonic()
            day = now.date()
            if day != seen_day:
                retry.clear()
                retry_count.clear()
                seen_day = day
            for job, (process, until) in list(children.items()):
                if process.poll() is not None:
                    del children[job]
                elif instant >= until:
                    process.kill()
                    process.wait()
                    del children[job]
                    LOG.warning("盘前催化 %s 超时，已停止本轮", job)
            try:
                with closing(connect_sqlite(path)) as db:
                    if not enabled:
                        initialize(db)
                        enabled = True
                    if now.weekday() < 5 and CUTOFF <= now.time():
                        current = state(db, day.isoformat(), "lock")
                        if not current or current["state"] != "locked":
                            lock_pool(db, day, now, excluded_codes())
                    jobs = list(scheduled(db, now))
                for job, phase, seconds in jobs:
                    key = job, phase
                    if job in children or instant < retry.get(key, 0):
                        continue
                    if job == "scan" and lock_busy(path, "catalyst-scan"):
                        continue
                    count = retry_count.get(key, 0)
                    limit = 7 if job == "auction" else 2 if job == "scan" else 1
                    if count >= limit:
                        continue
                    attempt = subprocess.Popen([sys.executable, "-m", "market_ladder", "catalyst", job, "--db",
                                                str(path.resolve()), "--day", day.isoformat(), "--phase", phase],
                                               cwd=ROOT, env=child_environment(ifind_token()) if job == "scan" else None)
                    retry_count[key] = count + 1
                    retry[key] = instant + (13 if job == "auction" else 45)
                    children[job] = attempt, instant + seconds
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
                LOG.warning("盘前催化调度暂不可用：%s", type(error).__name__)
                stop.wait(5)
    finally:
        for process, _ in children.values():
            if process.poll() is None:
                process.kill()
            process.wait()
