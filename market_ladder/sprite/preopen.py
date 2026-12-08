"""Prefetch the trading day's missing baselines before the auction monitor starts."""

import datetime as dt
import logging
import subprocess
import sys
from threading import Thread

LOG = logging.getLogger("sprite")


class PreopenWarmup:
    def __init__(self):
        self.thread = None
        self.key = None
        self.complete = False
        self.retry_at = 0

    def poll(self, args, now, pool):
        """Return True once a job finishes so the waiting workbench reloads its coverage."""
        if self.thread is not None and self.thread.is_alive():
            return False
        finished = self.thread is not None
        if finished:
            self.thread = None
            self.retry_at = now.timestamp() + 600
        if (args.command != "run" or not pool or pool["targetDate"] != now.date().isoformat()
                or not dt.time(8) <= now.time() < dt.time(9,20)):
            return finished
        key = (pool["targetDate"], frozenset(row["symbol"] for row in pool["stocks"]))
        if key == self.key and (self.complete or now.timestamp() < self.retry_at):
            return finished
        self.key, self.complete = key, False
        self.thread = Thread(target=self.fetch, args=(args, key[0]), name="盘前分钟基准", daemon=True)
        self.thread.start()
        return finished

    def fetch(self, args, day):
        command = [sys.executable, "-m", "market_ladder", "prepare", "--missing-only",
                   "--db", str(args.db), "--day", day, "--source", args.source]
        if args.tdx:
            command += ["--tdx", args.tdx]
        try:
            self.complete = subprocess.run(command, timeout=300, check=False).returncode == 0
        except (OSError, subprocess.TimeoutExpired) as error:
            LOG.warning("盘前分钟预热暂未完成（%s）", type(error).__name__)
