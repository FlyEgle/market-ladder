"""Trading-session windows and deterministic tape signals."""

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from math import ceil
from statistics import median

from market_data import SHANGHAI, growth_board

HISTORY = 20
MIN_SAMPLES = 12
COOLDOWN = 300
MAX_GAP = 9
FAST = "60秒点火"
SLOW = "5分钟持续放量"


def time_slot(timestamp):
    stamp = datetime.fromtimestamp(timestamp, SHANGHAI)
    return stamp.hour * 60 + stamp.minute


def segment(timestamp):
    stamp = datetime.fromtimestamp(timestamp, SHANGHAI)
    now = stamp.hour * 3600 + stamp.minute * 60 + stamp.second + stamp.microsecond / 1e6
    if 34200 <= now <= 41400:
        return 1
    if 46800 <= now <= 53700:
        return 2
    return 0


def bar_segment(slot):
    if 571 <= slot <= 690:
        return 1
    if 781 <= slot <= 895:
        return 2
    return 0


@dataclass(frozen=True)
class Snapshot:
    symbol: str
    timestamp: float
    price: float
    amount: float
    shares: float
    upper: float
    source: str
    reference: float | None = None

    @property
    def vwap(self):
        return self.amount / self.shares


@dataclass(frozen=True)
class Bar:
    slot: int
    open: float
    high: float
    low: float
    close: float
    amount: float
    shares: float | None
    source: str


def baseline(history, days, *, width=1):
    """Estimate each slot independently over the latest 20 trading sessions."""
    prior = days[-HISTORY:]
    if len(prior) < MIN_SAMPLES:
        return {}, {}
    by_slot = [history.get(day, {}) for day in prior]
    totals = {}
    windows = {}
    for slot in set.union(*(set(day) for day in by_slot)):
        samples = [day[slot].amount for day in by_slot if slot in day]
        if len(samples) >= MIN_SAMPLES:
            totals[slot] = median(samples)
        slots = range(slot - 4, slot + 1)
        if width == 1 and bar_segment(slot) and bar_segment(slot - 4) == bar_segment(slot):
            samples = [sum(day[point].amount for point in slots) for day in by_slot
                       if all(point in day for point in slots)]
            if len(samples) >= MIN_SAMPLES:
                windows[slot] = median(samples)
    return totals, windows


def signal(kind, point, amount, median_amount, gain, **extra):
    return {"kind": kind, "symbol": point.symbol, "time": point.timestamp, "price": point.price,
            "amount": round(amount), "baseline": round(median_amount), "multiple": round(amount / median_amount, 4),
            "gain": round(gain * 100, 4), "vwap": round(point.vwap, 4), "source": point.source, **extra}


def fast_signal(point, anchor, peak, expected, growth):
    amount = point.amount - anchor.amount
    gain = point.price / anchor.price - 1
    if (expected > 0 and amount >= max(5_000_000, 2.5 * expected)
            and gain + 1e-10 >= (.025 if growth else .015) and (peak - point.price) / peak < .005
            and (point.upper - point.price) / point.price + 1e-10 >= .015 and point.price >= point.vwap):
        return signal(FAST, point, amount, expected, gain)
    return None


def slow_signal(point, bars, per_minute, per_window):
    if len(bars) != 5 or any(a.slot + 1 != b.slot for a, b in zip(bars, bars[1:])):
        return None
    if not bar_segment(bars[-1].slot) or bar_segment(bars[0].slot) != bar_segment(bars[-1].slot):
        return None
    expected = per_window.get(bars[-1].slot, 0)
    sustained = sum((amount := per_minute.get(bar.slot, 0)) > 0 and bar.amount >= 1.5 * amount for bar in bars)
    volume = sum(bar.amount for bar in bars)
    high, low = max(bar.high for bar in bars), min(bar.low for bar in bars)
    gain = bars[-1].close / bars[0].open - 1
    if (expected > 0 and sustained >= 3 and volume >= max(10_000_000, 2 * expected)
            and gain + 1e-10 >= .015 and bars[-1].close >= (high + low) / 2 and point.price >= point.vwap):
        return signal(SLOW, point, volume, expected, gain, sustained=sustained)
    return None


class Tape:
    def __init__(self, stocks, references, cooldowns=()):
        self.stocks = {row["symbol"]: row for row in stocks}
        self.references = references
        self.ticks = defaultdict(deque)
        self.builder = {}
        self.minutes = defaultdict(lambda: deque(maxlen=5))
        self.cooldowns = dict(cooldowns)

    def ingest(self, point):
        phase = segment(point.timestamp)
        if not phase or point.symbol not in self.stocks:
            return None, []
        ticks = self.ticks[point.symbol]
        prev = ticks[-1] if ticks else None
        if prev and point.timestamp <= prev.timestamp:
            return None, []
        if prev and (prev.source != point.source or segment(prev.timestamp) != phase
                     or point.timestamp - prev.timestamp > MAX_GAP
                     or point.amount < prev.amount or point.shares < prev.shares):
            ticks.clear()
            self.builder.pop(point.symbol, None)
            if segment(prev.timestamp) != phase or point.amount < prev.amount:
                self.minutes[point.symbol].clear()
            prev = None
        ticks.append(point)
        cutoff = point.timestamp - 60
        while len(ticks) > 1 and ticks[1].timestamp <= cutoff:
            ticks.popleft()

        completed = self.build_bar(point, prev)
        if completed:
            self.minutes[point.symbol].append(completed)
        minute, window = self.references.get(point.symbol, ({}, {}))
        # Keep the first five minutes as observation only.
        if time_slot(point.timestamp) < 575:
            return completed, []
        signals = []
        if 0 <= cutoff - ticks[0].timestamp <= 6:
            # Minutes are keyed by closing boundary, in (start, end].
            slot = time_slot(ceil(point.timestamp / 60) * 60)
            event = fast_signal(point, ticks[0], max(tick.price for tick in ticks), minute.get(slot, 0),
                                growth_board(point.symbol))
            if event:
                signals.append(event)
        if completed:
            event = slow_signal(point, list(self.minutes[point.symbol]), minute, window)
            if event:
                signals.append(event)
        emitted = []
        for event in signals:
            key = (point.symbol, event["kind"])
            if point.timestamp - self.cooldowns.get(key, 0) >= COOLDOWN:
                self.cooldowns[key] = point.timestamp
                emitted.append(event)
        return completed, emitted

    def rolling(self, point):
        ticks = self.ticks.get(point.symbol)
        if not ticks or not 0 <= point.timestamp - 60 - ticks[0].timestamp <= 6:
            return None, None
        slot = time_slot(ceil(point.timestamp / 60) * 60)
        median_amount = self.references.get(point.symbol, ({}, {}))[0].get(slot, 0)
        amount = point.amount - ticks[0].amount
        return amount, amount / median_amount if median_amount > 0 else None

    def build_bar(self, point, prev):
        symbol = point.symbol
        edge = ceil(point.timestamp / 60) * 60
        old = self.builder.get(symbol)
        if old and old[0] == edge:
            old[2].append(point)
            return None
        anchor = prev if prev and 0 <= edge - 60 - prev.timestamp <= 6 else None
        self.builder[symbol] = (edge, anchor, [point])
        if old is None or edge != old[0] + 60 or old[1] is None or prev is None or old[0] - prev.timestamp > 6:
            return None
        end, start, points = old
        slot = time_slot(end)
        if not bar_segment(slot):
            return None
        prices = [start.price, *(tick.price for tick in points)]
        return Bar(slot, start.price, max(prices), min(prices), prev.price,
                   prev.amount - start.amount, prev.shares - start.shares, point.source + "快照")
