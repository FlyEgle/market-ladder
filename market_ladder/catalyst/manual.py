"""Dispatch and report one bounded, workbench-triggered catalyst scan per database."""

import datetime as dt
import json
import logging
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing
from threading import Thread

from market_ladder.catalyst.session import AFTER_CLOSE, CUTOFF, MANUAL_CLOSED
from market_ladder.catalyst.store import MANUAL_RESULT, state, write_scan
from market_ladder.core.db import connect_sqlite
from market_ladder.core.locks import database_lock
from market_ladder.feeds.disclosures import clock
from market_ladder.feeds.ifind import child_environment
from market_ladder.paths import ROOT

LOG = logging.getLogger("catalyst.manual")
PHASE = "manual_job"
LOCK = "catalyst-manual"
COOLDOWN = dt.timedelta(seconds=45)
BUSY = "已有催化采集正在运行，请稍后再试"


def trading_day(db, day):
    saved = state(db, day, "calendar")
    if saved is not None:
        return saved["trading"]
    span = db.execute("""SELECT source_day,target_day FROM observation_pool
        WHERE source_day<=? AND target_day>=? ORDER BY source_day DESC LIMIT 1""", (day, day)).fetchone()
    if span:
        # Observation pools are archived only between two consecutive verified trading days.
        return day in span
    if db.execute("SELECT 1 FROM session WHERE day=?", (day,)).fetchone():
        return True
    return None


def availability(db, now):
    blocked = CUTOFF <= now.time() < AFTER_CLOSE and trading_day(db, now.date().isoformat()) is True
    return {"allowed": not blocked, "reason": MANUAL_CLOSED if blocked else None}


def lock_busy(path, purpose):
    try:
        with database_lock(path, purpose):
            return False
    except BlockingIOError:
        return True


def status(db, path, now):
    prior = (now.date() - dt.timedelta(days=1)).isoformat()
    row = db.execute("""SELECT trade_day,stamp,payload FROM catalyst_scan
        WHERE phase=? AND source='system' AND trade_day>=? ORDER BY trade_day DESC LIMIT 1""", (PHASE, prior)).fetchone()
    if not row:
        return None
    day, stamp, raw = row
    job = {**json.loads(raw), "stamp": stamp}
    if job["state"] == "running":
        if not lock_busy(path, LOCK):
            return {**job, "state": "error", "message": "上次扫描已中断，请重新试一次"}
    elif day != now.date().isoformat() and now - dt.datetime.fromisoformat(stamp) > COOLDOWN:
        return None
    return job


def run_scan(path, guard, day, job, ifind_token=None):
    result = {"state": "error", "message": "数据源或交易日历暂不可用，请稍后重试"}
    with guard:
        try:
            process = subprocess.run([sys.executable, "-m", "market_ladder", "catalyst", "scan", "--db", str(path.resolve()),
                                      "--day", day, "--phase", "manual"], cwd=ROOT, stdout=subprocess.PIPE,
                                     text=True, encoding="utf-8", timeout=150, check=True, env=child_environment(ifind_token))
            summary = next(line[len(MANUAL_RESULT):] for line in reversed(process.stdout.splitlines())
                           if line.startswith(MANUAL_RESULT))
            result = json.loads(summary)
        except subprocess.TimeoutExpired:
            result = {"state": "error", "message": "扫描超时，已停止本轮，请稍后重试"}
        except (OSError, ValueError, subprocess.CalledProcessError, StopIteration) as error:
            LOG.warning("盘前手动扫描未完成：%s", type(error).__name__)
        try:
            with closing(connect_sqlite(path)) as db, db:
                write_scan(db, day, PHASE, "system", {**job, **result}, clock())
        except sqlite3.Error as error:
            LOG.warning("盘前手动扫描状态暂未保存：%s", type(error).__name__)


def start(db, path, now, *, ifind_token=None):
    access = availability(db, now)
    if not access["allowed"]:
        return {"error": access["reason"]}, 409
    previous = status(db, path, now)
    if previous and previous["state"] == "running":
        return previous, 202
    # Capture status before locking, then check again under the same cross-process guard.
    with ExitStack() as stack:
        try:
            stack.enter_context(database_lock(path, LOCK))
        except BlockingIOError:
            previous = status(db, path, now)
            return (previous, 202) if previous and previous["state"] == "running" else ({"error": BUSY}, 409)
        if lock_busy(path, "catalyst-scan"):
            return {"error": BUSY}, 409
        day = now.date().isoformat()
        saved = db.execute("""SELECT stamp,state FROM catalyst_scan WHERE phase=? AND source='system'
            AND trade_day>=? ORDER BY trade_day DESC LIMIT 1""", (PHASE, (now.date()-dt.timedelta(days=1)).isoformat())).fetchone()
        if saved and saved[1] != "running" and now - dt.datetime.fromisoformat(saved[0]) < COOLDOWN:
            return {"error": "两次手动扫描请至少间隔 45 秒，避免数据源限流"}, 429
        job = {"state": "running", "startedAt": now.isoformat()}
        with db:
            write_scan(db, day, PHASE, "system", job, now)
        guard = stack.pop_all()
        try:
            Thread(target=run_scan, args=(path, guard, day, job, ifind_token), name="catalyst-manual", daemon=True).start()
        except RuntimeError:
            guard.close()
            return {"error": "无法启动扫描，请稍后重试"}, 503
        return job, 202
