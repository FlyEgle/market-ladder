"""Qualifying transitions for the shared Feishu delivery queue."""
from market_ladder.limit.engine import clock


def recent_members(group, stamp):
    return {r["symbol"]:r["name"] for r in group["members"] if 0 <= stamp-r["time"] <= 600}


def same_wave(left, right):
    # A three-stock cohort and the same cohort plus one stock are one wave.
    return 4 * len(left & right) >= 3 * len(left | right)


def sector_notices(frame):
    ranked = []
    for group in frame["sectors"]:
        size = group.get("size")
        if size is None or not 0 < size <= 250:
            continue
        members = recent_members(group, frame["updated"])
        if len(members) >= 3:
            ranked.append((-len(members)/size, size, group["name"], members))
    selected = []
    for _, _, name, members in sorted(ranked, key=lambda row: row[:3]):
        symbols = set(members)
        if any(same_wave(symbols, prior) for prior in selected):
            continue
        selected.append(symbols)
        yield "sector:"+name, "主线成型 · "+name+" · "+"、".join(members.values())


def sentiment_alerts(metrics, stamp):
    wall = clock(stamp)
    if wall is None:
        return {}
    alerts = {}
    rate = metrics.get("blowRate")
    if wall >= "09:45:00" and metrics.get("touched", 0) >= 15 and rate is not None and rate > .4:
        alerts["blow-40"] = f"炸板率升至 {rate:.1%}"
    cohort = metrics.get("previousCount", 0)
    samples = metrics.get("premiumSamples", 0)
    premium = metrics.get("premium")
    if (wall >= "09:35:00" and cohort > 0 and samples >= 10 and samples*2 >= cohort
            and premium is not None and premium < 0):
        alerts["premium-negative"] = f"昨日涨停平均溢价为负 · {premium:.2f}%（{samples}/{cohort} 只）"
    return alerts


def notices(frame, events, previous, watched):
    now = frame["updated"]
    stats = frame["metrics"]
    yield from sector_notices(frame)
    old_height = max((r["level"] for r in previous.get("highest",())),default=0)
    height = max((r["level"] for r in stats["highest"]),default=0)
    before = previous.get("confirmedHeight")
    if before and stats["confirmedHeight"]>before:
        height_now=stats["confirmedHeight"]
        yield f"height:{height_now}", f"高标被超越 · {height_now} 板 · "+"、".join(r["name"] for r in frame["stocks"] if r["streak"]==height_now)
    for event in events:
        kind, symbol = event["kind"],event["symbol"]
        if kind not in ("封板","开板","回封"):
            continue
        high = event["level"]>=max(2,old_height,height) and kind!="封板"
        if high or symbol in watched:
            yield f"{symbol}:{kind}:{event['stamp']}", f"{clock(event['stamp'])} {'高标' if high else '观察池'} · {event['name']} {kind}"
    previous_alerts = sentiment_alerts(previous, previous.get("asOf"))
    for key, line in sentiment_alerts(stats, now).items():
        if key not in previous_alerts:
            yield key, line
