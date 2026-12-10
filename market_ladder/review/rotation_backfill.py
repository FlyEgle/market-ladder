"""Restore matrix history from dated archives, without replaying trading or notifications."""
import json
import logging
from itertools import chain

from market_ladder.core.retention import decode_archive
from market_ladder.feeds.market import bao_connection
from market_ladder.review.rotation import advance_matrix, rotation, write_rotation_rows
from market_ladder.review.rotation_history import FILL_QUOTES, quote_rows, recent_dates

LOG = logging.getLogger("dashboard")


def dated_quotes(session, provider):
    quotes = dict(session.get("marketQuotes") or {})
    day = session["date"]
    expected = session.get("marketExpected")
    if expected and len(quotes) >= expected:
        return quotes
    path = provider / f"rotation-close-{day}.json"
    if path.is_file():
        supplement = json.loads(path.read_text(encoding="utf-8"))
        if supplement["day"] != day or not supplement.get("source"):
            raise ValueError(f"{day} 历史收盘补充快照日期或来源无效")
        extra = supplement["quotes"]
        for _, symbol, *_ in quote_rows(day, extra):
            if extra[symbol].get("name"):
                quotes.setdefault(symbol, extra[symbol])
    return quotes


def backfill(db, provider, excluded=(), *, through=None, connect=bao_connection):
    records = db.execute("""SELECT day,payload FROM session WHERE (? IS NULL OR day<=?)
                            ORDER BY day DESC LIMIT 15""", (through, through)).fetchall()
    # The cutoff limits restoration of missing archives. Existing downstream snapshots
    # still depend on those dates, including when retrying an interrupted historical run.
    later = db.execute("""SELECT day,payload FROM session WHERE day>?
                          AND json_array_length(payload,'$.clusterRotation.clusters')>0 ORDER BY day""",
                       (through,)) if through else ()
    changed = []
    bs = None
    try:
        for day, payload in chain(reversed(records), later):
            session = json.loads(payload)
            result = session.get("clusterRotation")
            restored = not (result and result.get("clusters"))
            if restored:
                quotes = dated_quotes(decode_archive(db, payload) if session.get("quotesCompacted") else session, provider)
                expected = session.get("marketExpected")
                if not session.get("membership") or not expected or len(quotes) < expected * .95:
                    LOG.warning("%s 缺少当日板块成分或全市场收盘覆盖，跳过轮动回算", day)
                    continue
                replay = dict(session, marketQuotes=quotes, issues=[])
                if bs is None:
                    bs = connect()
                LOG.info("%s 正在根据当日成分和收盘数据回算轮动", day)
                result = rotation(db, replay, bs, excluded, publish=False, historical=True)
                if any(issue["label"] == "核心股历史日线部分待补" for issue in replay["issues"]):
                    raise RuntimeError(f"{day} 历史日线源暂缺，已缓存成功日线，可重试 rotation-backfill")
                if not result["clusters"]:
                    continue
                result["origin"] = "archive-replay"
            else:
                # Keep the daily basket and measurements, and replay the dependent state
                # against earlier trading sessions, including on retry after a partial run.
                result["dates"] = sorted(set(result["dates"]) | set(recent_dates(db, day)) | {day})[-15:]
                advance_matrix(db, result)
                if result == json.loads(payload)["clusterRotation"]:
                    count, = db.execute("SELECT (SELECT COUNT(*) FROM rotation_day WHERE day=?1) + (SELECT COUNT(*) FROM curated_rotation_day WHERE day=?1)", (day,)).fetchone()
                    if count == len(result["clusters"]):
                        continue
            with db:
                if restored:
                    db.executemany(FILL_QUOTES,quote_rows(day,quotes,session.get("observationQuotes")))
                write_rotation_rows(db, day, result)
                encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                db.execute("UPDATE session SET payload=json_set(payload,'$.clusterRotation',json(?)) WHERE day=?",
                           (encoded, day))
            changed.append(day)
            LOG.info("%s 轮动矩阵已更新，%d 个板块", day, len(result["clusters"]))
    finally:
        if bs is not None:
            bs.logout()
    return changed
