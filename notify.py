"""Signed Feishu digests for the current after-close archive."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
from urllib.parse import urlsplit

from local_settings import read_settings

LOG = logging.getLogger("notify")
WEBHOOK_PATH = re.compile(r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]+")


def configuration(db_path):
    local = read_settings(db_path)
    return (os.getenv("FEISHU_WEBHOOK") or local.get("webhook"),
            os.getenv("FEISHU_SECRET") or local.get("secret", ""))


def sending_enabled(db_path, *, default=False):
    return read_settings(db_path).get("enabled", default) is True


def valid_webhook(webhook):
    parts = urlsplit(webhook or "")
    return (parts.scheme == "https" and parts.netloc == "open.feishu.cn" and not (parts.query or parts.fragment)
            and WEBHOOK_PATH.fullmatch(parts.path) is not None)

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


def card(title, sections, *, color="red"):
    return {"msg_type": "interactive", "card": {
        "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": section}} for section in sections]}}


def cards(session, pool, delivered):
    day = session["date"]
    key = "v2-digest:" + day
    if key in delivered:
        return
    groups = [item for item in session["groups"] if item.get("pure")]
    groups.sort(key=lambda row: (-row["effective"], -(row.get("ratio") or 0), -row["height"], row["name"]))
    lines = ["**今日主线板块 Top 5**"]
    for row in groups[:5]:
        name = re.sub(r"^[A-Z]\d{2}\s*", "", row["name"]) if row["kind"] == "industry" else row["name"]
        leader = safe(row.get("leader", {}).get("name"))
        lines.append(f"**{safe(name)}** · 涨停 {row['count']} 只 · 均涨 {format_number(row.get('average'), '%')} · 领涨 {leader or '—'}")
    if len(lines) == 1:
        lines.append("暂无满足涨幅和覆盖条件的主线板块")
    sections = ["\n".join(lines)]
    if pool:
        title = f"**次日观察池 · {pool['targetDate']} · {len(pool['stocks'])} 只**"
        output = [title]
        for role in ("前排龙头", "容量核心", "强势跟踪"):
            members = [f"{safe(stock['name'])} {stock['code']}" for stock in pool["stocks"]
                       if any(tag["role"] == role for tag in stock["tags"])]
            output.append(f"**{role}**  " + ("、".join(members) if members else "—"))
        sections.append("\n".join(output))
    else:
        sections.append("**次日观察池**  待生成")
    yield [key], card(f"{day} 盘后复盘", sections)

def signed(payload, secret):
    if not secret:
        return payload
    timestamp = str(int(time.time()))
    key = f"{timestamp}\n{secret}".encode()
    signature = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode()
    return {**payload, "timestamp": timestamp, "sign": signature}


def push_summary(db, session, pool, dry_run=None, *, config=None):
    db.execute("CREATE TABLE IF NOT EXISTS delivery (recipient TEXT NOT NULL, item TEXT NOT NULL, "
               "PRIMARY KEY(recipient,item))")
    if dry_run:
        out = [payload for _, payload in cards(session, pool, set())]
        dry_run.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        LOG.info("生成 %s 张飞书卡片预览", len(out))
        return

    webhook, secret = config or (os.getenv("FEISHU_WEBHOOK"), os.getenv("FEISHU_SECRET", ""))
    if not webhook:
        raise RuntimeError("缺少飞书 Webhook，暂未发送。")
    if not valid_webhook(webhook):
        raise ValueError("请配置有效的飞书自定义机器人 Webhook。")
    recipient = hashlib.sha256(webhook.encode()).hexdigest()
    delivered = {item for (item,) in db.execute("SELECT item FROM delivery WHERE recipient=?", (recipient,))}
    import requests

    with requests.Session() as http:
        sent = 0
        for keys, card in cards(session, pool, delivered):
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
