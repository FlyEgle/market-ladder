"""Serve the complete workbench on loopback."""

import datetime as dt
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from urllib.parse import parse_qs, urlsplit

import requests

from dashboard import EXCLUDED_STOCKS, read_excluded_codes, render_page
from local_settings import read_settings, save_settings
from market_data import SHANGHAI, market_board
from notify import card, configuration, sending_enabled, signed, valid_webhook
from observation import read_pool
from sprite_signals import baseline
from sprite_store import dates_before, history, recent_events
from stock_details import intraday


def series(db, day, symbol, archived):
    points = {}
    for stamp, price, vwap, amount in archived:
        slot = int(stamp[:2]) * 60 + int(stamp[2:])
        points[slot] = [price, vwap, amount]
    bars = history(db, symbol, 1, day, day).get(day, {})
    for slot, bar in bars.items():
        current = points.get(slot, [bar.close, None, None])
        points[slot] = [current[0], current[1], bar.amount]
    live = {}
    for stamp, price, amount, shares in db.execute(
        "SELECT stamp,price,amount,shares FROM sprite_ticks WHERE day=? AND symbol=? ORDER BY stamp", (day, symbol)
    ):
        point = dt.datetime.fromtimestamp(stamp, SHANGHAI)
        slot = point.hour * 60 + point.minute
        live[slot] = [slot + point.second / 60, price, amount / shares if shares > 0 else None]
    dates = dates_before(db, day)[-20:]
    median_amount, _ = baseline(history(db, symbol, 1, dates[0], dates[-1]), dates) if dates else ({}, {})
    return {"minute": [[slot, *parts] for slot, parts in sorted(points.items())],
            "ticks": list(live.values()), "median": sorted(median_amount.items()),
            "events": [event for event in recent_events(db, day) if event["symbol"] == symbol]}


def make_server(port, view, db_path):
    excluded = read_excluded_codes(EXCLUDED_STOCKS)
    charts = {}
    chart_lock = Lock()
    client = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chart")
    webhook_lock = Lock()
    last_test = 0

    def request_chart(symbol, day):
        try:
            return intraday(symbol, dt.date.fromisoformat(day))
        except (ValueError, KeyError, TypeError, requests.RequestException):
            return []

    def chart_archive(symbol, day):
        with chart_lock:
            key = (symbol, day)
            entry = charts.get(key)
            if entry is None or time.monotonic() - entry[0] >= 300:
                entry = time.monotonic(), client.submit(request_chart, symbol, day)
                charts[key] = entry
            future = entry[1]
        return future.result() if future.done() else []

    def settings():
        config = read_settings(db_path)
        webhook, _ = configuration(db_path)
        return {"enabled": sending_enabled(db_path), "configured": valid_webhook(webhook),
                "excludeLoss": config.get("excludeLoss") is True, "excludeStar": config.get("excludeStar") is True}

    def connect():
        return sqlite3.connect(db_path, timeout=8)

    class Handler(BaseHTTPRequestHandler):
        def allowed(self):
            host = self.headers.get("Host")
            return host in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}

        def out(self, payload, *, status=200):
            html = isinstance(payload, str)
            body = (payload if html else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))).encode()
            self.send_response(status)
            self.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.allowed():
                return self.out({"error": "仅可通过本机访问"}, status=403)
            route = urlsplit(self.path)
            try:
                if route.path == "/":
                    with closing(connect()) as db:
                        return self.out(render_page(db, excluded, service=True))
                if route.path == "/state":
                    return self.out(view[0])
                if route.path == "/health":
                    return self.out({"version": 2})
                if route.path == "/settings":
                    return self.out(settings())
                if route.path == "/series":
                    params = parse_qs(route.query)
                    symbol, day = params.get("symbol", [""])[0], params.get("day", [""])[0]
                    if not market_board(symbol) or day != view[0].get("day"):
                        return self.out({"error": "无该交易日的分时"}, status=404)
                    with closing(connect()) as db:
                        pool = read_pool(db, excluded, target=day)
                        if not pool or not any(row["symbol"] == symbol for row in pool["stocks"]):
                            return self.out({"error": "股票不在该日观察池"}, status=404)
                        return self.out(series(db, day, symbol, chart_archive(symbol, day)))
                return self.out({"error": "未找到页面"}, status=404)
            except (OSError, sqlite3.Error, ValueError, TypeError):
                self.out({"error": "本地数据暂不可用"}, status=503)

        def do_POST(self):
            nonlocal last_test
            if (not self.allowed() or self.headers.get("Origin") != "http://" + self.headers.get("Host", "")
                    or self.headers.get_content_type() != "application/json"):
                return self.out({"error": "只接受工作台内操作"}, status=403)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
                if self.path == "/settings":
                    changes = {}
                    for key in ("enabled", "excludeLoss", "excludeStar"):
                        if key in body:
                            if not isinstance(body[key], bool):
                                raise ValueError
                            changes[key] = body[key]
                    for key in ("webhook", "secret"):
                        if key in body:
                            if not isinstance(body[key], str) or len(body[key]) > 600:
                                raise ValueError
                            changes[key] = body[key].strip()
                    if changes.get("webhook") and not valid_webhook(changes["webhook"]):
                        return self.out({"error": "请输入有效的飞书机器人 Webhook"}, status=400)
                    current = configuration(db_path)[0]
                    if changes.get("enabled") and not valid_webhook(changes.get("webhook", current)):
                        return self.out({"error": "先保存有效的机器人地址"}, status=400)
                    save_settings(db_path, changes)
                    return self.out(settings())
                if self.path == "/test-card":
                    webhook, secret = configuration(db_path)
                    if not valid_webhook(webhook):
                        return self.out({"error": "先保存有效的机器人地址"}, status=400)
                    with webhook_lock:
                        now = time.monotonic()
                        if now - last_test < 5:
                            return self.out({"error": "请隔 5 秒再试"}, status=429)
                        last_test = now
                    payload = signed(card("收盘研究台 · 测试卡片", ["已收到本机工作台测试请求。"]), secret)
                    response = requests.post(webhook, json=payload, timeout=(3, 6), allow_redirects=False)
                    response.raise_for_status()
                    result = response.json()
                    if not isinstance(result, dict) or result.get("code", result.get("StatusCode")) != 0:
                        return self.out({"error": "飞书未确认测试卡片，请核对机器人与签名设置"}, status=502)
                    return self.out({"sent": True})
                return self.out({"error": "未知操作"}, status=404)
            except (ValueError, TypeError, OSError, requests.RequestException):
                self.out({"error": "保存或发送失败，请检查本地设置和网络"}, status=400)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    server.chart_executor = client
    return server
