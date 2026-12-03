"""Quotes and bars shared by feeds, storage and signals."""

from dataclasses import dataclass, replace

from market_ladder.core.time_utils import observation_stamp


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
        return observation_stamp(self.timestamp, self.observed_at)
