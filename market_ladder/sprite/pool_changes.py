"""Report membership changes against the last roster acknowledged by the group."""

import datetime as dt
import json
import logging

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.sprite.alerts import AlertWorker, MAX_ATTEMPTS
from market_ladder.sprite.feishu import card, safe
from market_ladder.watch.adjustments import read_pool

LOG = logging.getLogger("sprite")


def roster(pool):
    return {s["code"]: s["name"] for s in pool["stocks"]}


def encode(members):
    return json.dumps(members, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def remember_final(db, recipient, day, pool):
    db.execute("""INSERT OR IGNORE INTO review_pool_receipt(recipient,source_day,target_day,members)
                  VALUES(?,?,?,?)""", (recipient, day, pool["targetDate"], encode(roster(pool))))


def change_card(target, old, new):
    lines = []
    for label, members, other in (("新增", new, old), ("移出", old, new)):
        codes = sorted(members.keys() - other.keys())
        if codes:
            lines.append(f"**{label} {len(codes)} 只**  " + "、".join(f"{safe(members[c])} {c}" for c in codes))
    return card(f"{target} 观察池名单更正", [f"上次 {len(old)} 只 → 当前 {len(new)} 只", *lines])


def deliver_change(db, recipient, settings, http, now, excluded):
    """Called by the single group sender, sharing its send interval and backoff."""
    subscribed = settings.get("review_digests_from")
    if not subscribed:
        return
    clock = dt.datetime.fromtimestamp(now, SHANGHAI)
    today = clock.date().isoformat()
    row = db.execute("""SELECT o.source_day FROM observation_pool o JOIN delivery d
        ON d.recipient=? AND d.item='dragon-digest:'||o.source_day
        WHERE o.source_day BETWEEN ? AND ? AND
        (o.target_day>? OR (o.target_day=? AND ?)) ORDER BY o.source_day DESC LIMIT 1""",
        (recipient, subscribed, today, today, today, clock.time() < dt.time(15))).fetchone()
    if not row:
        return
    day, = row
    pool = read_pool(db, excluded, source=day)
    old = db.execute("""SELECT members,pending,state,attempts,due FROM review_pool_receipt
                        WHERE recipient=? AND source_day=?""", (recipient,day)).fetchone()
    if not old:
        # Legacy confirmations contain no roster. Establish a baseline for subsequent edits.
        with db:
            remember_final(db, recipient, day, pool)
        return
    before, pending, state, attempts, due = old
    before, after = json.loads(before), roster(pool)
    if before.keys() == after.keys():
        return
    encoded = encode(after)
    if pending == encoded:
        if state != "retry" or now < due:
            return
    else:
        attempts = 0
    key = (recipient, day)
    with db:
        db.execute("""UPDATE review_pool_receipt SET pending=?,state='unconfirmed',attempts=?
                      WHERE recipient=? AND source_day=?""", (encoded, attempts+1, *key))
    state, wait = AlertWorker.post(http, change_card(pool["targetDate"], before, after),
                                  settings["webhook"], settings["secret"])
    with db:
        if state == "sent":
            db.execute("""UPDATE review_pool_receipt SET members=?,revision=revision+1,
                       pending=NULL,state='ready',attempts=0,due=0 WHERE recipient=? AND source_day=?""",
                       (encoded,*key))
        else:
            if state == "retry" and attempts+1 >= MAX_ATTEMPTS:
                state = "retry_exhausted"
            db.execute("UPDATE review_pool_receipt SET state=?,due=? WHERE recipient=? AND source_day=?",
                       (state,now+wait,*key))
            LOG.warning("观察池更正卡暂未确认：%s", state)
    return max(1.1, wait)
