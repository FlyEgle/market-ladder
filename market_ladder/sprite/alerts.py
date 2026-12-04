"""Aggregate live events and deliver Feishu cards off the quote thread."""

import datetime as dt
import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections import defaultdict

import requests

from market_ladder.feeds.market import SHANGHAI
from market_ladder.sprite.feishu import amount, card, retry_after, safe, signed, valid_webhook
from market_ladder.sprite.resonance import RESONANCE
from market_ladder.sprite.store import open_store

LOG = logging.getLogger("sprite")
ALERT_LIFETIME = 600
MAX_ATTEMPTS = 4


def event_cards(events, stocks):
    covered = set()
    radar = [line for event in events if event.get("kind")=="涨停雷达摘要" for line in event["lines"]]
    for i in range(0,len(radar),12):
        lines = radar[i:i+12]
        key = hashlib.sha256(json.dumps(lines,ensure_ascii=False).encode()).hexdigest()
        yield "limit:"+key,card("盘中涨停雷达",["\n".join(safe(line)[:260] for line in lines)])
    for event in events:
        if "card" in event:
            yield event["id"], event["card"]
        elif event["kind"] == RESONANCE:
            members = [symbol for symbol in event["members"] if symbol in stocks]
            covered.update(members)
            title = "板块共振异动 · " + safe(event["sectorName"])
            names = "、".join(f"{safe(stocks[symbol]['name'])} {stocks[symbol]['code']}" for symbol in members)
            tag = " · 🔥深成指共振" if event.get("indexResonance") else ""
            yield f"sector:{event['sector']}:{event['time']}", card(title, [f"3 分钟内 {len(members)} 只同步异动{tag}\n{names}"])
    by_stock = defaultdict(list)
    for event in events:
        if event.get("symbol") in stocks and event["kind"] != RESONANCE and event["symbol"] not in covered:
            by_stock[event["symbol"]].append(event)
    for symbol, rows in sorted(by_stock.items()):
        stock = stocks[symbol]
        lines = [f"**{safe(stock['name'])} {stock['code']}**"]
        keys = []
        for row in rows:
            clock = dt.datetime.fromtimestamp(row["time"], SHANGHAI).strftime("%H:%M:%S")
            tag = " · 🔥深成指共振" if row.get("indexResonance") else ""
            stage = " · " + safe(row["stage"]) if row.get("stage") else ""
            lines.append(f"{clock} · {row['kind']}{stage}{tag} · {row['gain']:+.2f}% · {row['multiple']:.2f}×")
            lines.append(f"成交 {amount(row['amount'])} · 最新 {row['price']:.2f} · VWAP {row['vwap']:.2f} · {safe(row['source'])}")
            keys.append((symbol,row["kind"],row["time"]))
        key = hashlib.sha256(json.dumps(sorted(keys)).encode()).hexdigest()
        yield key, card("短线精灵 · " + safe(stock["name"]), ["\n".join(lines)])


def auction_card(data):
    actionable = [row for row in data["rows"] if row["label"]!="观察"]
    heading = f"覆盖 {len(data['rows'])}/{data['expected']} 只"
    lines = [heading] + [
        f"**{safe(row['name'])} {row['code']}**  {safe(row['label'])} · {row['gap']:+.2f}% · "
        f"竞价 {amount(row['amount'])} · 占昨额 {(row['ratio'] or 0):.1%}" for row in actionable]
    if not actionable:
        lines.append("已核验样本暂无达到竞价条件的个股")
    return card(data["day"] + " 09:25 竞价雷达", ["\n".join(lines)])


class AlertWorker:
    def __init__(self, path, day, stocks, webhook=None, secret="", *, channel=None):
        if webhook and not valid_webhook(webhook):
            raise ValueError("飞书 Webhook 配置无效")
        self.path, self.day = path, day
        self.stocks = {row["symbol"]: row for row in stocks}
        self.channel = channel or (lambda: (webhook, secret))
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self.run, name="feishu", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        self.thread.join(timeout=12)

    def run(self):
        db = None
        next_send = 0
        try:
            with requests.Session() as http:
                while not self.stop.is_set():
                    self.wake.clear()
                    try:
                        if db is None:
                            db = open_store(self.path)
                            self.recover(db)
                            stored_due = db.execute("SELECT MAX(due) FROM sprite_card_delivery WHERE day=? AND attempts>0",
                                                    (self.day,)).fetchone()[0]
                            next_send = max(next_send, stored_due or 0)
                        now = time.time()
                        self.stage_cards(db, now)
                        if now >= next_send:
                            backoff = self.deliver_next(http, db, now)
                            if backoff is not None:
                                next_send = time.time() + max(1.05, backoff)
                    except sqlite3.Error as error:
                        LOG.warning("飞书发送队列暂不可用：%s", type(error).__name__)
                        if db is not None:
                            db.close()
                            db = None
                    self.wake.wait(.5)
        finally:
            if db is not None:
                db.close()

    def recover(self, db):
        # A request in progress during shutdown may already have reached Feishu.
        with db:
            db.execute("""UPDATE sprite_cards SET state='unconfirmed' WHERE day=? AND
                (state='sending' OR (state='pending' AND NOT EXISTS (SELECT 1 FROM sprite_card_delivery AS q
                WHERE q.day=sprite_cards.day AND q.id=sprite_cards.id)))""", (self.day,))

    def stage_cards(self, db, now):
        self.stage_lane(db, now, priority=1, wait=.5)
        self.stage_lane(db, now, priority=0, wait=3)

    def stage_lane(self, db, now, *, priority, wait):
        first = db.execute("SELECT stamp FROM sprite_alert_jobs WHERE day=? AND priority=? ORDER BY stamp,id LIMIT 1",
                           (self.day, priority)).fetchone()
        if not first or first[0] + wait > now:
            return
        start = first[0]
        rows = db.execute("SELECT id,payload FROM sprite_alert_jobs WHERE day=? AND priority=? AND stamp<? ORDER BY stamp,id",
                          (self.day, priority, start + wait)).fetchall()
        events = [event for _, raw in rows for event in json.loads(raw)]
        webhook, _ = self.destination()
        recipient = hashlib.sha256(webhook.encode()).hexdigest() if webhook else None
        with db:
            for card_id, payload in event_cards(events, self.stocks):
                state = "expired" if now - start >= ALERT_LIFETIME else "pending" if recipient else "preview"
                created = db.execute("INSERT OR IGNORE INTO sprite_cards VALUES(?,?,?,?,?)",
                                     (self.day, card_id, start, json.dumps(payload, ensure_ascii=False), state))
                if state == "pending" and created.rowcount:
                    db.execute("INSERT INTO sprite_card_delivery(day,id,recipient,due,priority) VALUES(?,?,?,?,?)",
                               (self.day, card_id, recipient, now, priority))
            db.executemany("DELETE FROM sprite_alert_jobs WHERE id=?", ((key,) for key, _ in rows))

    def deliver_next(self, http, db, now):
        with db:
            db.execute("UPDATE sprite_cards SET state='expired' WHERE day=? AND state='pending' AND stamp<=?",
                       (self.day, now - ALERT_LIFETIME))
        webhook, secret = self.destination()
        if not webhook:
            return None
        row = db.execute("""SELECT c.id,c.payload,q.recipient,q.attempts FROM sprite_cards AS c
            JOIN sprite_card_delivery AS q USING(day,id) WHERE c.day=? AND c.state='pending' AND q.due<=?
            ORDER BY q.priority DESC,q.due,c.stamp,c.id LIMIT 1""", (self.day, now)).fetchone()
        if row is None:
            return None
        card_id, raw, recipient, attempts = row
        if hashlib.sha256(webhook.encode()).hexdigest() != recipient:
            with db:
                db.execute("UPDATE sprite_cards SET state='destination_changed' WHERE day=? AND id=?", (self.day, card_id))
            return None
        with db:
            db.execute("UPDATE sprite_cards SET state='sending' WHERE day=? AND id=?", (self.day, card_id))
        state, backoff = self.post(http, json.loads(raw), webhook, secret)
        attempts += 1
        with db:
            if state == "retry":
                db.execute("UPDATE sprite_card_delivery SET due=?,attempts=? WHERE day=? AND id=?",
                           (time.time() + backoff, attempts, self.day, card_id))
                state = "pending" if attempts < MAX_ATTEMPTS else "retry_exhausted"
            db.execute("UPDATE sprite_cards SET state=? WHERE day=? AND id=?", (state, self.day, card_id))
        return backoff

    def destination(self):
        try:
            webhook, secret = self.channel()
            return (webhook, secret) if valid_webhook(webhook) else (None, "")
        except (OSError, ValueError, TypeError):
            return None, ""

    def post(self, http, payload, webhook, secret):
        body = json.dumps(signed(payload, secret), ensure_ascii=False).encode()
        if len(body) > 19_000:
            return "oversize", 0
        try:
            response = http.post(webhook, data=body, headers={"Content-Type": "application/json"},
                                 timeout=(3, 6), allow_redirects=False)
            if response.status_code == 429:
                return "retry", retry_after(response)
            if 400 <= response.status_code < 500:
                return "rejected", 3
            response.raise_for_status()
            result = response.json()
            if result.get("code", result.get("StatusCode")) != 0:
                LOG.warning("飞书未确认卡片，请查看本地发送状态")
                return "rejected", 3
            return "sent", 0
        except requests.ConnectTimeout:
            return "retry", 10
        except (requests.RequestException, ValueError, AttributeError):
            # A request may already have reached Feishu. Leave the receipt
            # uncertain instead of replaying it and risking a duplicate.
            LOG.warning("飞书发送结果未知")
            return "unconfirmed", 4
