"""Bounded single-producer queue for ordinary L1 frames, with a commit barrier."""
import logging
from collections import deque
from contextlib import closing
from threading import Condition, Thread

from market_ladder.core.db import connect_sqlite
from market_ladder.sprite.resonance import INDEX
from market_ladder.sprite.store import write_frames

LOG = logging.getLogger("sprite")


class TickWriter:
    def __init__(self, path, *, capacity=16, interval=.5):
        if capacity < 1 or interval < 0:
            raise ValueError("批写队列容量或时间间隔无效")
        self.path = path
        self.capacity = capacity
        self.interval = interval
        self._frames = deque()  # Includes the active transaction until COMMIT succeeds.
        self._condition = Condition()
        self._flush = self._closing = False
        self._failed = None
        self._thread = Thread(target=self._run, name="sprite-ticks")
        self._thread.start()

    def submit(self, ticks, index):
        if not ticks and index is None:
            return
        frame = (tuple(ticks), index)
        try:
            with self._condition:
                self._condition.wait_for(lambda: len(self._frames) < self.capacity or self._failed or self._closing)
                if self._closing:
                    raise RuntimeError("行情写队列已关闭")
                if not self._failed:
                    self._frames.append(frame)
                    self._condition.notify_all()
                    return
            # Drain the failed worker's transaction before accepting a newer one.
            # Keep the synchronous fallback frame available for a shutdown retry too.
            self._recover()
            with self._condition:
                self._frames.append(frame)
            self._recover()
        except KeyboardInterrupt:
            # SIGTERM may arrive during backpressure, before this frame was enqueued.
            # A frame already committed by flush() is harmless to replay by primary key.
            self.flush()
            with closing(connect_sqlite(self.path)) as db, db:
                write_frames(db, [frame])
            raise

    def _recover(self):
        with self._condition:
            frames = tuple(self._frames)
        if frames:
            with closing(connect_sqlite(self.path)) as db, db:
                write_frames(db, frames)
            self._committed(len(frames))

    def _committed(self, count):
        with self._condition:
            for _ in range(count):
                self._frames.popleft()
            self._condition.notify_all()

    def _run(self):
        try:
            with closing(connect_sqlite(self.path)) as db:
                while True:
                    with self._condition:
                        self._condition.wait_for(lambda: self._frames or self._closing)
                        if not self._frames:
                            return
                        self._condition.wait_for(lambda: self._flush or self._closing or
                                                 len(self._frames) >= min(4, self.capacity), self.interval)
                        frames = tuple(self._frames)
                    with db:
                        write_frames(db, frames)
                    self._committed(len(frames))
        except Exception as error:
            LOG.exception("行情批写中断，未提交帧保留并转同步落库")
            with self._condition:
                self._failed = error
                self._condition.notify_all()

    def flush(self):
        with self._condition:
            if not self._frames:
                return
            self._flush = True
            self._condition.notify_all()
            self._condition.wait_for(lambda: not self._frames or self._failed)
            self._flush = False
        if self._failed:
            self._recover()

    def close(self):
        with self._condition:
            self._closing = True
            self._condition.notify_all()
        try:
            self.flush()
        finally:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                raise RuntimeError("行情写线程未能正常退出")

    def overlay(self, minutes):
        """Overlay immutable outstanding raw ticks, including before a minute has an anchor."""
        with self._condition:
            frames = tuple(self._frames)
        for ticks, index in frames:
            for _, symbol, stamp, source, price, amount, shares, *_ in ticks:
                minutes.setdefault(symbol, {}).setdefault("_ticks", []).append((stamp, price, amount, shares, source))
            if index is not None:
                _, stamp, source, price, _, reference = index
                minutes.setdefault(INDEX, []).append((stamp, source, price, reference))
        return minutes
