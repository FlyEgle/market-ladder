"""Workbench and monitoring command execution."""

import argparse
import datetime as dt
import json
import logging
import signal
import threading
import webbrowser
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path

from market_ladder.core.locks import database_lock
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.paths import DATABASE
from market_ladder.sprite.preparation import prepare, prepare_missing
from market_ladder.sprite.replay import replay
from market_ladder.sprite.runner import current_view, load_pool, start_monitor, supervise
from market_ladder.sprite.store import open_store
from market_ladder.sprite.group_delivery import linked_group
from market_ladder.workbench.events import LiveView
from market_ladder.workbench.server import make_server
from market_ladder.workbench.archive_logs import file_log

LOG = logging.getLogger("sprite")


def main(argv):
    parser = argparse.ArgumentParser(prog="market_ladder", description=__doc__)
    parser.add_argument("command", choices=("prepare", "run", "serve", "replay", "cards"))
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--day", type=dt.date.fromisoformat)
    parser.add_argument("--tdx", help="优先测速的通达信 IP:7709")
    parser.add_argument("--source", default="auto", choices=("auto", "tencent"))
    parser.add_argument("--missing-only", action="store_true", help="仅补齐观察池缺少的盘前分钟基准")
    parser.add_argument("--five", action="store_true", help="同时采集回放用的 BaoStock 5 分钟 K 线")
    parser.add_argument("--replay-history", action="store_true", help="扩大通达信翻页范围以覆盖 1 分钟回放")
    parser.add_argument("--seconds", type=int, help="分钟行情联调的运行时长（秒）")
    parser.add_argument("--port", default=8766, type=int, help="本机监控页端口，0 表示禁用")
    parser.add_argument("--open", action="store_true", help="启动后打开工作台")
    parser.add_argument("--send", action="store_true", help="读取本地配置并实际发送飞书卡片")
    parser.add_argument("--catalyst-shadow", action="store_true", help="serve 模式仅运行盘前影子池和本地页面")
    parser.add_argument("--output", type=Path, help="保存实测、回放或卡片结果")
    args = parser.parse_args(argv)
    if args.missing_only and args.command != "prepare":
        parser.error("--missing-only 仅适用于 prepare")
    pinned_day = args.day
    args.day = pinned_day or dt.datetime.now(SHANGHAI).date()
    if args.catalyst_shadow and (args.command != "serve" or not args.port or pinned_day is not None or args.seconds):
        parser.error("--catalyst-shadow 需要未固定日期的 serve 模式及本地端口")
    if args.send and args.command != "run":
        parser.error("--send 只用于 run")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logfile = args.db.parent / "logs" / f"workbench-{args.port}.log"
    with file_log(logfile, root=True) if args.command == "run" else nullcontext(), closing(open_store(args.db)) as db:
        pool = None
        if args.command in ("run", "serve") and args.port and not args.seconds:
            try:
                pool = load_pool(db, args.day)
            except RuntimeError:
                pass
        else:
            pool = load_pool(db, args.day, with_holdings=args.command != "replay")
        if args.command == "prepare":
            symbols = [row["symbol"] for row in pool["stocks"]]
            with database_lock(args.db, "minute-history", blocking=True):
                if args.missing_only:
                    if not prepare_missing(db, args, symbols, source_day=pool["sourceDate"]):
                        raise RuntimeError("部分盘前分钟基准仍待补齐")
                else:
                    prepare(db, args, symbols)
        elif args.command == "replay":
            replay(db, args, pool)
        elif args.command == "cards":
            result = [{"state": state, "card": json.loads(raw)} for state, raw in db.execute(
                "SELECT state,payload FROM sprite_cards WHERE day=? ORDER BY stamp", (args.day.isoformat(),))]
            data = json.dumps(result, ensure_ascii=False, indent=2)
            if args.output:
                args.output.write_text(data, encoding="utf-8")
            else:
                print(data)
        else:
            launch_lock = "catalyst-view" if args.catalyst_shadow else "sprite"
            with terminate_as_interrupt(), monitor_lock(args.db, launch_lock), linked_group(args.db, enabled=args.command == "run"):
                today = dt.datetime.now(SHANGHAI)
                can_run = (args.command == "run" and pool is not None and today.date() == args.day
                           and today.time() < dt.time(15, 5))
                phase = "正在准备行情" if can_run else "离线回看" if pool else "等待今日观察池"
                view = LiveView([current_view(db, pool, args.day.isoformat(), phase)])
                server = make_server(args.port, view, args.db, auto_refresh=args.command == "run",
                                     auto_catalyst=(args.command == "run" and pinned_day is None) or args.catalyst_shadow) if args.port else None
                if server:
                    url = f"http://127.0.0.1:{args.port}/"
                    LOG.info("统一工作台 %s", url)
                    if args.open:
                        webbrowser.open(url + ("#sprite" if can_run else ""))
                try:
                    if server and not args.seconds:
                        supervise(db, args, view, pinned_day)
                    elif can_run:
                        start_monitor(db, args, pool, view)
                    elif args.command == "run":
                        raise RuntimeError("盘中模式使用北京时间当天的池，请在 15:05 前启动")
                except KeyboardInterrupt:
                    LOG.info("工作台已停止")
                finally:
                    if server:
                        server.stop_schedule.set()
                        server.shutdown()
                        server.server_close()
                        for name in ("catalyst_scheduler", "radar_supervisor", "close_scheduler"):
                            task = getattr(server, name, None)
                            if task is not None:
                                task.join(timeout=7)
                        server.chart_executor.shutdown(wait=False, cancel_futures=True)
                        server.details_executor.shutdown(wait=False, cancel_futures=True)
                        server.demand_executor.shutdown(wait=False, cancel_futures=True)


@contextmanager
def monitor_lock(path, purpose):
    with ExitStack() as stack:
        try:
            stack.enter_context(database_lock(path, purpose))
        except BlockingIOError:
            raise RuntimeError("短线精灵已在运行") from None
        yield

@contextmanager
def terminate_as_interrupt():
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def interrupt(_signum, _frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)
