"""Trading-session windows and deterministic tape signals."""

from collections import defaultdict, deque
from dataclasses import replace
from datetime import datetime
from statistics import median

from market_ladder.core.models import Bar
from market_ladder.core.time_utils import bar_segment, minute_end, minute_slot, segment, time_slot
from market_ladder.feeds.market import growth_board
from market_ladder.sprite.resonance import IGNITION, RESEAL, SWEEP

HISTORY = 20
MIN_SAMPLES = 12
COOLDOWN = 300
MAX_GAP = 9
DIRECT_SEAL_GAP = 6
FAST = "60秒点火"
SLOW = "5分钟持续放量"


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


def baseline(history, days, *, width=1):
    amounts = {day: {slot: bar.amount for slot,bar in history.get(day, {}).items()} for day in days[-HISTORY:]}
    return amount_baseline(amounts, days, width=width)


def amount_baseline(history, days, *, width=1, smooth=True):
    """Estimate each slot independently over the latest 20 trading sessions."""
    prior = days[-HISTORY:]
    if len(prior) < MIN_SAMPLES:
        return {}, {}
    by_slot = [history.get(day, {}) for day in prior]
    by_slot = [slots for slots in by_slot if any(amount > 0 for amount in slots.values())]
    if len(by_slot) < MIN_SAMPLES:
        return {}, {}
    totals = {}
    windows = {}
    for slot in set.union(*(set(day) for day in by_slot)):
        samples = [day[slot] for day in by_slot if slot in day]
        if len(samples) >= MIN_SAMPLES and (value := median(samples)) > 0:
            totals[slot] = value
        slots = range(slot - 4, slot + 1)
        if width == 1 and bar_segment(slot) and bar_segment(slot - 4) == bar_segment(slot):
            samples = [sum(day[point] for point in slots) for day in by_slot
                       if all(point in day for point in slots)]
            if len(samples) >= MIN_SAMPLES and (value := median(samples)) > 0:
                windows[slot] = value
    if width == 1 and smooth:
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


def floor_seat_signals(stock, point, prev, anchor, expected, candidates):
    """Use the radar's confirmed episode; the quote loop does no additional I/O."""
    if stock.get("riskBlocked"):
        return []
    failure = stock.get("floorFailureAt")
    cash = window_cash(point, anchor, 60) if anchor else (point.amount-prev.amount if prev else 0.)
    change = point.price / (point.reference or stock["close"]) - 1

    def event(kind, stage):
        result = signal(kind, point, cash, expected or 1, change, stage=stage)
        if not expected:
            result.update(baseline=None, multiple=None)
        return [result]

    if (failure and failure >= stock.get("floorJoined", 0)
            and 0 <= point.timestamp-failure <= 20 and not stock.get("floorHeld")):
        return event("回封跌停警示", "撬板失败埋人")
    if not stock.get("floorHeld") or not prev or not stock.get("floorSince"):
        return []
    if point.timestamp < stock["floorSince"] or point.amount <= prev.amount:
        return []
    if point.price >= point.upper-.001 and prev.price < prev.upper-.001:
        return event("反核涨停", "撬板后涨停")
    if any(e["kind"] in (SWEEP, RESEAL) for e in candidates):
        return event("反核冲板", "撬板后放量冲板")
    crossed = prev.price < prev.vwap and point.price >= point.vwap and point.price > prev.price
    if crossed and cash >= max(5_000_000, 1.5*expected):
        return event("弱转强", "撬板后放量站上VWAP")
    return []


class Tape:
    def __init__(self, stocks, references, cooldowns=()):
        self.stocks = {row["symbol"]: row for row in stocks}
        self.references = references
        self.ticks = defaultdict(deque)
        self.clamped_raw = {}  # Raw counters only while a feed is catching up to a handover.
        self.builder = {}
        self.minutes = defaultdict(lambda: deque(maxlen=5))
        self.cooldowns = dict(cooldowns)
        self.touched = set()
        self.opened = set()
        self.holding_peaks = {}
        self.holding_above = set()

    def holding_risks(self, stock, point):
        symbol, price = point.symbol, point.price
        high = max(price, point.day_high or price, self.holding_peaks.get(symbol,price))
        self.holding_peaks[symbol] = high
        if price > point.vwap:
            self.holding_above.add(symbol)
        kinds = []
        if stock.get("stopLoss") and price <= stock["stopLoss"]:
            kinds.append("持仓破止损")
        if price < point.vwap and symbol in self.holding_above and price <= high * .975 + 1e-9:
            kinds.append("持仓破均价")
            self.holding_above.discard(symbol)
        if high >= point.upper-.001 and price <= point.upper*.985 + 1e-9:
            kinds.append("持仓炸板风险")
        result = []
        for kind in kinds:
            key = (symbol,kind)
            if point.timestamp - self.cooldowns.get(key,0) < COOLDOWN:
                continue
            self.cooldowns[key] = point.timestamp
            reference = point.reference or stock.get("close")
            result.append(dict(kind=kind,holdingRisk=True,symbol=symbol,time=point.timestamp,
                               price=price,vwap=round(point.vwap,4),source=point.source,amount=point.amount,
                               gain=round((price/reference-1)*100,4) if reference else None,
                               drawdown=round((price/high-1)*100,4),multiple=None,baseline=None))
        return result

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
            raw_amount, raw_shares = self.clamped_raw.pop(point.symbol, (prev.amount, prev.shares))
            if point.source != prev.source:
                # Different wire precision for cash and whole-lot rounding for shares.
                raw_amount = prev.amount - max(200.0, prev.amount * 1e-5)
                raw_shares = prev.shares - 100
            if (segment(prev.timestamp) != phase or point.timestamp - prev.timestamp > MAX_GAP
                    or point.amount < raw_amount or point.shares < raw_shares):
                ticks.clear()
                self.builder.pop(point.symbol, None)
                self.minutes[point.symbol].clear()
                prev = None
            elif point.amount < prev.amount or point.shares < prev.shares:
                self.clamped_raw[point.symbol] = (point.amount, point.shares)
                point = replace(point, amount=max(prev.amount, point.amount), shares=max(prev.shares, point.shares))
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
        stock = self.stocks[point.symbol]
        risks = self.holding_risks(stock,point) if stock.get("holding") else []
        # Sell-side risk remains active during the opening observation window.
        if time_slot(point.timestamp) < 575 or stock.get("holdingOnly"):
            if sealed:
                self.opened.discard(point.symbol)
            return completed, risks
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
        if stock.get("radarFloor"):
            signals = floor_seat_signals(stock, point, prev, anchor60, expected, signals)
        emitted = list(risks)
        for event in signals:
            if stock.get("radarTemporary") and not stock.get("radarFloor") and event["kind"] != RESEAL:
                if event["kind"] == IGNITION and was_open and anchor60 and anchor60.price < anchor60.vwap:
                    event = {**event,"kind":"弱转强","stage":"开板后重上均价线"}
                else:
                    continue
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
        ticks = self.ticks.get(point.symbol)
        if ticks and ticks[-1].timestamp == point.timestamp:
            point = ticks[-1]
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


    def open_minutes(self):
        """Snapshot valid open bars from the dense in-memory polling stream."""
        result = {}
        for symbol, (edge, start, ticks) in self.builder.items():
            latest = ticks[-1]
            slot = minute_slot(latest.timestamp)
            if start is not None and time_slot(edge) == slot and bar_segment(slot):
                result[symbol] = {"slot": slot, "price": latest.price, "vwap": latest.vwap,
                                  "amount": latest.amount - start.amount, "stamp": latest.timestamp}
        return result
