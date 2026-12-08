"""Qualifying transitions for the shared Feishu delivery queue."""
from market_ladder.limit.hours import clock, continuous
from market_ladder.limit.floor import OPEN, RELOCK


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
    if not continuous(stamp):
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


def floor_hours(stamp):
    wall = clock(stamp)
    return "09:35:00" <= wall <= "11:30:00" or "13:00:00" <= wall < "14:57:00"


def floor_notices(frame, events):
    now = frame["updated"]
    if not floor_hours(now):
        return
    rows = {r["symbol"]:r for r in frame.get("floors", ()) if not r["riskBlocked"]}
    new_open = False
    for event in events:
        row = rows.get(event["symbol"])
        kind = event["kind"]
        if (not row or kind not in (OPEN, RELOCK) or not 0 <= now-event["stamp"] <= 30
                or not floor_hours(event["stamp"])):
            continue
        if kind == OPEN and row["held"]:
            new_open = True
        if not row["prominent"] or (kind == OPEN and not row["held"]):
            continue
        key = f"floor:{row['symbol']}:{kind}:{event['cycle']}"
        if kind == RELOCK:
            yield key, f"⚠️ 撬板失败埋人 · {row['name']} 回封跌停 · 情绪承压"
        else:
            labels = " · ".join([*row["labels"], *row["concepts"][:1]])
            yield key, (f"高标放量撬板 · {row['name']}（{labels}）· 窗口成交 {event['amount']/10000:,.0f}万"
                        f" · 现 {event['change']:+.1f}% · 关注同板块核心联动")
    cohort = [r for r in rows.values() if r["held"] and r["unseal_time"] is not None
              and 0 <= now-r["unseal_time"] <= 600 and floor_hours(r["unseal_time"])]
    if new_open and len(cohort) >= 3 and any(r["prominent"] for r in cohort):
        yield f"floor-wave:{int(now // 600)}", f"跌停批量撬板 · 10分钟内 {len(cohort)} 只放量打开（亏钱效应收敛试探）"


def notices(frame, events, previous, watched):
    now = frame["updated"]
    if not continuous(now):
        return
    stats = frame["metrics"]
    yield from floor_notices(frame, events)
    yield from sector_notices(frame)
    before = previous.get("confirmedHeight") or 0
    height_now = stats["confirmedHeight"]
    confirmed_high = max(before, height_now)
    if before and height_now>before:
        yield f"height:{height_now}", f"高标被超越 · {height_now} 板 · "+"、".join(r["name"] for r in frame["stocks"] if r["streak"]==height_now)
    last_turn = {}
    for event in events:
        if not continuous(event["stamp"]):
            continue
        kind, symbol = event["kind"],event["symbol"]
        if kind not in ("封板","开板","回封"):
            continue
        high = confirmed_high >= 2 and event["level"] >= confirmed_high and kind != "封板"
        if high or symbol in watched:
            if kind in ("开板", "回封"):
                if event["stamp"] - last_turn.get(symbol, 0) < 60:
                    continue
                last_turn[symbol] = event["stamp"]
            yield f"{symbol}:{kind}:{event['stamp']}", f"{clock(event['stamp'])} {'高标' if high else '观察池'} · {event['name']} {kind}"
    previous_alerts = sentiment_alerts(previous, previous.get("asOf"))
    for key, line in sentiment_alerts(stats, now).items():
        if key not in previous_alerts:
            yield key, line
