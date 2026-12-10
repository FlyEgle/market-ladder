"""Archive command execution."""

import argparse
import datetime as dt
import json
import logging
import socket
import sqlite3
from contextlib import closing, nullcontext, suppress
from pathlib import Path

import requests

from market_ladder.core.retention import decode_archive
from market_ladder.core.db import open_database
from market_ladder.core.settings import read_excluded_codes
from market_ladder.feeds.market import market_board, risky_name
from market_ladder.paths import DATABASE, EXCLUDED_STOCKS, OFFLINE_PAGE
from market_ladder.limit.store import update_archived_groups
from market_ladder.review.collector import ArchiveBusy, ArchiveDeferred, NonTradingDay, archive_lock, collect, report_refresh
from market_ladder.review.close_inputs import load_quote_folder, preferred_tdx, valid_close_quote
from market_ladder.review.lhb import alias_styles, record_seats, seat_flow_labels, sync_aliases
from market_ladder.review.public import public_seat_board, public_session
from market_ladder.review.sectors import allow_concept
from market_ladder.watch.adjustments import read_pool
from market_ladder.watch.selector import archive_quotes, generate_pool
from market_ladder.workbench.renderer import render

LOG = logging.getLogger("dashboard")


def pool_quotes(session, quote_folder, provider):
    if quote_folder is None:
        return session.get("observationQuotes", {})
    date = session["date"]
    stamp = date.replace("-", "")
    path = provider / f"bao-master-{date}.json"
    if not path.exists():
        raise RuntimeError("还原历史观察池需要同日 BaoStock 股票主档")
    records = json.loads(path.read_text(encoding="utf-8"))
    listed = {row["code"].replace(".", "") for row in records if row["type"] == "1" and row["status"] == "1"
              and row["ipoDate"] and row["ipoDate"] <= date and not row["outDate"]}
    quotes = load_quote_folder(quote_folder)
    return archive_quotes({symbol: row for symbol, row in quotes.items() if symbol in listed and market_board(symbol)
                           and valid_close_quote(row, stamp) and row["lots"] and row["lots"] > 0 and not risky_name(row["name"])})


def main(argv):
    parser = argparse.ArgumentParser(prog="market_ladder", description=__doc__)
    parser.add_argument("command", choices=("refresh", "backfill", "rotation-backfill", "render", "details", "push", "watch", "watch-export", "seats-rebuild"))
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--output", type=Path, default=OFFLINE_PAGE)
    date_options = parser.add_mutually_exclusive_group()
    date_options.add_argument("--day", type=dt.date.fromisoformat)
    date_options.add_argument("--target-day", type=dt.date.fromisoformat, help="按盯盘交易日导出观察池")
    parser.add_argument("--block-file", type=Path)
    parser.add_argument("--tdx", help="指定已验证的通达信地址，例如 IP:7709")
    parser.add_argument("--reference-pool", type=Path, help="同日涨停池已归档的 JSON")
    parser.add_argument("--previous-pool", type=Path, help="补档时用于溢价对比的前一交易日同源涨停池 JSON")
    parser.add_argument("--quote-folder", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--refresh-feeds", action="store_true", help="重新读取当日资讯")
    parser.add_argument("--skip-details", action="store_true", help="跳过个股详情补档")
    parser.add_argument("--db-only", action="store_true", help="个股详情仅写入数据库")
    parser.add_argument("--skip-push", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", type=Path, help="将飞书卡片保存为 JSON 以便预览")
    parser.add_argument("--progress-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--verify-close", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.db_only and args.command != "details":
        parser.error("--db-only 仅用于 details")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    excluded_codes = read_excluded_codes(EXCLUDED_STOCKS)
    args.db.parent.mkdir(parents=True, exist_ok=True)
    writes_archive = args.command in ("refresh", "backfill", "rotation-backfill", "watch", "push", "render", "seats-rebuild")
    try:
        with archive_lock(args.db) if writes_archive else nullcontext():
            detail_job = run_command(args, excluded_codes)
        if detail_job:
            from market_ladder.review.details import extend_details

            public, quotes = detail_job
            try:
                with archive_lock(args.db.with_suffix(".details.sqlite3")), closing(open_database(args.db)) as db:
                    extend_details(db, public, refresh_feeds=args.refresh_feeds, close_quotes=quotes)
                if not args.db_only:
                    with suppress(ArchiveDeferred), archive_lock(args.db), closing(open_database(args.db)) as db:
                        render(db, args.output, excluded_codes)
            except (RuntimeError, OSError, sqlite3.Error, ValueError) as error:
                if args.command == "details":
                    raise
                LOG.warning("个股详情补档失败：%s", type(error).__name__)
    except (ArchiveDeferred, NonTradingDay) as error:
        report_refresh(args, str(error), reason="archive_busy" if isinstance(error, ArchiveBusy) else None)
        raise
    except (ConnectionError, TimeoutError, socket.gaierror, requests.ConnectionError, requests.Timeout, requests.HTTPError) as error:
        if args.command != "refresh":
            raise
        message = f"归档上游连接暂不可用 · {type(error).__name__} · {error}"
        report_refresh(args, message, reason="upstream")
        raise ArchiveDeferred(message) from error
    except RuntimeError as error:
        if args.command != "refresh" or not str(error).startswith(("BaoStock 登录失败", "BaoStock 1000200")):
            raise
        report_refresh(args, str(error), reason="upstream")
        raise ArchiveDeferred(str(error)) from error


def run_command(args, excluded_codes):
    db = open_database(args.db)
    try:
        if args.command in ("refresh", "backfill", "seats-rebuild"):
            sync_aliases(db)
        if args.command == "rotation-backfill":
            from market_ladder.review.rotation_backfill import backfill
            backfill(db, args.db.parent / "provider", excluded_codes,
                     through=args.day.isoformat() if args.day else None)
            render(db, args.output, excluded_codes)
            return
        if args.command == "seats-rebuild":
            styles = alias_styles()
            with db:
                for day, payload in db.execute("SELECT day,payload FROM session ORDER BY day").fetchall():
                    saved = json.loads(payload)
                    seats = saved.get("lhb", {})
                    for entry in seats.values():
                        if entry.get("seatReports"):
                            entry.update(seat_flow_labels(entry["seatReports"], styles))
                    for row in [*saved["stocks"], *saved.get("capacity", [])]:
                        if row["code"] in seats:
                            row["lhb"] = seats[row["code"]]
                    db.execute("UPDATE session SET payload=? WHERE day=?", (json.dumps(saved, ensure_ascii=False), day))
                    old_pool = db.execute("SELECT payload FROM observation_pool WHERE source_day=?", (day,)).fetchone()
                    if old_pool:
                        saved_pool = json.loads(old_pool[0])
                        for row in saved_pool["stocks"]:
                            row["lhb"] = seats.get(row["code"], row.get("lhb"))
                        db.execute("UPDATE observation_pool SET payload=? WHERE source_day=?",
                                   (json.dumps(saved_pool, ensure_ascii=False), day))
                    view = decode_archive(db, json.dumps(saved)) if saved.get("quotesCompacted") else saved
                    record_seats(db, day, public_seat_board(view, excluded_codes))
            render(db, args.output, excluded_codes)
            return
        if args.command == "watch-export":
            pool = read_pool(db, excluded_codes, source=args.day.isoformat() if args.day else None,
                             target=args.target_day.isoformat() if args.target_day else None)
            if pool is None:
                raise RuntimeError("没有该交易日已归档的观察池")
            print(json.dumps(pool, ensure_ascii=False, indent=2))
            return
        if args.command in ("refresh", "backfill"):
            session = collect(args, db, excluded_codes, historical=args.command == "backfill")
        elif args.command in ("details", "push", "watch"):
            if args.day is None:
                record = db.execute("SELECT payload FROM session ORDER BY day DESC LIMIT 1").fetchone()
            else:
                record = db.execute("SELECT payload FROM session WHERE day=?", (args.day.isoformat(),)).fetchone()
            if record is None:
                raise RuntimeError("请先生成对应交易日的涨停归档。")
            session = decode_archive(db, record[0])
        pool = None
        if args.command in ("refresh", "watch"):
            report_refresh(args, "正在生成次日观察池")
            provider = args.db.parent / "provider"
            quotes = pool_quotes(session, args.quote_folder if args.command == "watch" else None, provider)
            if args.command == "watch" and not quotes:
                raise RuntimeError("缺少同日收盘快照。历史归档可通过 --quote-folder 导入")
            try:
                session = dict(session, membership=[group for group in session["membership"]
                               if group["kind"] != "concept" or allow_concept(group["name"])])
                pool = generate_pool(db, session, quotes, provider, excluded_codes,
                                     imported=args.command == "watch" and args.quote_folder is not None,
                                     preferred=preferred_tdx(args.tdx))
            except (RuntimeError, OSError) as error:
                if args.command == "watch":
                    raise
                raise ArchiveDeferred(f"次日观察池生成暂未完成：{error}") from error
            if args.command == "refresh" and session["stocks"] and not pool["stocks"]:
                raise ArchiveDeferred("涨停榜已有数据，次日观察池为空，等待复核")
        if args.command in ("refresh", "backfill", "watch"):
            if args.command == "refresh":
                session["publishComplete"] = True
            with db:
                db.execute("INSERT INTO session VALUES(?,?) ON CONFLICT(day) DO UPDATE SET payload=excluded.payload",
                           (session["date"], json.dumps(session, ensure_ascii=False)))
                if args.command in ("refresh", "backfill"):
                    from market_ladder.review.rotation import publish_rotation
                    publish_rotation(db, session, session.get("clusterRotation"))
                    update_archived_groups(db, session)
                    record_seats(db, session["date"], public_seat_board(session, excluded_codes))
                if pool is not None:
                    db.execute("INSERT INTO observation_pool VALUES(?,?,?) ON CONFLICT(source_day) DO UPDATE SET "
                               "target_day=excluded.target_day,payload=excluded.payload",
                               (pool["sourceDate"], pool["targetDate"], json.dumps(pool, ensure_ascii=False)))
            LOG.info("归档 %s：已核验涨停 %s 只，次日观察池 %s 只", session["date"], len(session["stocks"]),
                     len(pool["stocks"]) if pool is not None else "未更新")
            report_refresh(args, f"已归档 {len(session['stocks'])} 只涨停股，正在发布看板与飞书摘要")
        delivery_error = None
        if args.command in ("refresh", "push") and not args.skip_push:
            from market_ladder.sprite.feishu import publish_digests

            try:
                publish_digests(db, args.db, public_session(session, excluded_codes),
                                read_pool(db, excluded_codes, source=session["date"]), args.dry_run)
            except (RuntimeError, OSError, ValueError) as error:
                if args.command == "push":
                    raise
                delivery_error = error
                LOG.warning("收盘归档已提交，飞书发送待处理：%s", error)
        if args.command != "details":
            render(db, args.output, excluded_codes)
        if args.command in ("refresh", "backfill"):
            from market_ladder.core.time_utils import SHANGHAI
            from market_ladder.review.judgments import settle
            try:
                settle(db, dt.datetime.now(SHANGHAI))
            except Exception as error:
                # A private review must never prevent delivery of a public archive.
                LOG.warning("私人判断结算暂缓，打开账本时将重试（%s）", type(error).__name__)
        if args.command in ("refresh", "backfill"):
            from market_ladder.workbench.qualification_jobs import after_archive
            after_archive(args.db, session["date"])
            try:
                from market_ladder.workbench import reason_jobs
                reason_jobs.after_archive(args.db, session["date"])
            except Exception as error:
                LOG.warning("收盘归档已完成，涨停原因采集暂缓（%s）", type(error).__name__)
        if args.command == "refresh" and not session.get("provisional"):
            from market_ladder.core.retention import schedule
            schedule(db, args.db, session["date"])
        if delivery_error:
            report_refresh(args, f"收盘数据已归档，飞书待处理：{delivery_error}")
            raise delivery_error
        if args.command == "refresh":
            edition = "已发布收盘初版" if session.get("provisional") else "已更新"
            report_refresh(args, f"{edition}，{len(session['stocks'])} 只涨停股及 {len(pool['stocks'])} 只次日观察股")
        if args.command in ("details", "refresh", "watch") and not args.skip_details:
            public = public_session(session, excluded_codes)
            public["observation"] = pool if pool is not None else read_pool(db, excluded_codes, source=session["date"])
            return public, session.get("observationQuotes")
    finally:
        db.close()
