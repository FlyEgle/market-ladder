"""Trading-session windows and deterministic tape signals."""

from collections import defaultdict, deque
from dataclasses import dataclass, replace
from datetime import datetime
from math import floor
from statistics import median

from market_data import SHANGHAI, growth_board
from dragon import IGNITION, RESEAL, SWEEP

HISTORY = 20
MIN_SAMPLES = 12
COOLDOWN = 300
MAX_GAP = 9
DIRECT_SEAL_GAP = 6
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


def minute_end(timestamp):
    return (floor(timestamp / 60) + 1) * 60


def observation_stamp(exchange, observed):
    if observed is None:
        return exchange
    phase = segment(exchange)
    if not phase or segment(observed) == phase:
        return observed
    close = datetime.fromtimestamp(exchange, SHANGHAI).replace(
        hour=11 if phase == 1 else 14, minute=30 if phase == 1 else 55, second=0, microsecond=0)
    return min(observed, close.timestamp())


def window_cash(point, anchor, seconds):
    elapsed = point.timestamp - anchor.timestamp
    return max(0, point.amount - anchor.amount) * seconds / elapsed if elapsed > 0 else 0


def expected_cash(reference, end, seconds):
    start = end - seconds
    total = 0.
    while start < end:
        edge = minute_end(start)
        amount = reference.get(time_slot(edge), 0)
        if amount <= 0 or not bar_segment(time_slot(edge)):
            return 0.
        last = min(end, edge)
        total += amount * (last - start) / 60
        start = last
    return total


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
    day_high: float | None = None
    observed_at: float | None = None

    @property
    def sample_time(self):
        return observation_stamp(self.timestamp, self.observed_at)

    def at_observation(self):
        return replace(self, timestamp=self.sample_time, observed_at=None) if self.observed_at is not None else self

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
    by_slot = [slots for slots in by_slot if any(bar.amount > 0 for bar in slots.values())]
    if len(by_slot) < MIN_SAMPLES:
        return {}, {}
    totals = {}
    windows = {}
    for slot in set.union(*(set(day) for day in by_slot)):
        samples = [day[slot].amount for day in by_slot if slot in day]
        if len(samples) >= MIN_SAMPLES and (value := median(samples)) > 0:
            totals[slot] = value
        slots = range(slot - 4, slot + 1)
        if width == 1 and bar_segment(slot) and bar_segment(slot - 4) == bar_segment(slot):
            samples = [sum(day[point].amount for point in slots) for day in by_slot
                       if all(point in day for point in slots)]
            if len(samples) >= MIN_SAMPLES and (value := median(samples)) > 0:
                windows[slot] = value
    if width == 1:
        raw = totals
        totals = raw.copy()
        for slot in raw:
            phase = bar_segment(slot)
            if (phase and slot-1 > 575 and bar_segment(slot-1) == bar_segment(slot+1) == phase
                    and slot-1 in raw and slot+1 in raw):
                totals[slot] = .25*raw[slot-1] + .5*raw[slot] + .25*raw[slot+1]
    return totals, windows


def signal(kind, point, amount, median_amount, gain, **extra):
    return {"kind": kind, "symbol": point.symbol, "time": point.timestamp, "price": point.price,
            "amount": round(amount), "baseline": round(median_amount), "multiple": round(amount / median_amount, 4),
            "gain": round(gain * 100, 4), "vwap": round(point.vwap, 4), "source": point.source, **extra}


def fast_signal(point, anchor, peak, expected, growth):
    amount = window_cash(point, anchor, 60)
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
        self.touched = set()
        self.opened = set()

    def ingest(self, point):
        point = point.at_observation()
        phase = segment(point.timestamp)
        if not phase or point.symbol not in self.stocks:
            return None, []
        ticks = self.ticks[point.symbol]
        prev = ticks[-1] if ticks else None
        if prev and point.timestamp <= prev.timestamp:
            return None, []
        previous_point = prev
        if prev:
            discontinuous = (segment(prev.timestamp) != phase or point.timestamp - prev.timestamp > MAX_GAP
                             or point.amount < prev.amount or point.shares < prev.shares)
            uncertain_switch = (point.source != prev.source and
                                (point.amount, point.shares, point.price) != (prev.amount, prev.shares, prev.price))
            if discontinuous or uncertain_switch:
                ticks.clear()
                self.builder.pop(point.symbol, None)
                if discontinuous:
                    self.minutes[point.symbol].clear()
                prev = None
        ticks.append(point)
        cutoff = point.timestamp - 60
        while len(ticks) > 1 and ticks[1].timestamp <= cutoff:
            ticks.popleft()

        completed = self.build_bar(point, prev)
        if completed:
            self.minutes[point.symbol].append(completed)
        minute, per_window = self.references.get(point.symbol, ({}, {}))
        sealed = point.price >= point.upper-.001
        was_touched = point.symbol in self.touched
        if ((point.day_high is not None and point.day_high >= point.upper-.001)
                or (previous_point and previous_point.price >= previous_point.upper-.001)):
            self.touched.add(point.symbol)
        if point.symbol in self.touched and not sealed:
            self.opened.add(point.symbol)
        was_open = point.symbol in self.opened
        if sealed:
            self.touched.add(point.symbol)
        # Keep the first five minutes as observation only.
        if time_slot(point.timestamp) < 575:
            if sealed:
                self.opened.discard(point.symbol)
            return completed, []
        signals = []
        if completed and (slow := slow_signal(point, tuple(self.minutes[point.symbol]), minute, per_window)):
            signals.append(slow)
        expected = expected_cash(minute, point.timestamp, 60)
        anchor60 = self.anchor(point, 60)
        anchor30 = self.anchor(point, 30)
        if sealed and prev and prev.price < prev.upper-.001 and point.price >= point.vwap:
            seconds = point.timestamp - prev.timestamp
            amount = point.amount - prev.amount
            step_baseline = expected_cash(minute, point.timestamp, seconds)
            if not step_baseline and anchor30:
                step_baseline = window_cash(prev, anchor30, seconds)
            direct = seconds <= DIRECT_SEAL_GAP and amount >= max(3e6, 1.5 * step_baseline)
            if direct and (was_open or not was_touched):
                kind = RESEAL if was_open else SWEEP
                stage = "一笔直封涨停"
                if was_open:
                    stage = "2进3 换手回封" if self.stocks[point.symbol].get("streak") == 2 else "换手回封"
                signals.append(signal(kind, point, amount, step_baseline or 3e6, point.price/prev.price-1, stage=stage))
        if anchor30 and prev and (point.price, point.amount) != (prev.price, prev.amount):
            recent = [tick for tick in ticks if tick.timestamp >= anchor30.timestamp]
            pushes = sum(b.price > a.price and b.amount>a.amount for a,b in zip(recent,recent[1:]))
            gain30 = point.price / anchor30.price - 1
            cash30 = window_cash(point, anchor30, 30)
            growth = growth_board(point.symbol)
            peak = max(tick.price for tick in ticks)
            if anchor60 and expected>0 and not sealed and point.price>=point.vwap and pushes>=3:
                amount60 = window_cash(point, anchor60, 60)
                gain60 = point.price/anchor60.price-1
                if (amount60>=max(5e6,2.5*expected) and gain60+1e-10 >= (.025 if growth else .015)
                        and gain30>=.004 and (peak-point.price)/peak < .005):
                    signals.append(signal(IGNITION,point,amount60,expected,gain60,speed30=round(gain30*100,4),pushes=pushes))
            near = (point.upper-point.price)/point.upper <= .02
            previous30 = window_cash(anchor30, anchor60, 30) if anchor60 else 0
            comparison = expected_cash(minute, point.timestamp, 30) or previous30
            hot = comparison>0 and cash30>=max(3e6,1.5*comparison) and pushes>=2
            if point.price >= point.vwap:
                if (sealed and was_open and prev and prev.price < prev.upper-.001 and point.price > prev.price
                        and comparison>0 and cash30>=max(3e6,1.5*comparison) and not any(event["kind"]==RESEAL for event in signals)):
                    stage = "2进3 换手回封" if self.stocks[point.symbol].get("streak")==2 else "换手回封"
                    signals.append(signal(RESEAL,point,cash30,comparison,point.price/prev.price-1,stage=stage,pushes=pushes))
                elif hot and near and not sealed and gain30 >= (.012 if growth else .008):
                    signals.append(signal(SWEEP,point,cash30,comparison,gain30,pushes=pushes))
        if sealed:
            self.opened.discard(point.symbol)
        emitted = []
        for event in signals:
            key = (point.symbol, event["kind"])
            if point.timestamp - self.cooldowns.get(key, 0) >= COOLDOWN:
                self.cooldowns[key] = point.timestamp
                emitted.append(event)
        return completed, emitted

    def anchor(self, point, seconds):
        cutoff = point.timestamp-seconds
        return min((row for row in self.ticks.get(point.symbol, ()) if abs(cutoff-row.timestamp) <= 6),
                   key=lambda row: abs(cutoff-row.timestamp), default=None)

    def speed(self, point, seconds):
        point = point.at_observation()
        anchor = self.anchor(point, seconds)
        return (point.price/anchor.price-1)*100 if anchor else None

    def rolling(self, point):
        point = point.at_observation()
        anchor = self.anchor(point, 60)
        if not anchor:
            return None, None
        expected = expected_cash(self.references.get(point.symbol, ({}, {}))[0], point.timestamp, 60)
        amount = window_cash(point, anchor, 60)
        return amount, amount / expected if expected else None

    def build_bar(self, point, prev):
        symbol = point.symbol
        edge = minute_end(point.timestamp)
        old = self.builder.get(symbol)
        if old and old[0] == edge:
            old[2].append(point)
            return None
        on_edge = point.timestamp == edge - 60
        # An exact-boundary sample closes the old minute and seeds the new
        # one. A poll just after the boundary carries the last known value.
        boundary = point if on_edge else prev
        self.builder[symbol] = (edge, boundary, [point])
        if old is None or edge != old[0] + 60 or old[1] is None or boundary is None:
            return None
        end, start, points = old
        slot = time_slot(end)
        if not bar_segment(slot):
            return None
        prices = [start.price, boundary.price, *(tick.price for tick in points)]
        return Bar(slot, start.price, max(prices), min(prices), boundary.price,
                   boundary.amount - start.amount, boundary.shares - start.shares, boundary.source + "快照")
