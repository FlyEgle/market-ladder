"""Shanghai trading time and right-labelled minute slots."""

from datetime import datetime
from math import floor
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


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


def day_time(day, time):
    return datetime.combine(day, time, SHANGHAI)


def minute_slot(timestamp):
    """Right label for a quote, including the exact terminal session sample."""
    slot = time_slot(timestamp)
    return slot if slot in (690, 895) and timestamp % 60 == 0 else time_slot(minute_end(timestamp))
