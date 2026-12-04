"""Fetch a bounded set of public news leads through iFinD's read-only MCP tool."""

import datetime as dt
import json
import os
import subprocess
import time
from urllib.parse import urlsplit

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.disclosures import Restricted, SourceError, clock, plain

ENDPOINT = "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-news-mcp"
TOKEN_ENV = "IFIND_AUTH_TOKEN"
REFRESH_INTERVAL = dt.timedelta(minutes=30)
ERROR_INTERVAL = dt.timedelta(minutes=1)
MAX_RESPONSE = 512_000


class AccessError(Restricted):
    def __init__(self, reason, retry=None):
        self.reason = reason
        message = {
            "auth_required": "iFinD 授权无效或已过期，请重新取得官方 MCP 密钥并连接。",
            "permission_denied": "iFinD 拒绝访问，请检查账号的热点资讯权限或试用资格。",
            "rate_limited": "iFinD 请求受限，请等待冷却后重试。",
        }[reason]
        super().__init__(message, retry)


def check_access(code, message=""):
    info = str(message).casefold()
    if str(code) == "429" or any(s in info for s in ("rate limit", "too many requests", "频率超限")):
        raise AccessError("rate_limited")
    if str(code) == "401" or any(s in info for s in ("unauthorized", "invalid_token", "invalid token",
            "token expired", "未登录", "登录已过期", "密钥无效", "令牌过期", "认证失败")):
        raise AccessError("auth_required", "3600")
    if str(code) == "403" or any(s in info for s in ("forbidden", "permission denied", "权限不足", "无权限")):
        raise AccessError("permission_denied", "3600")


def child_environment(token):
    return {**os.environ, TOKEN_ENV: token} if token else None


def messages(body, content_type):
    if "text/event-stream" in content_type:
        data = []
        for line in body.splitlines():
            if line.startswith(b"data:"):
                data.append(line[5:].lstrip())
            elif not line and data:
                yield json.loads(b"\n".join(data))
                data.clear()
        if data:
            yield json.loads(b"\n".join(data))
        return
    if body:
        yield json.loads(body)


def rpc(headers, method, params=None, request_id=None):
    payload = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        payload["params"] = params
    if request_id is not None:
        payload["id"] = request_id
    # The system curl negotiates HTTP/2 on macOS. Pass the key via stdin rather than process arguments.
    config = [f"header = {json.dumps(f'{name}: {value}') }" for name, value in headers.items()]
    config.append(f"data-binary = {json.dumps(json.dumps(payload))}")
    result = subprocess.run(["/usr/bin/curl", "-q", "--config", "-", "--silent", "--show-error",
                             "--connect-timeout", "4", "--max-time", "10", "--max-filesize", str(MAX_RESPONSE),
                             "--dump-header", "/dev/stderr", "--write-out", "\n%{http_code}", ENDPOINT],
                            input=("\n".join(config) + "\n").encode(), capture_output=True, timeout=12,
                            env={key: value for key, value in os.environ.items() if key != TOKEN_ENV})
    body, _, status = result.stdout.rpartition(b"\n")
    response_headers = {}
    for line in result.stderr.decode("iso-8859-1").splitlines():
        if line.startswith("HTTP/"):
            response_headers.clear()
        elif ":" in line:
            name, value = line.split(":", 1)
            response_headers[name.lower()] = value.strip()
    if status == b"429":
        raise AccessError("rate_limited", response_headers.get("retry-after"))
    check_access(status.decode("ascii", "replace"))
    if status not in (b"200", b"202", b"204"):
        raise SourceError(f"iFinD HTTP {status.decode()}" if status.isdigit() and status != b"000" else "iFinD 连接未完成")
    if session_id := response_headers.get("mcp-session-id"):
        headers["Mcp-Session-Id"] = session_id
    if request_id is None:
        return {}
    if len(body) > MAX_RESPONSE:
        raise SourceError("iFinD 响应超出大小上限")
    for frame in messages(body, response_headers.get("content-type", "")):
        if isinstance(frame, dict) and frame.get("id") == request_id:
            value = frame.get("result")
            if isinstance(value, dict) and not value.get("isError"):
                return value
            problem = frame.get("error") or {}
            if isinstance(problem, dict):
                check_access(problem.get("code"), problem.get("message", ""))
            if isinstance(value, dict):
                check_access(None, value.get("content", []))
            raise SourceError("iFinD 工具拒绝请求，请核对试用权限或额度")
    raise SourceError("iFinD 未返回匹配的工具结果")


def published_at(article, received):
    for key in ("资讯发布时间", "新闻发布时间", "发布时间", "发布日期", "发稿时间", "报道时间", "资讯时间", "时间", "日期",
                "publishTime", "publishDate", "publishedAt", "publish_time", "pub_time", "pubtime", "newsTime", "ctime", "datetime"):
        value = article.get(key)
        if value is None or isinstance(value, bool):
            continue
        raw = str(value).strip().replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
        try:
            if raw.isdigit() and len(raw) in (10, 13):
                timestamp = dt.datetime.fromtimestamp(int(raw)/(1000 if len(raw) == 13 else 1), SHANGHAI)
            elif len(raw) in (8, 10):
                day = dt.datetime.strptime(raw, "%Y%m%d").date() if len(raw) == 8 else dt.date.fromisoformat(raw)
                if day <= received.date():
                    return day.isoformat(), "date"
                continue
            else:
                timestamp = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
                timestamp = timestamp.astimezone(SHANGHAI) if timestamp.tzinfo else timestamp.replace(tzinfo=SHANGHAI)
            if timestamp <= received:
                return timestamp.isoformat(timespec="seconds"), "time"
        except (ValueError, OverflowError, OSError):
            continue
    return None, "unknown"


def parse_news(result, received):
    payload = result.get("structuredContent")
    if not isinstance(payload, dict):
        item = next((block for block in result.get("content", ())
                     if isinstance(block, dict) and block.get("type") == "text"), {})
        payload = json.loads(item.get("text", "{}"))
    if isinstance(payload, dict) and payload.get("code") not in (1, "1"):
        check_access(payload.get("code"), payload.get("msg") or payload.get("message", ""))
    if not isinstance(payload, dict) or payload.get("code") not in (1, "1"):
        raise SourceError("iFinD 热点未返回成功，试用额度或工具权限待核验")
    data = payload.get("data")
    articles = data.get("result") if isinstance(data, dict) else None
    if not isinstance(articles, list):
        raise SourceError("iFinD 热点结果格式已变化")
    rows = {}
    for article in articles:
        if not isinstance(article, dict) or not (title := plain(article.get("资讯标题") or article.get("title"))) or title in rows:
            continue
        link = str(article.get("URL") or article.get("url") or "")
        try:
            url = urlsplit(link)
            if (url.scheme != "https" or not url.hostname or url.username or url.password or "\\" in link
                    or any(char.isspace() or ord(char) < 32 for char in link)):
                link = ""
        except ValueError:
            link = ""
        published, precision = published_at(article, received)
        rows[title] = {"title": title[:180], "url": link[:800], "source": plain(article.get("信息来源"))[:50],
                       "seen": received.isoformat(timespec="seconds"),
                       **({"published": published, "precision": precision} if published else {})}
    return list(rows.values())[:10]


def fetch_news(token):
    stage = "建立连接"
    try:
        headers = {"Authorization": token, "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        hello = rpc(headers, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                            "clientInfo": {"name": "market-ladder", "version": "1"}}, 1)
        if version := hello.get("protocolVersion"):
            headers["MCP-Protocol-Version"] = version
        time.sleep(.55)
        stage = "完成握手"
        rpc(headers, "notifications/initialized")
        time.sleep(.55)
        stage = "查询热点"
        result = rpc(headers, "tools/call", {"name": "search_trending_news",
                                             "arguments": {"time_scope": "24小时", "size": 10}}, 2)
        stage = "解析热点"
        rows = parse_news(result, clock())
        return {"state": "ok", "count": len(rows), "rows": rows}
    except Restricted as error:
        return {"state": "error", "count": 0, "errors": [str(error)], "retryAt": error.retry_at,
                "reason": getattr(error, "reason", "rate_limited")}
    except SourceError as error:
        return {"state": "error", "count": 0, "errors": [str(error)], "reason": "unavailable"}
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError) as error:
        return {"state": "error", "count": 0, "errors": [f"iFinD {stage}失败（{type(error).__name__}）"],
                "reason": "unavailable"}
