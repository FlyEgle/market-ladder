"""Classify bot responses and retain safe, per-destination attempt evidence."""
import json
import re

import requests

from market_ladder.sprite.feishu import retry_after, signed


REASONS = {
    "started": "已领取发送任务，未取得最终回执",
    "sent": "飞书已确认",
    "size": "卡片超过本地大小限制",
    "rate": "飞书明确限流",
    "connect_timeout": "建立连接超时",
    "read_timeout": "等待响应超时，可能已送达",
    "transport": "连接异常，可能已送达",
    "server": "飞书服务端响应异常，可能已送达",
    "invalid": "未收到可识别的飞书回执",
    "http": "飞书拒绝 HTTP 请求",
    "business": "飞书返回业务拒绝",
    "keyword": "机器人关键词校验未通过",
    "signature": "签名或请求时间校验未通过",
    "ip": "来源 IP 校验未通过",
}


def post_card(http, payload, webhook, secret, *, audit=None):
    evidence = audit if audit is not None else {}

    def result(state, reason, wait=0):
        evidence["reason"] = reason
        return state, wait

    body = json.dumps(signed(payload, secret), ensure_ascii=False).encode()
    if len(body) > 19_000:
        return result("oversize", "size")
    try:
        response = http.post(webhook, data=body, headers={"Content-Type": "application/json"},
                             timeout=(3, 6), allow_redirects=False)
    except requests.ConnectTimeout:
        return result("retry", "connect_timeout", 10)
    except requests.ReadTimeout:
        return result("unconfirmed", "read_timeout", 4)
    except requests.RequestException:
        return result("unconfirmed", "transport", 4)

    status = evidence["http"] = response.status_code
    # Feishu support can trace a request by X-Tt-Logid. Never store arbitrary headers or bodies.
    log_id = response.headers.get("X-Tt-Logid", "")
    if isinstance(log_id, str) and re.fullmatch(r"[0-9]{14}[a-fA-F0-9]{8,64}", log_id):
        evidence["request_id"] = log_id
    try:
        data = response.json()
    except (ValueError, requests.RequestException):
        data = None
    data = data if isinstance(data, dict) else {}
    code = data.get("code", data.get("StatusCode"))
    if type(code) is int and -(2**31) <= code < 2**31:
        evidence["code"] = code
    else:
        code = None
    if status == 429:
        return result("retry", "rate", retry_after(response))
    if status >= 500:
        return result("unconfirmed", "server", 4)
    if 200 <= status < 300 and code == 0:
        return result("sent", "sent")
    if 400 <= status < 500 or (200 <= status < 300 and code is not None):
        msg = str(data.get("msg") or data.get("StatusMessage") or "").lower()
        if code not in (None, 0) and (code in (11232, 99991400) or
                any(s in msg for s in ("frequency limit", "too many requests", "rate limit"))):
            return result("retry", "rate", retry_after(response))
        reason = "http" if 400 <= status < 500 else "business"
        for term, category in (("key words not found", "keyword"), ("sign match fail", "signature"),
                               ("ip not allowed", "ip")):
            if term in msg:
                reason = category
                break
        return result("rejected", reason, 3)
    return result("unconfirmed", "invalid", 4)


def begin_attempt(db, key, now):
    db.execute("""INSERT INTO feishu_card_attempt(day,id,route,recipient,attempt,started,reason)
                  VALUES(?,?,?,?,?,?,'started')""", (*key, now))


def finish_attempt(db, key, evidence):
    db.execute("""UPDATE feishu_card_attempt SET reason=?,http_status=?,business_code=?,request_id=?
                  WHERE day=? AND id=? AND route=? AND recipient=? AND attempt=?""",
               (evidence.get("reason"), evidence.get("http"), evidence.get("code"), evidence.get("request_id"), *key))
