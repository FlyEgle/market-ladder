"""Serve the complete workbench on loopback."""

import datetime as dt
import json
import logging
import sqlite3
import subprocess
import sys
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from urllib.parse import parse_qs, urlsplit

import requests

import catalyst
import catalyst_schedule
from db_config import connect_sqlite

from dashboard import EXCLUDED_STOCKS, read_excluded_codes, render_page
from local_settings import save_settings
from dragon import INDEX
from market_data import SHANGHAI, market_board
from notify import card, configuration, sending_enabled, signed, valid_webhook
from observation import adjust_watch_pool, read_pool
from seat_registry import seat_history
from sprite_signals import MAX_GAP, bar_segment, baseline, minute_end, segment, time_slot
from sprite_store import dates_before, history, recent_events
from stock_details import CHART_ADJUSTMENT, intraday

LOG = logging.getLogger("workbench")


class ChartCache:
    def __init__(self, limit=60, ttl=300):
        self.entries = OrderedDict()
        self.limit, self.ttl = limit, ttl

    def fetch(self, key, now, submit):
        for old, (created, future) in list(self.entries.items()):
            if future.done() and (old[1] != key[1] or now - created >= self.ttl
                                  or future.cancelled() or future.exception() or not future.result()):
                del self.entries[old]
        if key not in self.entries:
            if len(self.entries) >= self.limit:
                removable = next((old for old, (_, future) in self.entries.items() if future.done()), None)
                if removable is None:
                    return None
                del self.entries[removable]
            self.entries[key] = now, submit(*key)
        self.entries.move_to_end(key)
        return self.entries[key][1]


def open_minute(ticks, now):
    if not ticks:
        return None
    last = ticks[-1]
    edge = minute_end(last[0])
    slot = time_slot(edge)
    if (not -2 <= now-last[0] <= MAX_GAP or minute_end(now) != edge
            or not bar_segment(slot) or segment(now) != bar_segment(slot)):
        return None
    boundary = edge - 60
    for i in range(len(ticks)-1, -1, -1):
        if ticks[i][0] <= boundary:
            break
    else:
        return None
    start = ticks[i]
    if boundary-start[0] > MAX_GAP or segment(start[0]) != segment(last[0]):
        return None
    for left, right in zip(ticks[i:], ticks[i+1:]):
        if (right[0]-left[0] > MAX_GAP or right[2] < left[2] or right[3] < left[3]
                or right[4] != left[4] and right[1:4] != left[1:4]):
            return None
    return {"slot":slot, "price":last[1], "vwap":last[2]/last[3] if last[3] > 0 else None,
            "amount":last[2]-start[2]}


def series(db, day, symbol, archived, index_archive=(), *, now=None):
    points = {}
    for stamp, price, vwap, amount in archived:
        slot = int(stamp[:2]) * 60 + int(stamp[2:])
        points[slot] = [price, vwap, amount]
    bars = history(db, symbol, 1, day, day).get(day, {})
    for slot, bar in bars.items():
        current = points.get(slot, [bar.close, None, None])
        points[slot] = [current[0], current[1], bar.amount]
    live = {}
    ticks = db.execute("""SELECT stamp,price,amount,shares,source
        FROM sprite_ticks WHERE day=? AND symbol=? ORDER BY stamp,source""", (day, symbol)).fetchall()
    for stamp, price, amount, shares, _ in ticks:
        point = dt.datetime.fromtimestamp(stamp, SHANGHAI)
        slot = point.hour * 60 + point.minute
        live[slot] = [slot + point.second / 60, price, amount / shares if shares > 0 else None]
    partial = open_minute(ticks, time.time() if now is None else now)
    if partial and partial["slot"] in bars:
        partial = None
    dates = dates_before(db, day)[-20:]
    median_amount, _ = baseline(history(db, symbol, 1, dates[0], dates[-1]), dates) if dates else ({}, {})
    index_ticks = {}
    index_ref = None
    for stamp, price, ref in db.execute("SELECT stamp,price,reference FROM sprite_index WHERE day=? ORDER BY stamp",(day,)):
        clock = dt.datetime.fromtimestamp(stamp, SHANGHAI)
        index_ref = ref
        index_ticks[clock.hour*60+clock.minute] = price
    index = {int(stamp[:2])*60+int(stamp[2:]):price for stamp,price,_,_ in index_archive}
    if not index_ref or not index:
        archive_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session'").fetchone()
        archived_session = db.execute("SELECT payload FROM session WHERE day=?", (day,)).fetchone() if archive_table else None
        saved_index = ((json.loads(archived_session[0]).get("pulse") or {}).get("index") or {}) if archived_session else {}
        if not index:
            index = {int(stamp[:2])*60+int(stamp[2:]):price for stamp,price in saved_index.get("minute", [])}
        if not index_ref:
            index_ref = saved_index.get("previous")
    index.update(index_ticks)
    if not index_ref and index:
        index_ref = index[min(index)]
    return {"minute": [[slot, *parts] for slot, parts in sorted(points.items())],
            "ticks": list(live.values()), "openMinute": partial, "median": sorted(median_amount.items()),
            "index": [[slot,(price/index_ref-1)*100] for slot,price in sorted(index.items())] if index_ref else [],
            "events": [event for event in recent_events(db, day) if event["symbol"] == symbol]}


def stock_detail_job(root, symbol, day):
    command = [sys.executable, str(root / "stock_details.py"), symbol, day]
    try:
        run = subprocess.run(command, cwd=root, timeout=38, check=True,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        return json.loads(run.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def merge_catalyst_detail(archived, fetched, candidate=None):
    result = {**fetched, **{field: value for field, value in archived.items()
                           if value is not None and (value or not fetched.get(field))}}
    if fetched.get("adjustment") == CHART_ADJUSTMENT and archived.get("adjustment") != CHART_ADJUSTMENT:
        for field in ("day", "week", "year", "movingAverages", "dailySource", "adjustment"):
            result[field] = fetched[field]
    if candidate is None:
        return result
    notices = list(result.get("announcements") or [])
    urls = {notice.get("url") for notice in notices}
    for event in candidate.get("events", ()):
        if event["source"] == "cninfo" and event["url"] not in urls:
            notices.append({"kind": "notice", "title": event["title"], "date": event["published"],
                            "source": "巨潮资讯", "url": event["url"], "major": True})
            urls.add(event["url"])
    if notices or "announcements" in result:
        result["announcements"] = notices
    return result


def make_server(port, view, db_path, *, auto_refresh=False, auto_catalyst=False):
    charts = ChartCache()
    chart_lock = Lock()
    client = ThreadPoolExecutor(max_workers=2, thread_name_prefix="chart")
    details_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="close-details")
    demand_worker = ThreadPoolExecutor(max_workers=2, thread_name_prefix="catalyst-details")
    demand_cache = ChartCache(limit=10, ttl=60)
    demand_gate = Lock()
    detail_jobs = {}
    webhook_lock = Lock()
    last_test = 0
    refresh_gate = Lock()
    refresh_state = {"state": "idle"}
    progress_file = None
    stop_schedule = Event()
    root = EXCLUDED_STOCKS.parent

    def refresh_progress():
        if progress_file is None:
            return None
        try:
            return json.loads(progress_file.read_text(encoding="utf-8")).get("message")
        except (OSError, ValueError, AttributeError):
            return None

    def archived_edition(day):
        try:
            with closing(connect()) as db:
                row = db.execute("SELECT payload FROM session WHERE day=?", (day,)).fetchone()
            return json.loads(row[0]) if row else {}
        except (sqlite3.Error, ValueError):
            return {}

    def run_details(path, output, day):
        command = [sys.executable, str(root / "dashboard.py"), "details", "--db", str(path),
                   "--output", str(output), "--day", day]
        try:
            subprocess.run(command, cwd=root, timeout=1800, check=True)
        except (OSError, subprocess.SubprocessError) as error:
            LOG.warning("%s 个股详情稍后可补档：%s", day, type(error).__name__)

    def refresh_archive(started, verify_close):
        nonlocal progress_file
        state = {"state": "error", "day": started.date().isoformat(), "error": "刷新未完成，请查看启动工作台的终端。"}
        try:
            with TemporaryDirectory(prefix="market-refresh-") as directory:
                progress_file = Path(directory) / "status.json"
                path = db_path.resolve()
                output_root = root if path == (root / "data/market.sqlite3").resolve() else path.parent
                output = output_root / "index.html"
                command = [sys.executable, str(root / "dashboard.py"), "refresh", "--db", str(path),
                           "--output", str(output), "--progress-file", str(progress_file), "--skip-details"]
                if verify_close:
                    command.append("--verify-close")
                try:
                    subprocess.run(command, cwd=root, timeout=600, check=True)
                except subprocess.CalledProcessError as error:
                    message = refresh_progress()
                    if error.returncode == 75:
                        state.update(state="deferred", error=message or "收盘数据暂时未通过核验")
                    elif error.returncode == 76:
                        state.update(state="skipped", error=message or "今日为非交易日")
                    elif message and message.startswith("收盘数据已归档"):
                        state.update(state="warning", error=message)
                else:
                    state = {"state": "done", "day": state["day"],
                             "message": refresh_progress() or "收盘归档已更新"}
                    if archived_edition(state["day"]).get("provisional"):
                        state["state"] = "provisional"
                if state["state"] in ("done", "provisional", "warning") and not stop_schedule.is_set():
                    key = state["day"], bool(archived_edition(state["day"]).get("provisional"))
                    for previous in list(detail_jobs):
                        if previous[0] != state["day"] and detail_jobs[previous].done():
                            del detail_jobs[previous]
                    if key not in detail_jobs or detail_jobs[key].done():
                        detail_jobs[key] = details_worker.submit(run_details, path, output, state["day"])
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            with refresh_gate:
                progress_file = None
                retry = started + dt.timedelta(minutes=15)
                if auto_refresh and state["state"] in ("deferred", "error") and retry.time() < dt.time(22):
                    state["nextRetry"] = retry.isoformat(timespec="seconds")
                if auto_refresh and state["state"] == "provisional":
                    after = started.replace(hour=17, minute=30, second=0, microsecond=0)
                    state["nextRetry"] = max(after, retry).isoformat(timespec="seconds") if started >= after else after.isoformat(timespec="seconds")
                refresh_state.clear()
                refresh_state.update(state)

    def start_refresh(*, verify_close=False):
        now = dt.datetime.now(SHANGHAI)
        if now.time() < dt.time(15, 15):
            return {"error": "北京时间 15:15 后可更新收盘归档。"}, 409
        with refresh_gate:
            if refresh_state["state"] == "running":
                return dict(refresh_state), 202
            if not verify_close and now.time() >= dt.time(17, 30):
                verify_close = bool(archived_edition(now.date().isoformat()).get("provisional"))
            refresh_state.clear()
            refresh_state.update(state="running", day=now.date().isoformat(), message="刷新请求已受理")
            Thread(target=refresh_archive, args=(now, verify_close), name="close-refresh", daemon=False).start()
            return dict(refresh_state), 202

    def schedule_refresh():
        while not stop_schedule.wait(10):
            now = dt.datetime.now(SHANGHAI)
            if now.weekday() >= 5 or not dt.time(15, 15) <= now.time() < dt.time(22):
                continue
            day = now.date().isoformat()
            with refresh_gate:
                retry = refresh_state.get("nextRetry")
                if refresh_state["state"] == "running" or (refresh_state.get("day") == day and
                        (refresh_state["state"] == "skipped" or (retry and now < dt.datetime.fromisoformat(retry)))):
                    continue
            edition = archived_edition(day)
            provisional = bool(edition.get("publishComplete") and edition.get("provisional"))
            if edition.get("publishComplete") and (not provisional or now.time() < dt.time(17, 30)):
                continue
            start_refresh(verify_close=provisional)

    def request_chart(symbol, day):
        try:
            return intraday(symbol, dt.date.fromisoformat(day))
        except (ValueError, KeyError, TypeError, AttributeError, requests.RequestException):
            return []

    def chart_archives(symbol, day):
        entries = []
        with chart_lock:
            for code in (symbol, INDEX):
                key = (code, day)
                entries.append(charts.fetch(key, time.monotonic(), lambda *args: client.submit(request_chart, *args)))
        deadline = time.monotonic() + 2.5
        result = []
        for future in entries:
            if future is None:
                result.append([])
                continue
            try:
                result.append(future.result(timeout=max(0, deadline - time.monotonic())))
            except (TimeoutError, ValueError, TypeError, OSError):
                result.append([])
        return result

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
                    file = EXCLUDED_STOCKS.parent / "vendor/lightweight-charts.js"
                    return self.out(file.read_text(encoding="utf-8"), content_type="text/javascript")
                if route.path == "/settings":
                    return self.out(settings())
                if route.path == "/refresh-status":
                    with refresh_gate:
                        state = dict(refresh_state)
                        if state["state"] == "running" and (message := refresh_progress()):
                            state["message"] = message
                    if state["state"] == "idle":
                        now = dt.datetime.now(SHANGHAI)
                        day = now.date().isoformat()
                        edition = archived_edition(day)
                        if edition.get("provisional"):
                            state.update(state="provisional", day=day, message="收盘初版已发布，等待 BaoStock 复核")
                            if auto_refresh and now.time() < dt.time(17, 30):
                                state["nextRetry"] = now.replace(hour=17, minute=30, second=0, microsecond=0).isoformat()
                    return self.out(state)
                if route.path == "/catalyst":
                    requested = parse_qs(route.query).get("day", [""])[0]
                    now = dt.datetime.now(SHANGHAI)
                    try:
                        day = dt.date.fromisoformat(requested) if requested else now.date()
                    except ValueError:
                        return self.out({"error": "交易日格式无效"}, status=400)
                    excluded = read_excluded_codes(EXCLUDED_STOCKS)
                    with closing(connect()) as db:
                        result = catalyst.report(db, day.isoformat(), excluded)
                        if not requested and result["dates"] and (not result["lock"] and not result["rows"]
                                or now.time() >= dt.time(21, 30) and result["dates"][0] > day.isoformat()):
                            result = catalyst.report(db, result["dates"][0], excluded)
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
                        return self.out(series(db, day, symbol, *chart_archives(symbol, day)))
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
                        candidate = catalyst.detail_candidate(db, day, symbol) if params.get("context") == ["catalyst"] else None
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
                    payload, status = start_refresh()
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
                                lock = catalyst.state(db, target, "lock") if catalyst.known_table(db, "catalyst_scan") else None
                                candidate = catalyst.detail_candidate(db, target, symbol) if lock and lock["state"] == "locked" else None
                                if (not candidate or code in excluded or candidate.get("risk")
                                        or (candidate.get("auction") or {}).get("status") == "risk"):
                                    raise ValueError("该股不在当日已锁定的可加入名单")
                                current = read_pool(db, excluded, target=target)
                                if not current:
                                    raise ValueError("该日暂无观察池")
                                if any(stock["symbol"] == symbol for stock in current["stocks"]):
                                    return self.out(current)
                                source = catalyst.archived(db, current["sourceDate"])
                                if symbol not in source.get("observationQuotes", {}):
                                    try:
                                        live_quote = catalyst.auction_quotes([symbol]).get(symbol)
                                    except catalyst.SourceError:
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
        Thread(target=schedule_refresh, name="close-schedule", daemon=True).start()
    if auto_catalyst:
        server.catalyst_scheduler = Thread(target=catalyst_schedule.serve, name="catalyst-schedule",
                                           args=(db_path, stop_schedule, lambda: read_excluded_codes(EXCLUDED_STOCKS)),
                                           daemon=True)
        server.catalyst_scheduler.start()
    return server
