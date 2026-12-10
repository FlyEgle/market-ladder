"""Serve the complete workbench on loopback."""

import datetime as dt
import json
import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from urllib.parse import parse_qs, urlsplit

import requests

from market_ladder.catalyst.results import detail_candidate, report
from market_ladder.catalyst.store import archived as catalyst_archive, state as catalyst_state
from market_ladder.feeds.disclosures import SourceError, auction_quotes
from market_ladder.catalyst import manual as catalyst_manual, scheduler as catalyst_schedule
from market_ladder.catalyst.personal import PersonalResearch
from market_ladder.feeds.deepseek import DeepSeekError
from market_ladder.catalyst.session import AFTER_CLOSE
from market_ladder.core.fast_json import dumps_json_bytes
from market_ladder.core.db import connect_sqlite, open_database
from market_ladder.core.keychain import deepseek_keychain, ifind_keychain, hithink_keychain
from market_ladder.workbench.hithink_session import HithinkSession
from market_ladder.workbench import reason_jobs
from market_ladder.review.reason_config import load_config as reason_config
from market_ladder.review.reasons import reason_text
from market_ladder.workbench.ifind_session import IFindSession

from market_ladder.core.settings import custom_clusters, excluded_stocks, read_excluded_codes, save_settings
from market_ladder.core.locks import database_lock
from market_ladder.core.retention import maintain
from market_ladder.review import trade_outcomes, judgments
from market_ladder.review.replay import strategy_replay
from market_ladder.watch import holdings
from market_ladder.workbench.operations import feishu_cards, file_sizes, system_health
from market_ladder.paths import EXCLUDED_STOCKS, ROOT, WEB_DIR
from market_ladder.workbench.details import (
    completed_archive, earlier_detail, merge_catalyst_detail, minute_payload, stock_detail_job, stock_detail_response, watch_stock_snapshot,
)
from market_ladder.workbench.live_kline import live_klines
from market_ladder.workbench.events import Channel, LiveView, StopEvent
from market_ladder.workbench import qualification_jobs
from market_ladder.workbench.refresh import ArchiveRefresh
from market_ladder.workbench.renderer import render_page, render_session
from market_ladder.workbench.response_cache import (
    Packet, RadarMetadata, ResponseCache, accepts_gzip, install_versions, radar_version, session_version, signature,
)
from market_ladder.workbench.series import ChartCache, chart_requests, chart_result, series
from market_ladder.sprite.resonance import INDEX
from market_ladder.feeds.market import SHANGHAI, market_board
from market_ladder.sprite.feishu import card, configuration, sending_enabled, signed, valid_webhook
from market_ladder.watch.adjustments import CATALYST_ROLE, MANUAL_ROLE, adjust_watch_pool, lookup_watch_stocks, read_pool, watch_prices
from market_ladder.review.lhb import seat_history
from market_ladder.limit import seats as radar_seats
from market_ladder.limit.store import report as radar_report
from market_ladder.review.details import DETAIL_FEEDS, archived_detail, archived_quote, chart_missing

LOG = logging.getLogger("workbench")
PRIVATE_LEDGERS = {"/trade-outcomes": trade_outcomes, "/judgments": judgments}


def make_server(port, view, db_path, *, auto_refresh=False, auto_catalyst=False):
    with closing(open_database(db_path)) as db:
        install_versions(db)
    responses = ResponseCache()
    radar_metadata = RadarMetadata()
    charts = ChartCache(live_ttl=18)
    chart_lock = Lock()
    client = ThreadPoolExecutor(max_workers=2, thread_name_prefix="chart")
    details_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="close-details")
    demand_worker = ThreadPoolExecutor(max_workers=2, thread_name_prefix="catalyst-details")
    demand_cache = ChartCache(limit=10, ttl=60)
    demand_gate = Lock()
    webhook_lock = Lock()
    last_test = 0
    ifind = IFindSession(ifind_keychain())
    hithink = HithinkSession(hithink_keychain())
    def sprite_state(raw):
        state = dict(raw)
        state["mode"] = "live" if auto_refresh else "preview"
        state.pop("_liveMinutes", None)
        excluded = read_excluded_codes(EXCLUDED_STOCKS)
        state["rows"] = [row for row in state.get("rows", []) if row["symbol"][2:] not in excluded]
        if "fresh" in state:
            state["fresh"] = min(state["fresh"], len(state["rows"]))
        state["events"] = [row for row in state.get("events", []) if row["symbol"][2:] not in excluded]
        if state.get("auction"):
            state["auction"] = {**state["auction"], "rows": [row for row in state["auction"]["rows"]
                                if row["symbol"][2:] not in excluded]}
        return state

    last_raw = None

    def sprite_frame(prior):
        nonlocal last_raw
        raw = view[0]
        key = (id(raw), signature(EXCLUDED_STOCKS))
        if raw is last_raw and key == prior:
            return key, None
        last_raw = raw
        return key, dumps_json_bytes(sprite_state(raw))

    def radar_data(db, day, timeline, seats_open):
        result = radar_report(db, day, timeline=timeline)
        result["seatsOpen"] = seats_open
        return result

    def radar_frame(prior):
        now = dt.datetime.now(SHANGHAI)
        day = now.date().isoformat()
        seats_open = dt.time(9,25) <= now.time() < dt.time(15)
        with closing(connect()) as db:
            db.execute("BEGIN")
            version = radar_version(db, day, False, seats_open, radar_metadata)
            if version == prior:
                return version, None
            key = ("/limit-live", version)
            with responses.gates[hash(key) % len(responses.gates)]:
                packet = responses.get(key)
                if packet is None:
                    packet = Packet.make(dumps_json_bytes(radar_data(db, day, False, seats_open)), "application/json")
                    responses.put(key, packet)
            return version, packet.body

    channels = {"sprite": Channel("sprite", sprite_frame, 1 if isinstance(view, LiveView) else .1),
                "limit": Channel("limit", radar_frame, .3)}
    if isinstance(view, LiveView):
        view.notify = channels["sprite"].wake
    stop_schedule = StopEvent(channels)
    personal = PersonalResearch(db_path,lambda: read_excluded_codes(EXCLUDED_STOCKS), credentials=deepseek_keychain())
    root = ROOT
    refresh = ArchiveRefresh(db_path, stop_schedule, details_worker, automatic=auto_refresh)

    def settings():
        webhook, _ = configuration(db_path)
        return {"enabled": sending_enabled(db_path), "configured": valid_webhook(webhook)}

    def connect():
        return connect_sqlite(db_path)

    def queue_stock_detail(symbol, day):
        with demand_gate:
            return demand_cache.fetch((symbol, day), time.monotonic(),
                                       lambda *key: demand_worker.submit(stock_detail_job, root, db_path.resolve(), *key))

    class Handler(BaseHTTPRequestHandler):
        def allowed(self):
            host = self.headers.get("Host")
            return host in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}

        def send_packet(self, packet, compress):
            headers = self.headers
            zipped = compress and len(packet.body) > 4096 and accepts_gzip(headers.get("Accept-Encoding", ""))
            if zipped:
                packet = responses.compressed(packet)
            tags = [tag.strip().removeprefix("W/") for tag in headers.get("If-None-Match", "").split(",")]
            matched = packet.etag in tags or "*" in tags
            self.send_response(304 if matched else 200)
            self.send_header("ETag", packet.etag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if compress:
                self.send_header("Vary", "Accept-Encoding")
            if zipped:
                self.send_header("Content-Encoding", "gzip")
            if not matched:
                self.send_header("Content-Type", packet.mime + "; charset=utf-8")
                self.send_header("Content-Length", str(len(packet.body)))
            self.end_headers()
            if not matched:
                self.wfile.write(packet.body)

        def cached(self, key, build, *, db=None, mime=None, compress=False):
            # Serialize concurrent cold builds, never hold a lock or a SQLite
            # snapshot while flushing a response to a slow reader.
            with responses.gates[hash(key) % len(responses.gates)]:
                packet = responses.get(key)
                if packet is None:
                    value = build()
                    if db:
                        db.rollback()
                    if value is None:
                        return self.out({"error": "该交易日尚未归档"}, status=404)
                    self.build_key = key
                    # out() constructs the representation without writing it yet.
                    try:
                        packet = self.out(value, content_type=mime) if mime else self.out(value)
                    finally:
                        self.build_key = None
                    if not isinstance(packet, Packet):
                        return packet
                elif db:
                    db.rollback()
            return self.send_packet(packet, compress)

        def out(self, payload, *, status=200, content_type=None):
            html = isinstance(payload, str)
            body = payload.encode() if html else dumps_json_bytes(payload)
            if key := getattr(self, "build_key", None):
                packet = Packet.make(body, content_type or ("text/html" if html else "application/json"))
                responses.put(key, packet)
                return packet
            if getattr(self, "command", "") in ("POST", "PUT", "DELETE") and 200 <= status < 300:
                responses.mutated()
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
                        db.execute("BEGIN")
                        version = session_version(db, None, EXCLUDED_STOCKS, db_path.with_name("custom_clusters.local.json"), WEB_DIR)
                        return self.cached(("/", responses.epoch, version), lambda: render_page(
                            db, read_excluded_codes(EXCLUDED_STOCKS), service=True), db=db, compress=True)
                if route.path in ("/assets/base.css", "/assets/panels.css", "/assets/extensions.js", "/assets/extensions.css", "/assets/holdings.js", "/assets/ledgers.js", "/assets/qualification.js", "/assets/reason-controls.js"):
                    name = route.path.rsplit("/", 1)[1]
                    css = name.endswith(".css")
                    file = WEB_DIR / ("styles" if css else "scripts") / name
                    return self.cached((file, signature(file)), lambda: file.read_text(encoding="utf-8"),
                                       mime="text/css" if css else "text/javascript")
                if route.path in PRIVATE_LEDGERS:
                    if self.headers.get("Origin") not in (None, "http://" + self.headers.get("Host", "")):
                        return self.out({"error": "仅可在本机工作台查阅"}, status=403)
                    with closing(connect()) as db:
                        return self.out(PRIVATE_LEDGERS[route.path].report(db, dt.datetime.now(SHANGHAI)))
                if route.path == "/holdings":
                    with closing(connect()) as db:
                        return self.out({"stocks":holdings.rows(db,dt.datetime.now(SHANGHAI).date().isoformat()),
                                         "limit":holdings.LIMIT})
                if route.path == "/strategy-replay":
                    values = parse_qs(route.query, keep_blank_values=True).get("days", ["20"])
                    if len(values) != 1 or not values[0].isascii() or not values[0].isdigit() or len(values[0]) > 3 or not 1 <= int(values[0]) <= 250:
                        return self.out({"error": "回看范围为 1–250 个归档交易日"}, status=400)
                    with closing(connect()) as db, db:
                        db.execute("BEGIN")
                        return self.out(strategy_replay(db, int(values[0])))
                if route.path in ("/system-health", "/feishu-cards"):
                    now = dt.datetime.now(SHANGHAI)
                    with personal.credential_guard:
                        personal.load_credentials()
                        connected = personal.connected
                        private_values = (personal.token, personal.saved_token)
                    with closing(connect()) as db:
                        if route.path == "/system-health":
                            return self.out(system_health(db, db_path, view[0], ifind.status(db), connected,
                                                          auto_catalyst, now))
                        values = parse_qs(route.query, keep_blank_values=True).get("day", [now.date().isoformat()])
                        try:
                            if len(values) != 1 or dt.date.fromisoformat(values[0]).isoformat() != values[0]:
                                raise ValueError
                        except ValueError:
                            return self.out({"error":"请使用 YYYY-MM-DD 日期"}, status=400)
                        filters = parse_qs(route.query, keep_blank_values=True).get("state", ["all"])
                        if len(filters) != 1 or filters[0] not in ("all", "failed", "sent"):
                            return self.out({"error":"无效投递状态"}, status=400)
                        return self.out(feishu_cards(db, db_path, values[0], (*private_values, ifind.token()),
                                                    state_filter=filters[0]))
                if route.path in ("/excluded-stocks","/custom-clusters"):
                    with closing(connect()) as db:
                        if route.path == "/excluded-stocks":
                            return self.out(excluded_stocks(db, db_path, EXCLUDED_STOCKS))
                        return self.out(custom_clusters(db, db_path, read_excluded_codes(EXCLUDED_STOCKS)))
                if route.path == "/hithink-status":
                    return self.out({**hithink.status(), "job": reason_jobs.status(db_path),
                                     "lookbackTradingDays": reason_config()["lookback_trading_days"]})
                if route.path == "/reasons-collect":
                    return self.out(reason_jobs.status(db_path))
                if route.path == "/qualification-collect":
                    return self.out(qualification_jobs.status(db_path))
                if route.path in ("/session", "/qualification", "/reason-text"):
                    params = parse_qs(route.query, keep_blank_values=True)
                    days = params.get("day", [])
                    try:
                        if len(days) != 1 or dt.date.fromisoformat(days[0]).isoformat() != days[0]:
                            raise ValueError
                    except ValueError:
                        return self.out({"error": "请使用 YYYY-MM-DD 交易日"}, status=400)
                    if route.path == "/reason-text":
                        symbols = params.get("symbol", [])
                        if len(symbols) != 1 or not market_board(symbols[0]):
                            return self.out({"error": "无效证券代码"}, status=400)
                        if symbols[0][2:] in read_excluded_codes(EXCLUDED_STOCKS):
                            return self.out({"error": "该股票已排除"}, status=404)
                        with closing(connect()) as db:
                            result = reason_text(db, days[0], symbols[0])
                        return self.out(result)
                    if route.path == "/qualification":
                        from market_ladder.review.qualification import report as qualification_report
                        with closing(connect()) as db:
                            db.execute("PRAGMA query_only=ON")
                            db.execute("BEGIN")
                            if not db.execute("SELECT 1 FROM session WHERE day=?", (days[0],)).fetchone():
                                return self.out({"error": "该交易日尚未归档"}, status=404)
                            try:
                                result = qualification_report(db, days[0])
                                result["canCollect"] = qualification_jobs.can_collect(days[0])
                            except (KeyError, TypeError, ValueError) as error:
                                LOG.warning("资格卡规则或证据结构异常 (%s)", type(error).__name__)
                                return self.out({"error": "资格卡规则或本地证据格式有误，请检查配置后重新核验"}, status=503)
                        return self.out(result)
                    with closing(connect()) as db:
                        db.execute("BEGIN")
                        version = session_version(db, days[0], EXCLUDED_STOCKS, db_path.with_name("custom_clusters.local.json"), WEB_DIR)
                        return self.cached(("/session", responses.epoch, version), lambda: render_session(
                            db, days[0], read_excluded_codes(EXCLUDED_STOCKS), include_details=False, service=True), db=db, compress=True)
                if route.path in ("/events/sprite", "/events/limit"):
                    return channels[route.path.rsplit("/",1)[1]].stream(self)
                if route.path == "/state":
                    return self.out(sprite_state(view[0]))
                if route.path == "/health":
                    return self.out({"version": 13})
                if route.path == "/attention":
                    from market_ladder.review.attention import attention_view
                    try:
                        day = dt.date.fromisoformat(parse_qs(route.query).get("day", [""])[0]).isoformat()
                    except ValueError:
                        return self.out({"error":"交易日格式无效"},status=400)
                    with closing(connect()) as db:
                        if not db.execute("SELECT 1 FROM session WHERE day=?", (day,)).fetchone():
                            return self.out({"error":"该交易日尚未归档"},status=404)
                        return self.out(attention_view(db,day))
                if route.path == "/limit-live":
                    params = parse_qs(route.query)
                    try:
                        day = dt.date.fromisoformat(params["day"][0]) if "day" in params else dt.datetime.now(SHANGHAI).date()
                    except ValueError:
                        return self.out({"error":"交易日格式无效"},status=400)
                    with closing(connect()) as db:
                        db.execute("BEGIN")
                        now = dt.datetime.now(SHANGHAI)
                        seats_open = day == now.date() and dt.time(9,25) <= now.time() < dt.time(15)
                        timeline = params.get("timeline") == ["1"]
                        version = radar_version(db, day.isoformat(), timeline, seats_open, radar_metadata)
                        return self.cached(("/limit-live", version), lambda: radar_data(
                            db, day.isoformat(), timeline, seats_open), db=db)
                if route.path == "/vendor/lightweight-charts.js":
                    file = WEB_DIR / "vendor/lightweight-charts.js"
                    return self.cached((file, signature(file)), lambda: file.read_text(encoding="utf-8"), mime="text/javascript")
                if route.path == "/settings":
                    return self.out(settings())
                if route.path == "/refresh-status":
                    with closing(connect()) as db:
                        return self.out({**refresh.status(), "ifindAccess": ifind.status(db)})
                if route.path == "/catalyst":
                    requested = parse_qs(route.query).get("day", [""])[0]
                    now = dt.datetime.now(SHANGHAI)
                    try:
                        day = dt.date.fromisoformat(requested) if requested else now.date()
                    except ValueError:
                        return self.out({"error": "交易日格式无效"}, status=400)
                    excluded = read_excluded_codes(EXCLUDED_STOCKS)
                    with closing(connect()) as db:
                        upcoming, = db.execute("SELECT min(target_day) FROM observation_pool WHERE target_day>?",
                                               (now.date().isoformat(),)).fetchone()
                        result = report(db, day.isoformat(), excluded)
                        latest = next(iter(result["dates"]), None)
                        if not requested and latest:
                            if latest > result["day"] and (now.time() >= AFTER_CLOSE or
                                    catalyst_manual.trading_day(db, day.isoformat()) is False):
                                preview = report(db, latest, excluded)
                                if preview["draftReady"] or (preview.get("ifind") or {}).get("rows") or preview["usLandscapeReady"]:
                                    result = preview
                            elif latest <= result["day"] and not auto_catalyst and not result["lock"] and not result["rows"]:
                                result = report(db, latest, excluded)
                        result["upcomingDay"] = upcoming
                        result["autoScan"] = auto_catalyst
                        target = dt.date.fromisoformat(upcoming) if upcoming else None
                        result["nextScan"] = catalyst_schedule.next_scan(now, target) if auto_catalyst else None
                        result["scanAccess"] = catalyst_manual.availability(db, now)
                        result["scanJob"] = catalyst_manual.status(db, db_path, now)
                        access = result["ifindAccess"] = ifind.status(db)
                        result["ifindConnected"] = access["configured"] and access["state"] not in ("auth_required", "permission_denied")
                    return self.out(result)
                if route.path == "/catalyst-personal":
                    key = parse_qs(route.query).get("job", [""])[0]
                    with closing(connect()) as db:
                        return self.out(personal.status(db,key))
                if route.path == "/watch-lookup":
                    params = parse_qs(route.query)
                    day, term = params.get("day", [""])[0], params.get("q", [""])[0]
                    try:
                        day = dt.date.fromisoformat(day).isoformat()
                    except ValueError:
                        return self.out({"error": "交易日格式无效"}, status=400)
                    with closing(connect()) as db:
                        return self.out(lookup_watch_stocks(db, read_excluded_codes(EXCLUDED_STOCKS), day, term))
                if route.path == "/series":
                    params = parse_qs(route.query)
                    symbol, day = params.get("symbol", [""])[0], params.get("day", [""])[0]
                    if not market_board(symbol) or symbol[2:] in read_excluded_codes(EXCLUDED_STOCKS):
                        return self.out({"error": "无该股票分时"}, status=404)
                    try:
                        if dt.date.fromisoformat(day).isoformat() != day:
                            raise ValueError
                    except ValueError:
                        return self.out({"error": "交易日格式无效"}, status=400)
                    frame, now = view[0], dt.datetime.now(SHANGHAI)
                    if day not in (now.date().isoformat(), frame.get("day")):
                        return self.out({"error": "无该交易日的分时"}, status=404)
                    futures = chart_requests(charts, chart_lock, client, (symbol, INDEX), day, now)
                    deadline = time.monotonic() + 2.5
                    stock, index = [chart_result(f, deadline) for f in futures]
                    live_minutes = frame.get("_liveMinutes", {}) if frame.get("day") == day else {}
                    partial = live_minutes.get(symbol)
                    with closing(connect()) as db:
                        result = series(db, day, symbol, stock.get("minute", ()), index.get("minute", ()),
                                        now=now.timestamp(), live_minute=partial, pending_index=live_minutes.get(INDEX, ()))
                    result.update(reference=stock.get("reference"), upper=stock.get("upper"))
                    return self.out(result)
                if route.path in ("/stock-detail", "/detail"):
                    params = parse_qs(route.query)
                    symbol, requested = params.get("symbol", [""])[0], params.get("day", [""])[0]
                    excluded = read_excluded_codes(EXCLUDED_STOCKS)
                    if not market_board(symbol) or symbol[2:] in excluded:
                        return self.out({"error": "无该股票详情"}, status=404)
                    try:
                        requested = dt.date.fromisoformat(requested)
                    except ValueError:
                        return self.out({"error": "交易日格式无效"}, status=400)
                    context = params.get("context", [""])[0]
                    now = dt.datetime.now(SHANGHAI)
                    today = now.date().isoformat()
                    frame = view[0] if view[0].get("day") == today else {}
                    partial = frame.get("_liveMinutes", {}).get(symbol)
                    live_row = next((r for r in frame.get("rows", ()) if r.get("symbol") == symbol), {})
                    live_quote = live_row.get("quote") or {}
                    live_upper = live_quote.get("upper")
                    if params.get("minutes") == ["1"]:
                        if requested != now.date() or now.time() < dt.time(9, 30):
                            return self.out({"error": "实时分时日期无效"}, status=400)
                        future, = chart_requests(charts, chart_lock, client, (symbol,), today, now)
                        remote = chart_result(future, time.monotonic() + 2.5)
                        with closing(connect()) as db:
                            result = minute_payload(db, symbol, today, now, realtime=True, remote=remote,
                                                    partial=partial, upper=live_upper)
                            if params.get("klines") == ["1"]:
                                if now.time() >= dt.time(15) and db.execute(
                                        "SELECT 1 FROM session WHERE day=?", (today,)).fetchone():
                                    result["archiveReady"] = True
                                else:
                                    history = earlier_detail(db, symbol, today)
                                    overlay = live_klines(history, today, result["intraday"], remote, live_quote)
                                    if overlay.get("klineLiveSkipped"):
                                        overlay = {**history, "chartDay": history["day"][-1][0],
                                                   "klineLive": False, **overlay}
                                    result.update(overlay)
                        return self.out(result)
                    with closing(connect()) as db:
                        day, session = completed_archive(db, requested, now)
                        payload = archived_detail(db, day, symbol)
                        candidate = detail_candidate(db, requested.isoformat(), symbol) if context == "catalyst" else None
                        if requested == now.date():
                            pool = read_pool(db, excluded, target=today)
                            pool = radar_seats.extend_pool(db,pool,today,excluded)
                        elif context == "watch":
                            pool = read_pool(db, excluded, source=day)
                        else:
                            pool = None
                        watched = next((stock for stock in (pool or {}).get("stocks", ()) if stock["symbol"] == symbol), None)
                        snapshot = watch_stock_snapshot(db, watched or {"symbol": symbol}, session, excluded)
                    requested_day = requested.isoformat()
                    realtime = (requested_day == today and now.time() >= dt.time(9, 30)
                                and (now.time() < dt.time(15) or day != today or not session))
                    minute_day = requested_day if requested_day <= today else day
                    minute_future = None
                    if realtime or (now.time() >= dt.time(9, 30) or minute_day != today) and (
                            minute_day != day or not payload.get("intraday")):
                        minute_future, = chart_requests(charts, chart_lock, client, (symbol,), minute_day, now)
                    deadline = time.monotonic() + 2.5
                    expects_close = archived_quote(session, symbol)
                    wants_chart = chart_missing(payload, day if expects_close else None)
                    wants_feeds = any(payload.get(key) is None or payload.get("sourceStatus", {}).get(key) == "unavailable"
                                      for key in DETAIL_FEEDS)
                    chart_pending = False
                    if (wants_chart or wants_feeds) and (future := queue_stock_detail(symbol, day)):
                        try:
                            fetched = future.result(timeout=2.2)
                        except TimeoutError:
                            fetched = {}
                        with closing(connect()) as db:
                            payload = archived_detail(db, day, symbol) or payload
                        payload = merge_catalyst_detail(payload, fetched)
                        chart_pending = wants_chart and not future.done()
                    remote = chart_result(minute_future, deadline)
                    with closing(connect()) as db:
                        result = stock_detail_response(db, symbol, day, merge_catalyst_detail(payload, {}, candidate),
                            snapshot, requested=requested.isoformat(), now=now, realtime=realtime, partial=partial if realtime else None,
                            remote=remote, live_upper=live_upper, live_quote=live_quote)
                        result["chartPending"] = chart_pending
                        return self.out(result)
                if route.path == "/seat":
                    key = parse_qs(route.query).get("key", [""])[0]
                    with closing(connect()) as db:
                        result = seat_history(db, key, read_excluded_codes(EXCLUDED_STOCKS))
                    return self.out(result) if result else self.out({"error": "席位记录暂缺"}, status=404)
                return self.out({"error": "未找到页面"}, status=404)
            except (OSError, sqlite3.Error, ValueError, TypeError):
                self.out({"error": "本地数据暂不可用"}, status=503)

        def do_DELETE(self):
            route = urlsplit(self.path)
            if not self.allowed() or self.headers.get("Origin") != "http://" + self.headers.get("Host", ""):
                return self.out({"error": "只接受工作台内操作"}, status=403)
            if route.path not in PRIVATE_LEDGERS:
                return self.out({"error": "未知操作"}, status=404)
            ids = parse_qs(route.query, keep_blank_values=True).get("id", [])
            if len(ids) != 1 or not ids[0].isascii() or not ids[0].isdecimal() or len(ids[0]) > 19:
                return self.out({"error": "请指定一个有效记录编号"}, status=400)
            record_id = int(ids[0])
            if not 0 < record_id <= 2**63-1:
                return self.out({"error": "记录编号超出范围"}, status=400)
            ledger = PRIVATE_LEDGERS[route.path]
            try:
                with closing(connect()) as db:
                    ledger.remove(db, record_id)
                    return self.out(ledger.report(db, dt.datetime.now(SHANGHAI)))
            except sqlite3.Error:
                return self.out({"error": "本地账本暂不可用"}, status=503)

        def do_POST(self):
            nonlocal last_test
            if (not self.allowed() or self.headers.get("Origin") != "http://" + self.headers.get("Host", "")
                    or self.headers.get_content_type() != "application/json"):
                return self.out({"error": "只接受工作台内操作"}, status=403)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                maximum = 20_000 if self.path in ("/custom-clusters", "/catalyst-personal", *PRIVATE_LEDGERS) else 4096
                if self.path == "/manual-theme-notes":
                    maximum = reason_config()["manual_import_max_bytes"]
                if not 0 < length <= maximum:
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
                if self.path == "/hithink-key":
                    action = body.get("action")
                    if action == "clear":
                        payload, status = hithink.forget()
                    elif action == "connect" and type(body.get("remember", True)) is bool:
                        payload, status = hithink.connect(body.get("key"), remember=body.get("remember", True))
                    else:
                        return self.out({"error":"请选择验证、保存或清除授权"}, status=400)
                    return self.out(payload, status=status)
                if self.path == "/reasons-collect":
                    try:
                        job = reason_jobs.start(db_path, body.get("day"), body.get("lookback"), session=hithink)
                    except ValueError as error:
                        return self.out({"error":str(error)}, status=400)
                    return self.out(job, status=202)
                if self.path == "/manual-theme-notes":
                    from market_ladder.feeds.hithink_reasons import contains_key
                    from market_ladder.review.reasons import import_notes
                    cfg = reason_config()
                    if not cfg["allow_manual_import"]:
                        return self.out({"error":"本机已关闭手工备注导入"}, status=403)
                    key = hithink.token()
                    if key and contains_key(body, key):
                        return self.out({"error": "请从备注中移除密钥后重试"}, status=400)
                    with closing(connect()) as db:
                        try:
                            return self.out(import_notes(db, body, cfg))
                        except ValueError as error:
                            return self.out({"error":str(error)}, status=400)
                if self.path in ("/qualification-collect", "/qualification-confirm"):
                    day = body.get("day")
                    try:
                        if not isinstance(day, str) or dt.date.fromisoformat(day).isoformat() != day:
                            raise ValueError
                    except ValueError:
                        return self.out({"error": "请使用 YYYY-MM-DD 交易日"}, status=400)
                    if self.path == "/qualification-collect":
                        try:
                            job = qualification_jobs.start(db_path, day)
                            return self.out(job, status=202)
                        except ValueError as error:
                            return self.out({"error": str(error)}, status=409)
                    from market_ladder.feeds.qualification_obs import confirm_level
                    from market_ladder.review.qualification import report as qualification_report
                    with closing(connect()) as db:
                        db.execute("PRAGMA query_only=ON")
                        db.execute("BEGIN")
                        try:
                            confirm_level(db, day, body.get("key"), body.get("action"), body.get("level"))
                        except ValueError as error:
                            return self.out({"error": str(error)}, status=400)
                        result = qualification_report(db, day)
                    result["canCollect"] = qualification_jobs.can_collect(day)
                    return self.out(result)
                if self.path in PRIVATE_LEDGERS:
                    now = dt.datetime.now(SHANGHAI)
                    ledger = PRIVATE_LEDGERS[self.path]
                    with closing(connect()) as db:
                        try:
                            ledger.save(db, body, now)
                            return self.out(ledger.report(db, now))
                        except ValueError as error:
                            return self.out({"error": str(error)}, status=400)
                if self.path == "/holdings":
                    with closing(connect()) as db:
                        try:
                            now = dt.datetime.now(SHANGHAI)
                            holdings.change(db,body,now)
                            return self.out({"stocks":holdings.rows(db,now.date().isoformat()),"limit":holdings.LIMIT})
                        except ValueError as error:
                            return self.out({"error":str(error)},status=400)
                if self.path == "/maintain":
                    now = dt.datetime.now(SHANGHAI)
                    if now.time() < dt.time(15):
                        return self.out({"error":"北京时间 15:00 后可执行盘后维护"}, status=409)
                    try:
                        with database_lock(db_path, "maintain"), closing(connect()) as db:
                            counts = maintain(db, now=now, scheduled_day=now.date().isoformat())
                    except BlockingIOError:
                        return self.out({"error":"维护正在进行"}, status=409)
                    return self.out({"counts":counts, "storage":file_sizes(db_path)})
                if self.path in ("/excluded-stocks","/custom-clusters"):
                    with closing(connect()) as db:
                        try:
                            if self.path == "/excluded-stocks":
                                return self.out(excluded_stocks(db, db_path, EXCLUDED_STOCKS, body))
                            return self.out(custom_clusters(db, db_path, read_excluded_codes(EXCLUDED_STOCKS), body))
                        except ValueError as error:
                            return self.out({"error":str(error)}, status=400)
                if self.path == "/refresh":
                    payload, status = refresh.start()
                    return self.out(payload, status=status)
                if self.path in ("/attention-manual","/cluster-watch"):
                    from market_ladder.review.attention import manual_entry
                    from market_ladder.watch.adjustments import add_cluster_watch
                    with closing(connect()) as db:
                        try:
                            if self.path == "/attention-manual":
                                return self.out(manual_entry(db,body))
                            return self.out(add_cluster_watch(db,read_excluded_codes(EXCLUDED_STOCKS),
                                            body.get("day"),body.get("cluster"),body.get("code")))
                        except ValueError as error:
                            return self.out({"error":str(error)},status=400)
                if self.path == "/limit-seat":
                    now = dt.datetime.now(SHANGHAI)
                    if body.get("day")!=now.date().isoformat() or not dt.time(9,25)<=now.time()<dt.time(15):
                        return self.out({"error":"临时席位仅在当日竞价及交易时段开放"},status=400)
                    with closing(connect()) as db:
                        try:
                            result = radar_seats.adjust(db,body["day"],body.get("symbol"),body.get("action"),
                                                        read_excluded_codes(EXCLUDED_STOCKS),group_key=body.get("cluster"))
                        except ValueError as error:
                            return self.out({"error":str(error)},status=400)
                    return self.out(result)
                if self.path == "/catalyst-scan":
                    try:
                        with closing(connect()) as db:
                            payload, status = catalyst_manual.start(db, db_path, dt.datetime.now(SHANGHAI), ifind_token=ifind.token())
                    except sqlite3.Error:
                        return self.out({"error": "扫描状态暂不可用，请稍后重试"}, status=503)
                    return self.out(payload, status=status)
                if self.path == "/deepseek-connect":
                    return self.out(personal.connect(body.get("token"), remember=body.get("remember", False)))
                if self.path == "/deepseek-forget":
                    return self.out(personal.forget())
                if self.path == "/catalyst-personal":
                    return self.out(personal.start(body.get("text")),status=202)
                if self.path == "/catalyst-personal-confirm":
                    with closing(connect()) as db:
                        return self.out(personal.confirm(db,body.get("id"),body.get("selected"),intent=body.get("intent")))
                if self.path == "/catalyst-personal-action":
                    with closing(connect()) as db:
                        return self.out(personal.action(db,body.get("id"),body.get("entry"),body.get("action")))
                if self.path == "/ifind-session":
                    payload, status = ifind.connect(body.get("token"), body.get("remember", False))
                    return self.out(payload, status=status)
                if self.path == "/ifind-forget":
                    payload, status = ifind.forget()
                    return self.out(payload, status=status)
                if self.path == "/watch-adjustment":
                    target, code, action = (body.get(key) for key in ("day", "code", "action"))
                    if not all(isinstance(value, str) for value in (target, code, action)):
                        return self.out({"error": "缺少观察池日期、股票代码或操作"}, status=400)
                    try:
                        target = dt.date.fromisoformat(target).isoformat()
                        code = code.strip()
                        excluded = read_excluded_codes(EXCLUDED_STOCKS)
                        live_quote, role, reason, source_day = None, MANUAL_ROLE, "", None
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
                                if current:
                                    source_day = current["sourceDate"]
                                else:
                                    source_day, = db.execute("SELECT max(day) FROM session WHERE day<?",(target,)).fetchone()
                                if not source_day:
                                    raise ValueError("暂无可用的已完成交易日行情")
                                role = CATALYST_ROLE
                                event = next(iter(candidate.get("events",())),{})
                                reason = str((event.get("proof") or {}).get("note") or event.get("title") or "当日盘前催化")[:200]
                                source = catalyst_archive(db, source_day)
                                quote = (source.get("observationQuotes") or {}).get(symbol) or (source.get("marketQuotes") or {}).get(symbol,{})
                                if not any(stock["symbol"] == symbol for stock in (current or {}).get("stocks",())) and not watch_prices(source,symbol,quote):
                                    try:
                                        live_quote = auction_quotes([symbol]).get(symbol)
                                    except SourceError:
                                        raise ValueError("当日实时行情暂缺，请稍后再试") from None
                            pool = adjust_watch_pool(db, excluded, target, code, action, live_quote=live_quote, role=role, reason=reason, source_day=source_day)
                            if action == "add":
                                source_day = pool["sourceDate"]
                                added = next((row for row in pool["stocks"] if row["code"] == code), None)
                                if added and added.get("primaryRole") == MANUAL_ROLE:
                                    details = archived_detail(db, source_day, added["symbol"])
                                    if chart_missing(details, source_day) or any(details.get(key) is None for key in DETAIL_FEEDS):
                                        queue_stock_detail(added["symbol"], source_day)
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
            except DeepSeekError as error:
                self.out({"error":str(error)},status=error.status)
            except sqlite3.Error:
                self.out({"error":"本地记录暂不可用，请稍后再试"},status=503)
            except (ValueError, TypeError, OSError, requests.RequestException):
                self.out({"error": "保存或发送失败，请检查本地设置和网络"}, status=400)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    close_transport = server.server_close
    def close_server():
        stop_schedule.set()
        close_transport()
    server.server_close = close_server
    Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True).start()
    server.chart_executor = client
    server.details_executor = details_worker
    server.demand_executor = demand_worker
    server.stop_schedule = stop_schedule
    def verify_ifind():
        with closing(connect()) as db:
            ifind.verify_restored(db)

    Thread(target=verify_ifind, name="ifind-auth", daemon=True).start()
    if auto_refresh:
        from market_ladder.limit.runner import supervise as supervise_radar
        server.radar_supervisor = Thread(target=supervise_radar,args=(db_path,stop_schedule),name="radar-supervisor",daemon=True)
        server.radar_supervisor.start()
        server.close_scheduler = Thread(target=refresh.schedule, name="close-schedule", daemon=True)
        server.close_scheduler.start()
    if auto_catalyst:
        server.catalyst_scheduler = Thread(target=catalyst_schedule.serve, name="catalyst-schedule",
                                           args=(db_path, stop_schedule, lambda: read_excluded_codes(EXCLUDED_STOCKS), ifind.token),
                                           daemon=True)
        server.catalyst_scheduler.start()
    return server
