"""Serialized Fuyao collection, independent of the archive process and its database writes."""
import argparse
from contextlib import ExitStack, closing
import datetime as dt
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from threading import Thread

from market_ladder.core.db import open_database
from market_ladder.core.keychain import hithink_keychain
from market_ladder.core.locks import database_lock
from market_ladder.core.settings import replace_text
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.hithink_reasons import Fuyao, SOURCE, MESSAGES, SourceError, symbol
from market_ladder.paths import DATABASE, ROOT
from market_ladder.review.reason_config import load_config
from market_ladder.workbench.hithink_session import HithinkSession

LOCK = "reasons-collect"
LOG = logging.getLogger(__name__)


def _file(path):
    return Path(path).parent / "research" / "reason-collection.json"


def _read(path):
    try:
        return json.loads(_file(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {"state": "idle"}


def _save(path, job):
    replace_text(_file(path), json.dumps(job, ensure_ascii=False, allow_nan=False))


def status(path):
    job = _read(path)
    if job.get("state") == "running":
        try:
            with database_lock(Path(path), LOCK):
                job = _read(path)
                if job.get("state") == "running":
                    return {**job, "state": "interrupted", "message": "上次补采中断，可重新采集"}
        except BlockingIOError:
            pass
    return job


def trading_days(db, day, lookback):
    if type(lookback) is not int or lookback <= 0:
        raise ValueError("回溯天数须为正整数")
    if day is not None:
        try:
            day = dt.date.fromisoformat(str(day)).isoformat()
        except ValueError:
            raise ValueError("归档日期请使用 YYYY-MM-DD 格式") from None
        if not db.execute("SELECT 1 FROM session WHERE day=?", (day,)).fetchone():
            raise ValueError("所选交易日尚未归档")
    rows = db.execute("SELECT day FROM session WHERE (? IS NULL OR day<=?) ORDER BY day DESC LIMIT ?",
                      (day, day, min(lookback, sys.maxsize))).fetchall()
    if not rows:
        raise ValueError("尚无可补采的归档交易日")
    return [row[0] for row in rows]


def _symbols(db, day):
    rows = db.execute("""SELECT json_extract(value,'$.symbol'), json_extract(value,'$.code')
        FROM session, json_each(session.payload,'$.stocks') WHERE session.day=?""", (day,))
    return {key for sym, code in rows if (key := symbol(sym or code))}


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def persist(db, day, wanted, pool, analyses, stats, warnings, captured):
    """Upsert positive evidence only. A failed retry cannot erase prior non-null evidence."""
    warnings = list(dict.fromkeys(warnings))
    prior = db.execute("SELECT status,stats_json FROM limit_reason_meta WHERE day=? AND source=?", (day,SOURCE)).fetchone()
    prior_stats = json.loads(prior[1] or "{}") if prior else {}
    extras = prior_stats.get("poolDetails", {})
    for code in sorted(pool.keys() | analyses.keys()):
        row, news = pool.get(code, {}), analyses.get(code, {})
        old = db.execute("""SELECT raw_reason,reason_tags,reason_summary,keywords,continue_day_text,length(t.body)
            FROM limit_reason_day d LEFT JOIN limit_reason_text t USING(day,symbol,source)
            WHERE d.day=? AND d.symbol=? AND d.source=?""", (day,code,SOURCE)).fetchone()
        raw = row.get("raw") or (old and old[0])
        tags = row.get("tags") or (json.loads(old[1]) if old else [])
        body = news.get("fullText")
        if isinstance(body, str) and body.strip() and (not old or len(body) >= (old[5] or 0)):
            db.execute("""INSERT INTO limit_reason_text(day,symbol,source,body) VALUES(?,?,?,?)
                ON CONFLICT(day,symbol,source) DO UPDATE SET body=excluded.body
                WHERE excluded.body != limit_reason_text.body AND length(excluded.body)>=length(limit_reason_text.body)""",
                (day, code, SOURCE, body))
        elif old and old[5]:
            # A truncated retry must not replace the excerpt or keywords for the retained article.
            news = {}
        summary = news.get("summary") or (old and old[2])
        keywords = news.get("keywords") or (json.loads(old[3]) if old else [])
        cont = row.get("continue") or (old and old[4])
        if row.get("extra"):
            extras[code] = {**extras.get(code, {}), **row["extra"]}
        db.execute("""INSERT INTO limit_reason_day(day,symbol,source,raw_reason,reason_tags,reason_summary,
            keywords,continue_day_text,captured_at) VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(day,symbol,source) DO UPDATE SET raw_reason=excluded.raw_reason,
            reason_tags=excluded.reason_tags,reason_summary=excluded.reason_summary,keywords=excluded.keywords,
            continue_day_text=excluded.continue_day_text,captured_at=excluded.captured_at""",
            (day,code,SOURCE,raw,_json(tags),summary,_json(keywords),cont,captured))
    known = db.execute("SELECT symbol FROM limit_reason_day WHERE day=? AND source=? AND raw_reason IS NOT NULL",
                       (day,SOURCE)).fetchall()
    covered = len(wanted.intersection(row[0] for row in known))
    has_batch = bool(pool or analyses or stats)
    state = "ok" if not warnings and covered == len(wanted) else "partial"
    if not has_batch and warnings:
        state = warnings[0]
    # Keep timestamps and stats intact when a later attempt supplied no usable evidence.
    if has_batch or not prior or prior[0] not in ("ok", "partial"):
        merged = dict(prior_stats)
        # Null/empty cells on a transient partial response do not replace known figures.
        merged.update((k,v) for k,v in stats.items() if v is not None and v != [])
        if extras:
            merged["poolDetails"] = extras
        db.execute("""INSERT INTO limit_reason_meta(day,source,status,total,covered,stats_json,warnings_json,captured_at)
              VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(day,source) DO UPDATE SET status=excluded.status,total=excluded.total,
              covered=excluded.covered,stats_json=excluded.stats_json,warnings_json=excluded.warnings_json,
              captured_at=excluded.captured_at""", (day,SOURCE,state,len(wanted),covered,_json(merged),_json(warnings),captured))
    return {"day": day, "status": state, "total": len(wanted), "covered": covered, "warnings": warnings}


def collect(db, days, key, cfg, *, now, api=None):
    api = api or Fuyao(key, cfg)
    wanted = {day: _symbols(db, day) for day in days}
    pools, statistics, warnings = {}, {}, {}
    for day in days:
        if not key:
            pools[day], statistics[day], warnings[day] = {}, {}, ["missing_key"]
            continue
        pools[day], warnings[day] = api.pool(day)
        try:
            statistics[day] = api.stats(day)
        except SourceError as exc:
            statistics[day] = {}
            warnings[day].append(exc.state)
    # Preserve the full official pool. Coverage still uses the locally confirmed archive.
    scope = {d: wanted[d] | pools[d].keys() for d in days}
    news, failures = api.analyses(days, now.date().isoformat(), scope) if key else (
        {d: {} for d in days}, {d: [] for d in days})
    results = []
    for day in days:
        with db:
            results.append(persist(db, day, wanted[day], pools[day], news[day], statistics[day],
                                   warnings[day] + failures[day], now.isoformat(timespec="seconds")))
    return results


def _worker(path, days, cfg, session, job, guard):
    with guard:
        try:
            with closing(open_database(path)) as db:
                stamp = dt.datetime.now(SHANGHAI)
                key = session.token()
                api = Fuyao(key, cfg)
                rows = collect(db, days, key, cfg, now=stamp, api=api)
                states = {r["status"] for r in rows}
                result = states.pop() if len(states) == 1 else "partial"
                job.update(state="done", result=result, days=rows, message=MESSAGES[result])
                if any("rate_limited" in r["warnings"] for r in rows):
                    wait = max(cfg["cooldown_seconds"], api.cooldown - time.monotonic())
                    job["retryAt"] = (dt.datetime.now(SHANGHAI) + dt.timedelta(seconds=wait)).isoformat()
        except Exception as exc:
            LOG.warning("扶摇补采未完成（%s）", type(exc).__name__)
            job.update(state="error", result="unavailable", message="采集未完成，请检查本地归档后重试")
        _save(path, job)
    return job


def start(path, day=None, lookback=None, *, background=True, session=None, automatic=False):
    path = Path(path)
    cfg = load_config()
    if lookback is None:
        lookback = 1 if automatic else cfg["lookback_trading_days"]
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as reader:
        days = trading_days(reader,day,lookback)
        edition = reader.execute("SELECT json_extract(payload,'$.provisional') FROM session WHERE day=?", (days[0],)).fetchone()[0]
        signature = hashlib.sha256(_json([edition, sorted(_symbols(reader, days[0]))]).encode()).hexdigest()
    session = session or HithinkSession(hithink_keychain())
    with ExitStack() as stack:
        try:
            stack.enter_context(database_lock(path, LOCK))
        except BlockingIOError:
            return {"state": "running", "message": "已有扶摇补采正在执行"}
        old = _read(path)
        now = dt.datetime.now(SHANGHAI)
        if old.get("retryAt") and old["retryAt"] > now.isoformat():
            return {"state":"cooldown", "result":"rate_limited", "message": MESSAGES["rate_limited"],"retryAt":old["retryAt"]}
        if (automatic and old.get("day") == days[0] and old.get("state") == "done" and old.get("result") == "ok"
                and old.get("archiveVersion") == signature):
            return old
        job = {"state":"running", "day":days[0], "requestedDays":len(days), "archiveVersion":signature, "startedAt":now.isoformat(timespec="seconds"),
               "message":"正在采集扶摇涨停原因与盘面统计"}
        _save(path, job)
        guard = stack.pop_all()
        if not background:
            return _worker(path,days,cfg,session,job,guard)
        try:
            Thread(target=_worker,args=(path,days,cfg,session,dict(job),guard),daemon=True,name=LOCK).start()
        except BaseException:
            guard.close()
            raise
        return job


def after_archive(path, day):
    try:
        path = Path(path)
        target = path.parent / "logs" / "reason-collection.log"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as log:
            subprocess.Popen([sys.executable, "-m", "market_ladder", "reasons-collect", "--db", str(path.resolve()),
                "--day", str(day), "--automatic"], cwd=ROOT, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    except Exception as exc:
        LOG.warning("归档已完成，涨停原因任务未启动（%s）",type(exc).__name__)


def main(argv):
    parser = argparse.ArgumentParser(description="按已归档交易日采集扶摇官方涨停原因")
    parser.add_argument("--day", type=dt.date.fromisoformat)
    parser.add_argument("--lookback", type=int)
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--automatic", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        job = start(args.db,args.day,args.lookback,background=False,automatic=args.automatic)
    except (sqlite3.Error, OSError, ValueError):
        parser.exit(1,"未能启动扶摇采集，请核对归档日期与数据库。\n")
    if not args.automatic:
        print(_json(job))
    if job["state"] == "error":
        raise SystemExit(1)
