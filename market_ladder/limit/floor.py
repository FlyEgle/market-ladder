"""Down-limit transitions inferred from observed books and cumulative turnover (yuan)."""
from market_ladder.feeds.market import growth_board

LOCKED = "跌停封死"
SHRINK = "封单急减"
OPEN = "放量撬板"
STRONG = "撬板转强"
RELOCK = "回封跌停"
CLOSE_OPEN = "撬板收盘"
CLOSE_DOWN = "跌停收盘"
CLOSE_QUIET = "脱离跌停收盘"

FINISHED = {CLOSE_OPEN, CLOSE_DOWN, CLOSE_QUIET}


def floor_row(symbol, name, concepts):
    return dict(symbol=symbol, name=name, concepts=concepts, state="", first_down=None,
                sell_seal_peak=0, sell_seal_now=None, amount60=0, unseal_time=None,
                unseal_amount=None, rebound=0, aboveVwap=None, re_down_count=0, failed=False,
                visible=False, held=False, changed=0, updated=0, samples=[], lockSince=None,
                awaySince=None, cycle=0, episodeStart=None, lastLockAt=None,
                lastLockAmount=None, lastLockPeak=0, pendingPeak=0)


def transition(row, state, now, source, events):
    if state == row["state"]:
        return
    row.update(state=state, changed=now)
    if state in {SHRINK, OPEN, STRONG, RELOCK}:
        row["visible"] = True
    events.append(dict(symbol=row["symbol"], name=row["name"], stamp=now, kind=state,
                       source=source, cycle=row["cycle"], amount=row["unseal_amount"],
                       change=row.get("change"), rebound=row["rebound"]))


def tolerance(source):
    return 65 if source == "腾讯" else 15


def snapshot(rows, now):
    private = {"samples", "lockSince", "awaySince", "episodeStart", "pendingPeak"}
    def public(row):
        return {k:v for k,v in row.items() if k not in private}
    floors, watch = [], []
    for row in rows:
        if row["visible"]:
            floors.append(public(row))
        if (row["state"] == LOCKED and row["prominent"] and row["sell_seal_now"]
                and row.get("lastLockAt") == row["updated"] and now-row["updated"] <= tolerance(row.get("source"))
                and row.get("close") == row.get("lower")):
            watch.append(public(row))
    watch.sort(key=lambda r: (r["sell_seal_now"], -r["sell_seal_peak"], r["symbol"]))
    floors.sort(key=lambda r:(not r["prominent"], -r["changed"], r["symbol"]))
    metrics = dict(floorUnsealed=sum(r["held"] for r in floors),
                   floorFailed=sum(r["failed"] for r in floors),
                   floorProminentUnsealed=sum(r["held"] and r["prominent"] for r in floors))
    metrics["floorWatchCount"] = len(watch)
    return floors, watch[:10], metrics


def settle(row, down, now, source, events):
    if row["first_down"] is not None and row["state"] not in FINISHED:
        row["updated"] = now
        row["held"] = row["held"] and not down
        if not down and not row["visible"]:
            row.update(state=CLOSE_QUIET, changed=now)
            return
        transition(row, CLOSE_DOWN if down else CLOSE_OPEN, now, source, events)


def observe(row, q, now, wall, quote_wall, prior_amount, events, *, closing):
    if now < row["updated"] or (row["state"] in FINISHED and not closing):
        return
    lower, price, amount = q["lower"], q["close"], q["amount"]
    vwap = q.get("vwap")
    if closing:
        if quote_wall >= "15:00:00":
            row.update(close=price, updated=now, change=q["change"], rebound=100*(price/lower-1),
                       sell_seal_now=q.get("sell_fund"), vwap=vwap,
                       aboveVwap=price >= vwap if vwap else None)
            settle(row, price == lower, now, q["source"], events)
        return
    # Do not bridge an auction, lunch, stale morning quote, source switch or counter reset.
    def session(clock):
        if "09:30:00" <= clock <= "11:30:00":
            return 1
        if "13:00:00" <= clock < "14:57:00":
            return 2
        return 0
    phase = session(wall)
    if not phase or phase != session(quote_wall):
        return
    samples = row["samples"]
    reset_anchor = row.get("phase") != phase or (bool(samples) and amount < samples[-1][1])
    if reset_anchor:
        row.update(lastLockAt=None, lastLockAmount=None, lastLockPeak=0, episodeStart=None)
    if reset_anchor or not samples or now - row["updated"] > tolerance(q["source"]) or row.get("source") != q["source"]:
        samples.clear()
        # A still-locked book can resume on another feed at a much smaller queue.
        same_lock = row.get("lastLockAt") == row["updated"] and now-row["updated"] <= 600
        row.update(lockSince=None, awaySince=None, pendingPeak=row["lastLockPeak"] if same_lock else 0)
    fund = q.get("sell_fund")
    at_floor = price == lower
    locked = at_floor and q.get("down_book") is True
    away = price > lower and q.get("ask") is not None and q["ask"] > lower
    row.update(updated=now, source=q["source"], phase=phase, close=price, previous=q["previous"],
               lower=lower, change=q["change"], sell_seal_now=fund, vwap=vwap,
               aboveVwap=price >= vwap if vwap else None, rebound=100*(price/lower-1))
    if locked:
        row["sell_seal_peak"] = max(row["sell_seal_peak"], fund or 0)
        row["pendingPeak"] = max(row.get("pendingPeak", 0), fund or 0)
    else:
        row["pendingPeak"] = 0
    row["lockSince"] = (row["lockSince"] or now) if locked else None
    row["awaySince"] = (row["awaySince"] or now) if away else None
    samples[:] = [point for point in samples if now - point[0] <= 180]
    samples.append((now, amount, fund))
    minute = [p for p in samples if now-p[0] <= 60]
    anchors = (p for p in samples if 30 <= now-p[0] <= 90)
    nearest = min(anchors, key=lambda p: abs(now-p[0]-60), default=None)
    row["amount60"] = (amount-nearest[1]) * 60 / (now-nearest[0]) if nearest else 0
    if locked and now-row["lockSince"] >= 6:
        row.update(lastLockAt=now, lastLockAmount=amount, lastLockPeak=row["pendingPeak"],
                   episodeStart=row["lockSince"])
        if row["first_down"] is None:
            row["first_down"] = row["lockSince"]
            transition(row, LOCKED, now, q["source"], events)
        elif row["held"]:
            row.update(held=False, failed=True, re_down_count=row["re_down_count"]+1,
                       episodeStart=row["lockSince"], failureAt=now)
            transition(row, RELOCK, now, q["source"], events)
    if row["first_down"] is None:
        return
    if row["held"]:
        if row["state"] == OPEN and away and (row["aboveVwap"] or q["change"] >= -3):
            transition(row, STRONG, now, q["source"], events)
        return
    if row.get("lastLockAt") is None or now-row["lastLockAt"] > 600:
        return
    if fund is not None and (locked or away) and row["state"] != SHRINK:
        # Both differences must start at the same observed sell queue.
        for at, cash, seal in minute:
            if at < row["episodeStart"] or not seal or seal < 30_000_000:
                continue
            drop, traded = seal-fund, amount-cash
            if drop >= seal*.5 and traded >= 15_000_000 and traded >= drop*.35:
                transition(row, SHRINK, now, q["source"], events)
                break
    if not away or now-row["awaySince"] < 15 or row["rebound"] + 1e-8 < (4 if growth_board(row["symbol"]) else 2.5):
        return
    traded = amount-row["lastLockAmount"]
    if traded < 20_000_000 and not (prior_amount and traded >= prior_amount*.03):
        return
    if row["lastLockPeak"] >= 30_000_000 and traded < .35*row["lastLockPeak"]:
        return
    row.update(held=True, cycle=row["cycle"]+1, unseal_time=now, unseal_amount=traded)
    transition(row, OPEN, now, q["source"], events)
