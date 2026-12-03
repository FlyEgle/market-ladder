"""Auction, index resonance and rolling sector confirmation rules."""

from collections import defaultdict, deque
from dataclasses import dataclass, replace
from statistics import median

from market_data import decimal, growth_board, risky_name

INDEX = "sz399001"
IGNITION = "半路点火"
SWEEP = "扫板冲板"
RESEAL = "分歧转一致"
RESONANCE = "板块集体异动"


@dataclass(frozen=True)
class IndexQuote:
    timestamp: float
    price: float
    amount: float
    reference: float
    source: str
    observed_at: float | None = None

    @property
    def sample_time(self):
        from sprite_signals import observation_stamp
        return observation_stamp(self.timestamp, self.observed_at)


def classify_auction(stocks, rows, stamp):
    result = []
    for stock in stocks:
        quote = rows.get(stock["symbol"], {})
        tick = quote.get("stamp", "")
        if not tick.startswith(stamp) or not "092500" <= tick[8:] < "093000" or risky_name(quote.get("name")):
            continue
        last, previous, cash, prior = (decimal(item) for item in
            (quote.get("close"), quote.get("previous"), quote.get("amount"), stock.get("amount")))
        if last is None or last <= 0 or previous is None or previous <= 0 or cash is None or cash < 0:
            continue
        gap = float((last / previous - 1) * 100)
        share = float(cash / prior) if prior and prior > 0 else None
        category = "观察"
        upper, low, hard = (12, -5, -10) if growth_board(stock["symbol"]) else (7, -3, -7)
        tone = "neutral"
        if 2 <= gap <= upper and cash >= 10_000_000 and share is not None and share >= .08:
            category = "超预期 · 弱转强关注"
            tone = "positive"
        elif stock.get("streak") and gap <= low:
            category = "核按钮风险 · 放弃关注" if gap <= hard else "低开风险 · 执行止损纪律"
            tone = "risk"
        result.append({"symbol":stock["symbol"], "name":stock["name"], "code":stock["code"], "gap":round(gap,4),
                       "amount":float(cash), "ratio":share, "label":category, "tone":tone, "stamp":tick[8:], "advance":stock.get("advance")})
    return sorted(result, key=lambda row: (row["label"]=="观察", -abs(row["gap"]), row["symbol"]))


class IndexTape:
    def __init__(self):
        self.points = deque()
        self.state = {}

    def ingest(self, point):
        from sprite_signals import segment, window_cash
        if point.observed_at is not None:
            point = replace(point, timestamp=point.sample_time, observed_at=None)
        if not segment(point.timestamp) or (self.points and point.timestamp <= self.points[-1].timestamp):
            return self.state
        if self.points and (point.source != self.points[-1].source or point.amount < self.points[-1].amount
                            or segment(point.timestamp) != segment(self.points[-1].timestamp)
                            or point.timestamp-self.points[-1].timestamp > 17):
            self.points.clear()
        self.points.append(point)
        cutoff = point.timestamp-243
        while len(self.points)>1 and self.points[1].timestamp<cutoff:
            self.points.popleft()

        def anchor(seconds):
            cutoff = point.timestamp-seconds
            return next((row for row in reversed(self.points) if 0 <= cutoff-row.timestamp <= 16),None)

        one, two, three, four = (anchor(seconds) for seconds in (60,120,180,240))
        gain60 = (point.price/one.price-1)*100 if one else None
        gain180 = (point.price/three.price-1)*100 if three else None
        base = median([window_cash(new, old, 60) for new, old in ((one,two),(two,three),(three,four))]) if all((one,two,three,four)) else 0
        multiple = window_cash(point, one, 60)/base if one and base>0 else None
        self.state = {"price":point.price,"change":(point.price/point.reference-1)*100,"speed":gain60,"speed3m":gain180,
                      "multiple":multiple,"time":point.timestamp,"source":point.source,
                      "resonant":bool(gain60 is not None and gain60 >= .12 and gain180 is not None
                                      and gain180>0 and multiple is not None and multiple >= 1.25)}
        return self.state


class SectorTape:
    def __init__(self, sectors):
        self.groups = {row["key"]:row for row in sectors if row["kind"]=="concept"}
        self.hits = defaultdict(dict)
        self.last = {}

    def ingest(self, event):
        symbol, stamp = event["symbol"], event["time"]
        emitted = []
        for key,group in self.groups.items():
            if symbol not in group["codes"]:
                continue
            members = self.hits[key]
            for old in list(members):
                if stamp-members[old]["time"]>180:
                    del members[old]
            members[symbol]=event
            if len(members)>=2 and stamp-self.last.get(key,0)>=180:
                self.last[key]=stamp
                emitted.append({**event, "kind":RESONANCE, "sector":key, "sectorName":group["name"],
                                "members":sorted(members), "window":180})
        return emitted
