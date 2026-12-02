"""Aggregate live events and deliver Feishu cards off the quote thread."""

import datetime as dt
import hashlib
import json
import logging
import queue
import threading
import time
from collections import defaultdict

import requests

from market_data import SHANGHAI
from notify import amount, safe, signed, valid_webhook
from sprite_store import open_store

LOG = logging.getLogger("sprite")


def event_cards(events, stocks, sector_names):
    by_stock = defaultdict(list)
    for event in events:
        by_stock[event["symbol"]].append(event)
    members = defaultdict(set)
    for symbol in by_stock:
        for tag in stocks[symbol]["tags"]:
            members[tag["sector"]].add(symbol)
    groups = []
    remaining = set(by_stock)
    for sector, codes in sorted(members.items(), key=lambda item: (-len(item[1]), item[0])):
        subset = codes & remaining
        if len(subset) > 1:
            groups.append(("板块共振异动 · " + safe(sector_names.get(sector, sector)), sorted(subset)))
            remaining -= subset
    groups.extend(("短线精灵 · " + safe(stocks[symbol]["name"]), [symbol]) for symbol in sorted(remaining))
    for title, symbols in groups:
        for i in range(0, len(symbols), 8):
            chunk = symbols[i:i + 8]
            elements = []
            keys = []
            for symbol in chunk:
                stock = stocks[symbol]
                lines = [f"**{safe(stock['name'])} {stock['code']}**"]
                for row in by_stock[symbol]:
                    clock = dt.datetime.fromtimestamp(row["time"], SHANGHAI).strftime("%H:%M:%S")
                    lines.append(f"{clock} · {row['kind']} · {row['gain']:+.2f}% · {row['multiple']:.2f} 倍量")
                    lines.append(f"成交 {amount(row['amount'])} · 最新 {row['price']:.2f} · VWAP {row['vwap']:.2f} · {safe(row['source'])}")
                    keys.append((symbol, row["kind"], row["time"]))
                elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}})
            key = hashlib.sha256(json.dumps(sorted(keys)).encode()).hexdigest()
            yield key, {"msg_type": "interactive", "card": {
                "header": {"template": "red", "title": {"tag": "plain_text", "content": title}},
                "elements": elements}}


class AlertWorker:
    def __init__(self, path, day, stocks, sectors, webhook=None, secret="", *, channel=None):
        if webhook and not valid_webhook(webhook):
            raise ValueError("飞书 Webhook 配置无效")
        self.path, self.day = path, day
        self.stocks = {row["symbol"]: row for row in stocks}
        self.sectors = {row["key"]: row["name"][3:] if row["kind"] == "industry"
                        and len(row["name"]) > 3 and row["name"][1:3].isdigit() else row["name"] for row in sectors}
        self.channel = channel or (lambda: (webhook, secret))
        self.input = queue.Queue()
        self.thread = threading.Thread(target=self.run, name="feishu", daemon=False)
        self.thread.start()

    def close(self):
        self.input.put(None)
        self.thread.join()

    def run(self):
        db = open_store(self.path)
        try:
            with requests.Session() as http:
                next_send = 0
                first = self.input.get()
                while first is not None:
                    received, batch = first
                    end = received + 3
                    next_batch = None
                    while True:
                        try:
                            item = self.input.get(timeout=max(0, end - time.monotonic()))
                        except queue.Empty:
                            break
                        if item is None:
                            self.flush(http, db, next_send, batch)
                            return
                        if item[0] >= end:
                            next_batch = item
                            break
                        batch.extend(item[1])
                    next_send = self.flush(http, db, next_send, batch)
                    first = next_batch if next_batch is not None else self.input.get()
        finally:
            db.close()

    def flush(self, http, db, next_send, batch):
        for card_id, payload in event_cards(batch, self.stocks, self.sectors):
            webhook, _ = self.destination()
            with db:
                created = db.execute("INSERT OR IGNORE INTO sprite_cards VALUES(?,?,?,?,?)",
                                     (self.day, card_id, time.time(), json.dumps(payload, ensure_ascii=False),
                                      "pending" if webhook else "preview"))
            if not webhook or not created.rowcount:
                continue
            time.sleep(max(0, next_send - time.monotonic()))
            webhook, secret = self.destination()
            state, backoff = self.post(http, payload, webhook, secret) if webhook else ("preview", 0)
            with db:
                db.execute("UPDATE sprite_cards SET state=? WHERE day=? AND id=?", (state, self.day, card_id))
            next_send = time.monotonic() + max(1.05, backoff)
        return next_send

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
            if response.status_code in (403, 429):
                wait = response.headers.get("Retry-After", "")
                return "rate_limited", min(120, max(60, int(wait))) if wait.isdigit() else 60
            response.raise_for_status()
            result = response.json()
            if result.get("code", result.get("StatusCode")) != 0:
                LOG.warning("飞书未确认卡片，请查看本地发送状态")
                return "rejected", 3
            return "sent", 0
        except (requests.RequestException, ValueError, AttributeError):
            # A request may already have reached Feishu. Leave the receipt
            # uncertain instead of replaying it and risking a duplicate.
            LOG.warning("飞书发送结果未知")
            return "unconfirmed", 4
