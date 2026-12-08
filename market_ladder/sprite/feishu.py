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
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from market_ladder.core.settings import read_settings

LOG = logging.getLogger("notify")
WEBHOOK_PATH = re.compile(r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]+")
LINKED_GROUP_CONFIG = "feishu.sprite-group.local.json"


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
    provisional = bool(session.get("provisional"))
    if not session["stocks"] or (provisional and not (pool or {}).get("stocks")):
        return
    key = ("dragon-digest-initial:" if provisional else "dragon-digest:") + day
    if key in delivered or (provisional and "dragon-digest:" + day in delivered):
        return
    groups = [item for item in session["groups"] if item.get("pure")]
    groups.sort(key=lambda row: (-row["effective"], -(row.get("ratio") or 0), -row["height"], row["name"]))
    lines = ["**今日主线板块 Top 3**"]
    for row in groups[:3]:
        name = re.sub(r"^[A-Z]\d{2}\s*", "", row["name"]) if row["kind"] == "industry" else row["name"]
        leader = safe(row.get("leader", {}).get("name"))
        lines.append(f"**{safe(name)}** · 涨停 {row['count']} 只 · 均涨 {format_number(row.get('average'), '%')} · 领涨 {leader or '—'}")
    if len(lines) == 1:
        lines.append("暂无满足涨幅和覆盖条件的主线板块")
    pulse = session.get("pulse") or {}
    index = pulse.get("index") or {}
    delta = format_number(pulse.get("change"), "%")
    premium = format_number(pulse.get("premium"), "%")
    turnover_label = "沪深额" if pulse.get("full") else "沪深已覆盖成交额"
    sections = [f"**大盘周期 · {safe(pulse.get('cycle') or '待核')}**\n"
                f"深成指 {format_number(index.get('change'), '%')} · {turnover_label} {amount(pulse.get('amount'))} · 量能 {delta} · 昨涨停溢价 {premium}\n"
                f"{safe(pulse.get('position'))}", "\n".join(lines)]
    if pool:
        title = f"**次日观察池 · {pool['targetDate']} · {len(pool['stocks'])} 只**"
        output = [title]
        for role in pool.get("roles", ("前排龙头", "容量核心", "强势跟踪")):
            members = [f"{safe(stock['name'])} {stock['code']}" + (f"（{safe(stock['advance'])}）" if stock.get("swapSurvivor") else "") for stock in pool["stocks"]
                       if any(tag["role"] == role for tag in stock["tags"])]
            output.append(f"**{role}**  " + ("、".join(members) if members else "—"))
        if any(item["label"].startswith("龙虎榜日报暂缺") for item in session.get("issues", [])):
            output.append("龙虎榜数据待发布或源暂不可用")
        sections.append("\n".join(output))
    else:
        sections.append("**次日观察池**  待生成")
    if provisional:
        sections.insert(0, "收盘初版以当日有效快照为准，17:30 后用 BaoStock 复核。")
    yield [key], card(f"{day} 盘后复盘" + (" · 初版" if provisional else ""), sections)

def signed(payload, secret):
    if not secret:
        return payload
    timestamp = str(int(time.time()))
    key = f"{timestamp}\n{secret}".encode()
    signature = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode()
    return {**payload, "timestamp": timestamp, "sign": signature}


def retry_after(response):
    header = response.headers.get("Retry-After", "")
    if header.isdigit():
        return max(1, int(header))
    try:
        deadline = parsedate_to_datetime(header)
        return max(1, deadline.timestamp() - time.time()) if deadline and deadline.tzinfo else 60
    except (TypeError, ValueError, OverflowError):
        return 60


def push_summary(db, session, pool, dry_run=None, *, config=None):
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
            for attempt in range(3):
                body = json.dumps(signed(card, secret), ensure_ascii=False).encode("utf-8")
                if len(body) > 19000:
                    raise ValueError("飞书卡片超过可安全发送的大小。")
                try:
                    response = http.post(webhook, data=body, headers={"Content-Type": "application/json"},
                                         timeout=(5, 10), allow_redirects=False)
                    if response.status_code == 429:
                        wait = retry_after(response)
                        if attempt < 2 and wait <= 90:
                            time.sleep(wait)
                            continue
                        raise RuntimeError("飞书盘后卡片仍被限流，稍后可补发。")
                    response.raise_for_status()
                    result = response.json()
                except requests.ConnectTimeout:
                    if attempt < 2:
                        time.sleep(5)
                        continue
                    raise RuntimeError("飞书盘后推送未建立连接，稍后可补发。") from None
                except (requests.RequestException, ValueError):
                    raise RuntimeError("飞书此次发送无确认，请检查群机器人和网络。") from None
                break
            if not isinstance(result, dict):
                raise RuntimeError("飞书响应格式无效，盘后卡片待确认。")
            code = result.get("code", result.get("StatusCode"))
            if code != 0:
                raise RuntimeError(f"飞书未确认卡片（业务状态 {code}）。")
            with db:
                db.executemany("INSERT OR IGNORE INTO delivery VALUES(?,?)", [(recipient, key) for key in keys])
                if pool and "dragon-digest:" + session["date"] in keys:
                    from market_ladder.sprite.pool_changes import remember_final
                    remember_final(db, recipient, session["date"], pool)
            sent += 1
            time.sleep(.85)
        LOG.info("已发出 %s 张飞书卡片", sent)


def linked_digest_route(path, day):
    try:
        with path.with_name(LINKED_GROUP_CONFIG).open(encoding="utf-8") as file:
            settings = json.load(file)
    except FileNotFoundError:
        return None
    if not isinstance(settings, dict):
        raise ValueError("群配置格式无效")
    start = settings.get("review_digests_from")
    if start is None or dt.date.fromisoformat(day) < dt.date.fromisoformat(start):
        return None
    webhook, secret = settings.get("webhook"), settings.get("secret")
    if not valid_webhook(webhook) or not isinstance(secret, str) or not secret:
        raise ValueError("群机器人配置无效")
    return webhook, secret


def publish_digests(db, path, session, pool, dry_run=None):
    """The archive lock serializes publishers. Each destination acknowledges its own edition."""
    if dry_run:
        return push_summary(db, session, pool, dry_run)
    if not sending_enabled(path):
        LOG.info("飞书实发已关闭")
        return
    primary = configuration(path)
    routes = [("主机器人", primary)] if primary[0] else []
    errors = []
    try:
        group = linked_digest_route(path, session["date"])
        if group and group[0] != primary[0]:
            routes.append(("短线精灵群", group))
    except (OSError, TypeError, ValueError):
        errors.append("短线精灵群配置无法读取或格式无效")
    for label, config in routes:
        try:
            push_summary(db, session, pool, config=config)
        except (RuntimeError, OSError, ValueError) as error:
            errors.append(f"{label}：{error}")
    if errors:
        raise RuntimeError("；".join(errors))
    if not routes:
        LOG.info("未配置复盘摘要接收机器人")
