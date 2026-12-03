"""Serve the complete workbench on loopback."""

import datetime as dt
import json
import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from urllib.parse import parse_qs, urlsplit

import requests

from market_ladder.catalyst.results import detail_candidate, report
from market_ladder.catalyst.store import archived as catalyst_archive, state as catalyst_state
from market_ladder.feeds.disclosures import SourceError, auction_quotes
from market_ladder.catalyst import scheduler as catalyst_schedule
from market_ladder.core.db import connect_sqlite, open_database

from market_ladder.core.settings import read_excluded_codes, save_settings
from market_ladder.paths import EXCLUDED_STOCKS, ROOT, WEB_DIR
from market_ladder.workbench.details import merge_catalyst_detail, stock_detail_job
from market_ladder.workbench.refresh import ArchiveRefresh
from market_ladder.workbench.renderer import render_page
from market_ladder.workbench.series import ChartCache, chart_archives, series
from market_ladder.feeds.market import SHANGHAI, market_board
from market_ladder.sprite.feishu import card, configuration, sending_enabled, signed, valid_webhook
from market_ladder.watch.adjustments import adjust_watch_pool, read_pool
from market_ladder.review.lhb import seat_history
from market_ladder.review.details import CHART_ADJUSTMENT

LOG = logging.getLogger("workbench")


def make_server(port, view, db_path, *, auto_refresh=False, auto_catalyst=False):
    with closing(open_database(db_path)):
        pass
    charts = ChartCache()
    chart_lock = Lock()
    client = ThreadPoolExecutor(max_workers=2, thread_name_prefix="chart")
    details_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="close-details")
    demand_worker = ThreadPoolExecutor(max_workers=2, thread_name_prefix="catalyst-details")
    demand_cache = ChartCache(limit=10, ttl=60)
    demand_gate = Lock()
    webhook_lock = Lock()
    last_test = 0
    stop_schedule = Event()
    root = ROOT
    refresh = ArchiveRefresh(db_path, stop_schedule, details_worker, automatic=auto_refresh)

    def settings():
        webhook, _ = configuration(db_path)
        return {"enabled": sending_enabled(db_path), "configured": valid_webhook(webhook)}

    def connect():
        return connect_sqlite(db_path)

    class Handler(BaseHTTPRequestHandler):
        def allowed(self):
            host = self.headers.get("Host")
            return host in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}

        def out(self, payload, *, status=200, content_type=None):
            html = isinstance(payload, str)
            body = (payload if html else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))).encode()
            self.send_response(status)
            self.send_header("Content-Type", (content_type or ("text/html" if html else "application/json")) + "; charset=utf-8")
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
                        return self.out(render_page(db, read_excluded_codes(EXCLUDED_STOCKS), service=True))
                if route.path == "/state":
                    state = dict(view[0])
                    state.pop("_liveMinutes", None)
                    excluded = read_excluded_codes(EXCLUDED_STOCKS)
                    state["rows"] = [row for row in state.get("rows", []) if row["symbol"][2:] not in excluded]
                    if "fresh" in state:
                        state["fresh"] = min(state["fresh"], len(state["rows"]))
                    state["events"] = [row for row in state.get("events", []) if row["symbol"][2:] not in excluded]
                    if state.get("auction"):
                        state["auction"] = {**state["auction"], "rows": [row for row in state["auction"]["rows"]
                                            if row["symbol"][2:] not in excluded]}
                    return self.out(state)
                if route.path == "/health":
                    return self.out({"version": 10})
                if route.path == "/vendor/lightweight-charts.js":
                    file = WEB_DIR / "vendor/lightweight-charts.js"
                    return self.out(file.read_text(encoding="utf-8"), content_type="text/javascript")
                if route.path == "/settings":
                    return self.out(settings())
                if route.path == "/refresh-status":
                    return self.out(refresh.status())
                if route.path == "/catalyst":
                    requested = parse_qs(route.query).get("day", [""])[0]
                    now = dt.datetime.now(SHANGHAI)
                    try:
                        day = dt.date.fromisoformat(requested) if requested else now.date()
                    except ValueError:
                        return self.out({"error": "交易日格式无效"}, status=400)
                    excluded = read_excluded_codes(EXCLUDED_STOCKS)
                    with closing(connect()) as db:
                        result = report(db, day.isoformat(), excluded)
                        if not requested and result["dates"] and (not result["lock"] and not result["rows"]
                                or now.time() >= dt.time(21, 30) and result["dates"][0] > day.isoformat()):
                            result = report(db, result["dates"][0], excluded)
                    return self.out(result)
                if route.path == "/series":
                    params = parse_qs(route.query)
                    symbol, day = params.get("symbol", [""])[0], params.get("day", [""])[0]
                    if not market_board(symbol) or day != view[0].get("day"):
                        return self.out({"error": "无该交易日的分时"}, status=404)
                    with closing(connect()) as db:
                        pool = read_pool(db, read_excluded_codes(EXCLUDED_STOCKS), target=day)
                        if not pool or not any(row["symbol"] == symbol for row in pool["stocks"]):
                            return self.out({"error": "股票不在该日观察池"}, status=404)
                        archives = chart_archives(charts, chart_lock, client, symbol, day)
                        frame = view[0]
                        partial = frame.get("_liveMinutes", {}).get(symbol) if frame.get("day") == day else None
                        return self.out(series(db, day, symbol, *archives, live_minute=partial))
                if route.path == "/detail":
                    params = parse_qs(route.query)
                    symbol, day = params.get("symbol", [""])[0], params.get("day", [""])[0]
                    excluded = read_excluded_codes(EXCLUDED_STOCKS)
                    if not market_board(symbol) or symbol[2:] in excluded:
                        return self.out({"error": "无该股票详情"}, status=404)
                    try:
                        day = dt.date.fromisoformat(day).isoformat()
                    except ValueError:
                        return self.out({"error": "交易日格式无效"}, status=400)
                    with closing(connect()) as db:
                        row = db.execute("SELECT payload FROM detail WHERE day=? AND symbol=?", (day, symbol)).fetchone()
                        candidate = detail_candidate(db, day, symbol) if params.get("context") == ["catalyst"] else None
                    payload = json.loads(row[0]) if row else {}
                    if candidate is None and not payload:
                        return self.out(payload)
                    fetched = {}
                    wants_adjusted = payload.get("adjustment") != CHART_ADJUSTMENT
                    wants_feeds = candidate is not None and (not payload.get("intraday") or payload.get("announcements") is None)
                    if wants_adjusted or wants_feeds:
                        with demand_gate:
                            future = demand_cache.fetch((symbol, day), time.monotonic(),
                                                        lambda *key: demand_worker.submit(stock_detail_job, root, *key))
                        if future:
                            try:
                                fetched = future.result(timeout=2.5)
                            except TimeoutError:
                                pass
                    return self.out(merge_catalyst_detail(payload, fetched, candidate))
                if route.path == "/seat":
                    key = parse_qs(route.query).get("key", [""])[0]
                    with closing(connect()) as db:
                        result = seat_history(db, key, read_excluded_codes(EXCLUDED_STOCKS))
                    return self.out(result) if result else self.out({"error": "席位记录暂缺"}, status=404)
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
                if self.path == "/refresh":
                    payload, status = refresh.start()
                    return self.out(payload, status=status)
                if self.path == "/watch-adjustment":
                    target, code, action = (body.get(key) for key in ("day", "code", "action"))
                    if not all(isinstance(value, str) for value in (target, code, action)):
                        return self.out({"error": "缺少观察池日期、股票代码或操作"}, status=400)
                    try:
                        target = dt.date.fromisoformat(target).isoformat()
                        code = code.strip()
                        excluded = read_excluded_codes(EXCLUDED_STOCKS)
                        live_quote = None
                        with closing(connect()) as db:
                            if body.get("source") == "catalyst":
                                if action != "add" or target != dt.datetime.now(SHANGHAI).date().isoformat():
                                    raise ValueError("只能将当日催化候选加入盯盘")
                                symbol = ("sh" if code.startswith("6") else "sz") + code
                                lock = catalyst_state(db, target, "lock")
                                candidate = detail_candidate(db, target, symbol) if lock and lock["state"] == "locked" else None
                                if (not candidate or code in excluded or candidate.get("risk")
                                        or (candidate.get("auction") or {}).get("status") == "risk"):
                                    raise ValueError("该股不在当日已锁定的可加入名单")
                                current = read_pool(db, excluded, target=target)
                                if not current:
                                    raise ValueError("该日暂无观察池")
                                if any(stock["symbol"] == symbol for stock in current["stocks"]):
                                    return self.out(current)
                                source = catalyst_archive(db, current["sourceDate"])
                                if symbol not in source.get("observationQuotes", {}):
                                    try:
                                        live_quote = auction_quotes([symbol]).get(symbol)
                                    except SourceError:
                                        raise ValueError("当日实时行情暂缺，请稍后再试") from None
                            pool = adjust_watch_pool(db, excluded, target, code, action, live_quote=live_quote)
                    except ValueError as error:
                        return self.out({"error": str(error)}, status=400)
                    except sqlite3.Error:
                        return self.out({"error": "观察池暂时无法写入，请稍后重试"}, status=503)
                    return self.out(pool)
                if self.path == "/settings":
                    changes = {}
                    for key in ("enabled",):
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
    server.details_executor = details_worker
    server.demand_executor = demand_worker
    server.stop_schedule = stop_schedule
    if auto_refresh:
        Thread(target=refresh.schedule, name="close-schedule", daemon=True).start()
    if auto_catalyst:
        server.catalyst_scheduler = Thread(target=catalyst_schedule.serve, name="catalyst-schedule",
                                           args=(db_path, stop_schedule, lambda: read_excluded_codes(EXCLUDED_STOCKS)),
                                           daemon=True)
        server.catalyst_scheduler.start()
    return server
