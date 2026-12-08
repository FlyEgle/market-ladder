"""Shanghai sessions for the market-wide radar, including its closing auction."""
import datetime as dt

from market_ladder.core.time_utils import SHANGHAI


def clock(stamp):
    return dt.datetime.fromtimestamp(stamp,SHANGHAI).strftime("%H:%M:%S") if stamp is not None else None


def closing_auction(stamp):
    return stamp is not None and "14:57:00" <= clock(stamp) < "15:00:00"


def continuous(stamp):
    if stamp is None:
        return False
    t = dt.datetime.fromtimestamp(stamp, SHANGHAI).time()
    return dt.time(9,30) <= t <= dt.time(11,30) or dt.time(13) <= t < dt.time(14,57)
