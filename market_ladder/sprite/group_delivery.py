"""Deliver intraday signal cards to an explicitly linked additional Feishu group."""
import datetime as dt
import hashlib
import json
import logging
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

import requests

from market_ladder.core.db import CARD_ATTEMPT_SCHEMA, connect_sqlite
from market_ladder.core.locks import database_lock
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.core.settings import read_excluded_codes
from market_ladder.paths import EXCLUDED_STOCKS
from market_ladder.sprite.receipts import begin_attempt, finish_attempt
from market_ladder.sprite.pool_changes import deliver_change
from market_ladder.limit.hours import continuous
from market_ladder.sprite.alerts import ALERT_LIFETIME, MAX_ATTEMPTS, AlertWorker, auction_card
from market_ladder.sprite.feishu import LINKED_GROUP_CONFIG, configuration, sending_enabled, valid_webhook

CONFIG = LINKED_GROUP_CONFIG
LOG = logging.getLogger("sprite")


def signal_card(payload):
    title = payload.get("card", {}).get("header", {}).get("title", {}).get("content", "")
    return title == "盘中涨停雷达" or title.startswith(("短线精灵 · ", "板块共振异动 · ", "⚠️ 持仓风控 · "))


def send_card(db, settings, http, now, key, attempts, payload):
    recipient, day, card_id = key
    audit_key = (day, card_id, "group", recipient, attempts + 1)
    with db:
        if attempts:
            claimed = db.execute("""UPDATE group_receipts SET state='unconfirmed',attempts=attempts+1,due=0
                WHERE recipient=? AND day=? AND id=? AND state='retry' AND attempts=? AND due<=?""",
                (*key, attempts, now))
        else:
            claimed = db.execute("INSERT OR IGNORE INTO group_receipts VALUES(?,?,?,'unconfirmed',1,0)", key)
        if not claimed.rowcount:
            return None
        begin_attempt(db, audit_key, now)
    audit = {}
    state, wait = AlertWorker.post(http, payload, settings["webhook"], settings["secret"], audit=audit)
    if state == "retry" and attempts + 1 >= MAX_ATTEMPTS:
        state = "retry_exhausted"
    with db:
        finish_attempt(db, audit_key, audit)
        db.execute("UPDATE group_receipts SET state=?,due=? WHERE recipient=? AND day=? AND id=?",
                   (state, now + wait, *key))
    return max(1.1, wait)


def deliver_one(db, settings, http, now):
    webhook, secret = settings["webhook"], settings["secret"]
    if not valid_webhook(webhook) or not secret:
        raise ValueError("新群推送配置无效")
    start = max(float(settings["enabled_after"]), now - ALERT_LIFETIME)
    recipient = hashlib.sha256(webhook.encode()).hexdigest()
    day = dt.datetime.fromtimestamp(now, SHANGHAI).date().isoformat()
    # The auction is committed at capture, independently of the primary alert outbox.
    clock = dt.datetime.fromtimestamp(now, SHANGHAI).time()
    if dt.time(9,25) <= clock < dt.time(9,40):
        auction_key = (recipient, day, "auction:" + day)
        row = db.execute("""SELECT a.payload,COALESCE(r.attempts,0) FROM sprite_auction a
            LEFT JOIN group_receipts r ON r.recipient=? AND r.day=a.day AND r.id=?
            WHERE a.day=? AND (r.state IS NULL OR (r.state='retry' AND r.due<=?))""",
            (recipient, auction_key[2], day, now)).fetchone()
        if row:
            auction = json.loads(row[0])
            stamp = dt.datetime.fromisoformat(auction["captured"]).timestamp()
            if start <= stamp <= now and auction["day"] == day:
                return send_card(db, settings, http, now, auction_key, row[1], auction_card(auction))
    rows = db.execute("""SELECT c.id,c.payload,COALESCE(r.attempts,0),c.stamp FROM sprite_cards c
        LEFT JOIN group_receipts r ON r.day=c.day AND r.id=c.id AND r.recipient=?
        WHERE c.day=? AND (c.state IN ('pending','sending','sent') OR (c.id LIKE 'holding:%' AND c.state IN
          ('unconfirmed','rejected','preview','retry_exhausted'))) AND c.stamp>=? AND c.stamp<=?
        AND (r.state IS NULL OR (r.state='retry' AND r.due<=?)) ORDER BY (c.id LIKE 'holding:%') DESC,c.stamp,c.id""",
                      (recipient, day, start, now, now)).fetchall()
    for card_id, raw, attempts, stamp in rows:
        payload = json.loads(raw)
        if not continuous(stamp) and payload.get("card", {}).get("header", {}).get("title", {}).get("content") == "盘中涨停雷达":
            continue
        if not signal_card(payload):
            continue
        return send_card(db, settings, http, now, (recipient, day, card_id), attempts, payload)
    return None


def listen(path, stop):
    config = path.with_name(CONFIG)
    while not stop.is_set():
        try:
            with database_lock(path, "feishu-group"), closing(connect_sqlite(path)) as db, requests.Session() as http:
                db.execute(CARD_ATTEMPT_SCHEMA)
                db.execute("ATTACH DATABASE ? AS receipts", (str(path.with_name("feishu-group.sqlite3")),))
                db.execute("""CREATE TABLE IF NOT EXISTS receipts.group_receipts(
                    recipient TEXT, day TEXT, id TEXT, state TEXT, attempts INTEGER, due REAL,
                    PRIMARY KEY(recipient,day,id))""")
                next_check = 0
                while not stop.is_set():
                    settings = json.loads(config.read_text(encoding="utf-8"))
                    if not sending_enabled(path, default=True):
                        stop.wait(5)
                        continue
                    now = time.time()
                    wait = None
                    if settings["webhook"] != configuration(path)[0]:
                        wait = deliver_one(db, settings, http, now)
                    if wait is None and now >= next_check and valid_webhook(settings["webhook"]) and settings.get("secret"):
                        recipient = hashlib.sha256(settings["webhook"].encode()).hexdigest()
                        wait = deliver_change(db, recipient, settings, http, now, read_excluded_codes(EXCLUDED_STOCKS))
                        next_check = now + 15
                    stop.wait(wait or .3)
        except (FileNotFoundError, BlockingIOError):
            stop.wait(5)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
            LOG.warning("附加群推送暂缓：%s", type(error).__name__)
            stop.wait(10)


@contextmanager
def linked_group(path, *, enabled):
    stop = threading.Event()
    worker = None
    if enabled and path.with_name(CONFIG).is_file():
        worker = threading.Thread(target=listen, args=(path, stop), name="feishu-group", daemon=True)
        worker.start()
    try:
        yield
    finally:
        stop.set()
        if worker:
            worker.join(timeout=10)
