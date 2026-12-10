"""Local exchange sessions and ex-rights-aware returns for private review ledgers."""
import datetime as dt
import json
import math
from bisect import bisect_right
from functools import cached_property

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.paths import CONFIG_DIR


def ledger_config():
    return json.loads((CONFIG_DIR / "review_ledgers.json").read_text(encoding="utf-8"))


def positive(value):
    try:
        number = float(value)
        return number if number > 0 and math.isfinite(number) else None
    except (ValueError, TypeError, OverflowError):
        return None


def next_weekday(day):
    candidate = dt.date.fromisoformat(day) + dt.timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += dt.timedelta(days=1)
    return candidate.isoformat()


class LedgerMarket:
    """One report's read cache. Each horizon counts exchange days, including stock suspensions."""

    def __init__(self, db, now):
        self.db = db
        if isinstance(now, dt.datetime):
            now = now.astimezone(SHANGHAI) if now.tzinfo else now
            today = now.date()
            self.close_through = (today if now.time() >= dt.time(15) else today - dt.timedelta(days=1)).isoformat()
        else:
            today = now
            self.close_through = today.isoformat()
        self.today = today.isoformat()
        self._prices = {}

    @cached_property
    def _official(self):
        return tuple(r[0] for r in self.db.execute("SELECT day FROM sprite_sessions ORDER BY day"))

    @cached_property
    def _edges(self):
        # An archive gives the exchange's previous session. A dated observation
        # pool gives its verified next session, including across exchange holidays.
        links = set(zip(self._official, self._official[1:]))
        links.update((prev, day) for day, prev in self.db.execute(
            "SELECT day,json_extract(payload,'$.previousDate') FROM session") if prev and prev < day)
        links.update(self.db.execute("SELECT source_day,target_day FROM observation_pool WHERE source_day<target_day"))
        return links

    @cached_property
    def _days(self):
        dates = set(self._official)
        dates.update(day for pair in self._edges for day in pair)
        dates.update(row[0] for row in self.db.execute(
            "SELECT day FROM session UNION SELECT DISTINCT day FROM market_daily_quotes"))
        return tuple(sorted(dates))

    def known_day(self, day):
        if day in self._days:
            return True
        if dt.date.fromisoformat(day).weekday() >= 5:
            return False
        if self._official and self._official[0] <= day <= self._official[-1]:
            return False
        if any(before < day < after for before, after in self._edges):
            return False
        return None

    def path(self, day, n):
        if self.known_day(day) is not True:
            return "unknown", []
        start = bisect_right(self._days, day)
        dates = self._days[start:start+n]
        previous = day
        for date in dates:
            if date > self.close_through:
                return "pending", []
            if (previous, date) not in self._edges and next_weekday(previous) != date:
                return "unknown", []
            previous = date
        if len(dates) < n:
            # No evidence of a completed subsequent session yet. A stale
            # calendar is not proof that the required horizon is still in the future.
            gap = (dt.date.fromisoformat(self.close_through) - dt.date.fromisoformat(previous)).days
            if n - len(dates) <= gap and next_weekday(previous) <= self.close_through:
                return "unknown", []
            return "pending", []
        return "ready", list(dates)

    def _quote(self, symbol, day):
        key = (symbol, day)
        if key in self._prices:
            return self._prices[key]
        value = (None, None)
        if day <= self.close_through:
            bar = self.db.execute("SELECT close,previous,amount FROM market_daily_quotes WHERE day=? AND symbol=?",
                                  (day, symbol)).fetchone()
            if bar and positive(bar[2]):
                value = positive(bar[0]), positive(bar[1])
            if not bar or (positive(bar[2]) and None in value):
                raw = self.db.execute("SELECT json_extract(payload,?),json_extract(payload,?) FROM session WHERE day=?",
                                      (f'$.marketQuotes.{symbol}', f'$.observationQuotes.{symbol}', day)).fetchone()
                for item in (raw or ()):
                    if item:
                        quote = json.loads(item)
                        if positive(quote.get("amount")):
                            value = value[0] or positive(quote.get("close")), value[1] or positive(quote.get("previous"))
                        if all(value):
                            break
        self._prices[key] = value
        return value

    def stock_close(self, symbol, day):
        return self._quote(symbol, day)[0]

    def stock_bar(self, symbol, day):
        bar = self._quote(symbol, day)
        return bar if all(bar) else None

    def stock_factor(self, symbol, days):
        factor = 1.0
        for day in days:
            bar = self.stock_bar(symbol, day)
            if bar is None:
                return None
            factor *= bar[0] / bar[1]
        return positive(factor) if days else None
