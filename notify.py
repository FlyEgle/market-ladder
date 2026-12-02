"""Signed Feishu digests for the current after-close archive."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import re
import time
from urllib.parse import urlsplit

LOG = logging.getLogger("notify")
WEBHOOK_PATH = re.compile(r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]+")


def configuration(db_path):
    path = db_path.parent / "feishu.local.json"
    local = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if not isinstance(local, dict):
        raise ValueError("飞书本地配置应为 JSON 对象。")
    return (os.getenv("FEISHU_WEBHOOK") or local.get("webhook"),
            os.getenv("FEISHU_SECRET") or local.get("secret", ""))


def safe(value):
    return str(value or "").replace("[", "［").replace("]", "］").replace("<", "＜").replace(">", "＞").replace("\n", " ")


def format_number(value, suffix=""):
    if not isinstance(value, (int, float)):
        return "—"
    return f"{value:.2f}{suffix}"


def amount(value):
    if not isinstance(value, (int, float)):
        return "—"
    return f"{value / 1e8:.2f} 亿" if abs(value) >= 1e8 else f"{value / 1e4:.2f} 万"


def market_summary(stock, detail):
    metrics = detail.get("metrics") or {}
    roe = metrics.get("roe")
    margin = metrics.get("margin")
    name = safe(stock["name"])
    quote = f"{stock['code']} · {stock['streak']} 板 · 收盘 {stock['close']:.2f} · 涨幅 {stock['change']:+.2f}%"
    return (
        f"**{name}**  {quote}\n"
        f"PE {format_number(metrics.get('pe'), '×')} · PB {format_number(metrics.get('pb'), '×')} · "
        f"PS {format_number(metrics.get('ps'), '×')} · 换手 {format_number(metrics.get('turnover'), '%')}\n"
        f"ROE {format_number(roe * 100 if isinstance(roe, (int, float)) else None, '%')} · "
        f"净利率 {format_number(margin * 100 if isinstance(margin, (int, float)) else None, '%')} · "
        f"净利润 {amount(stock['profit'])} · 财报 {safe(stock.get('report'))}"
    )


def cards(db, session, delivered):
    details = {symbol: json.loads(payload) for symbol, payload in db.execute(
        "SELECT symbol,payload FROM detail WHERE day=?", (session["date"],)
    )}
    if session["stocks"] and not details:
        raise RuntimeError("当前归档尚无个股详情，请先运行 details。")
    metrics = []
    events = []
    cutoff = (dt.date.fromisoformat(session["date"]) - dt.timedelta(days=6)).isoformat()
    for stock in session["stocks"]:
        symbol = stock["symbol"]
        detail = details.get(symbol, {})
        daily_key = "market:" + session["date"] + ":" + symbol
        if daily_key not in delivered:
            metrics.append((daily_key, market_summary(stock, detail)))
        items = [*(detail.get("announcements") or []), *(detail.get("news") or [])]
        unposted = []
        for item in items:
            if item["date"][:10] < cutoff:
                continue
            url = item["url"]
            if not re.fullmatch(r"https?://[^\s()]+", url):
                continue
            key = "event:" + symbol + ":" + hashlib.sha256(url.encode()).hexdigest()
            if key in delivered or any(existing[0] == key for existing in unposted):
                continue
            unposted.append((key, item))
        unposted.sort(key=lambda entry: entry[1]["date"], reverse=True)
        unposted.sort(key=lambda entry: entry[1]["kind"] == "news")
        for start in range(0, len(unposted), 4):
            chunk = unposted[start:start + 4]
            lines = [f"**{safe(stock['name'])} {stock['code']}**"]
            for _, item in chunk:
                category = "重点公告" if item["major"] else "公告" if item["kind"] == "notice" else "新闻"
                lines.append(f"{category} · [{safe(item['title'])[:130]}]({item['url']})")
                lines.append(f"{safe(item['date'])} · {safe(item['source'])}")
            events.append(([key for key, _ in chunk], "\n".join(lines)))

    def batches(records, per_card, title, color):
        for start in range(0, len(records), per_card):
            batch = records[start:start + per_card]
            elements = [{"tag": "div", "text": {"tag": "lark_md", "content": body}} for _, body in batch]
            payload = {"msg_type": "interactive", "card": {
                "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
                "elements": elements
            }}
            yield [key for keys, _ in batch for key in keys], payload

    date = session["date"]
    yield from batches([([key], body) for key, body in metrics], 5, f"{date} 涨停个股与估值", "wathet")
    yield from batches(events, 4, f"{date} 涨停股公告与新闻", "orange")


def signed(payload, secret):
    if not secret:
        return payload
    timestamp = str(int(time.time()))
    key = f"{timestamp}\n{secret}".encode()
    signature = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode()
    return {**payload, "timestamp": timestamp, "sign": signature}


def push_summary(db, session, dry_run=None, *, config=None):
    db.execute("CREATE TABLE IF NOT EXISTS delivery (recipient TEXT NOT NULL, item TEXT NOT NULL, "
               "PRIMARY KEY(recipient,item))")
    if dry_run:
        out = [payload for _, payload in cards(db, session, set())]
        dry_run.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        LOG.info("生成 %s 张飞书卡片预览", len(out))
        return

    webhook, secret = config or (os.getenv("FEISHU_WEBHOOK"), os.getenv("FEISHU_SECRET", ""))
    if not webhook:
        raise RuntimeError("缺少飞书 Webhook，暂未发送。")
    parts = urlsplit(webhook)
    if (parts.scheme != "https" or parts.netloc != "open.feishu.cn" or parts.query or parts.fragment
            or not WEBHOOK_PATH.fullmatch(parts.path)):
        raise ValueError("请配置有效的飞书自定义机器人 Webhook。")
    recipient = hashlib.sha256(webhook.encode()).hexdigest()
    delivered = {item for (item,) in db.execute("SELECT item FROM delivery WHERE recipient=?", (recipient,))}
    import requests

    with requests.Session() as http:
        sent = 0
        for keys, card in cards(db, session, delivered):
            payload = signed(card, secret)
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if len(body) > 19000:
                raise ValueError("飞书卡片超过可安全发送的大小。")
            try:
                response = http.post(webhook, data=body, headers={"Content-Type": "application/json"},
                                     timeout=(5, 10), allow_redirects=False)
                response.raise_for_status()
                result = response.json()
            except (requests.RequestException, ValueError):
                raise RuntimeError("飞书此次发送无确认，请检查群机器人和网络。") from None
            code = result.get("code", result.get("StatusCode"))
            if code != 0:
                raise RuntimeError(f"飞书未确认卡片（业务状态 {code}）。")
            db.executemany("INSERT OR IGNORE INTO delivery VALUES(?,?)", [(recipient, key) for key in keys])
            db.commit()
            sent += 1
            time.sleep(.85)
        LOG.info("已发出 %s 张飞书卡片", sent)
