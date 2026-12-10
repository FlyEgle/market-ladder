"""One post-close observation batch per database, shared by CLI, archive and UI."""

import argparse
import datetime as dt
import json
import logging
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing
from pathlib import Path
from threading import Thread

from market_ladder.core.locks import database_lock
from market_ladder.core.settings import replace_text
from market_ladder.feeds.qualification_obs import can_collect
from market_ladder.paths import DATABASE, ROOT

LOG = logging.getLogger(__name__)
LOCK = "qualification-collect"


def _status_path(db_path):
    return db_path.parent / "qualification" / "collection-status.json"


def _saved(path):
    try:
        return json.loads(_status_path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"state": "idle"}


def status(path):
    saved = _saved(path)
    if saved["state"] == "running":
        try:
            with database_lock(path, LOCK):
                # Re-read after acquiring. The worker may just have finished.
                saved = _saved(path)
                if saved["state"] == "running":
                    return {**saved, "state": "error", "message": "上次采集中断，可重新采集"}
        except BlockingIOError:
            pass
    return saved


def _save(path, job):
    replace_text(_status_path(path), json.dumps(job, ensure_ascii=False, allow_nan=False))


def _run(path, job, guard):
    with guard:
        try:
            from market_ladder.feeds.qualification_obs import collect_day
            result = collect_day(path, job["day"])
            warnings = result.get("warnings") or []
            message = "采集完成，部分来源待核验" if warnings else "收盘观测已更新"
            job = {**job, "result": result, "state": "done", "message": message}
            if warnings:
                LOG.warning("趋势资格卡 %s：%s", job["day"], "；".join(map(str, warnings)))
        except Exception as exc:
            LOG.exception("收盘资格观测未完成")
            job = {**job, "state": "error", "message": f"采集未完成（{type(exc).__name__}），可重新采集"}
        _save(path, job)
        return job


def start(path, day, *, background=True, automatic=False, now=None):
    """Reserve the scan before responding, so concurrent clicks join the same batch."""
    if not can_collect(day, now):
        raise ValueError("仅可在归档当日收盘后采集当日观测")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT json_extract(payload,'$.provisional') FROM session WHERE day=?", (day,)).fetchone()
    if row is None:
        raise ValueError("该交易日尚未归档")
    edition = "provisional" if row[0] else "final"
    with ExitStack() as stack:
        try:
            stack.enter_context(database_lock(path, LOCK))
        except BlockingIOError:
            return {"state": "running", "day": day, "message": "已有当日观测正在采集"}
        previous = _saved(path)
        if automatic and previous.get("day") == day and previous.get("edition") == edition and previous["state"] == "done":
            return previous
        job = {"state": "running", "day": day, "edition": edition, "message": "正在核验盘后资金与成长指数"}
        _save(path, job)
        guard = stack.pop_all()
        if not background:
            return _run(path, job, guard)
        try:
            Thread(target=_run, args=(path, job, guard), name=LOCK, daemon=True).start()
        except BaseException:
            guard.close()
            raise
        return job


def after_archive(path, day):
    """Dispatch outside the archive process. A failed research batch cannot delay publication."""
    try:
        if can_collect(day):
            output = path.parent / "logs" / "qualification.log"
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("a", encoding="utf-8") as log:
                # Inheriting a refresh stdout pipe would keep its parent waiting for EOF.
                subprocess.Popen(
                    [sys.executable, "-m", "market_ladder", "qualification-collect", "--db", str(path.resolve()),
                     "--day", day, "--automatic"], cwd=ROOT, start_new_session=True,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    except Exception as exc:
        LOG.warning("收盘归档已完成，趋势观测暂未启动（%s）", type(exc).__name__)


def main(argv):
    parser = argparse.ArgumentParser(description="核验并保存当日盘后资格卡原始观测")
    parser.add_argument("--day", type=dt.date.fromisoformat, required=True)
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--automatic", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        job = start(args.db, args.day.isoformat(), background=False, automatic=args.automatic)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    if not args.automatic:
        print(json.dumps(job, ensure_ascii=False, allow_nan=False))
    if job["state"] == "error":
        raise SystemExit(1)
