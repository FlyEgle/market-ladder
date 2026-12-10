"""Dated, public review of confirmed ceilings, failed seals and floor recoveries."""

import datetime as dt
import json
import math
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

from market_ladder.core.time_utils import SHANGHAI
from market_ladder.core.fast_json import loads_json
from market_ladder.limit import floor
from market_ladder.review.sectors import allow_concept

FLOOR_KINDS = {floor.LOCKED, floor.SHRINK, floor.OPEN, floor.STRONG, floor.RELOCK, floor.CLOSE_OPEN,
               floor.CLOSE_DOWN, floor.CLOSE_QUIET}
BREAK_KINDS = {"开板", "回封", "炸板收盘"}
SEAL_KINDS = {"触板", "封板", "封板收盘", "竞价一字"}
SIGNALS = {"承接确认": ("主线强化", "strong"), "潜伏异动": ("轮动切换", "watch"),
           "退潮": ("分歧退潮", "weak")}


def _clock(value):
    if isinstance(value, (int, float)) and math.isfinite(value):
        try:
            return dt.datetime.fromtimestamp(value, SHANGHAI).strftime("%H:%M:%S")
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, str):
        try:
            return dt.time.fromisoformat(value).strftime("%H:%M:%S")
        except ValueError:
            pass
    return None


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def evidence_file(db):
    filename = db.execute("PRAGMA database_list").fetchone()[2]
    return Path(filename).parent / "qualification" / "observations.json" if filename else None


@lru_cache(maxsize=2)
def _public_evidence(path, version):
    del version  # The file signature versions the cache.
    try:
        data = json.loads(path.read_bytes())
        return {"days": data["days"]} if isinstance(data.get("days"), dict) else {}
    except (OSError, ValueError, AttributeError, KeyError):
        return {}


def evidence_for(db):
    path = evidence_file(db)
    try:
        stat = path.stat() if path else None
    except OSError:
        return {}
    return _public_evidence(path, (stat.st_ino, stat.st_size, stat.st_mtime_ns)) if stat else {}


def _flow(day, evidence, cfg):
    observation = evidence.get("days", {}).get(day, {})
    families = observation.get("families", {}) if observation.get("observationKind") == "LIVE_OBSERVATION" else {}
    rows = [{"name": name.removeprefix("raw:"), "net": value["net"], "rank": value.get("rank"),
             "changePct": value.get("changePct")} for name, value in (families or {}).items()
            if isinstance(value, dict) and _number(value.get("net")) is not None]
    rows.sort(key=lambda row: (-row["net"], row["name"]))
    count = cfg["board_flow_leaders"]
    return {"inflows": [r for r in rows if r["net"] > 0][:count],
            "outflows": [r for r in reversed(rows) if r["net"] < 0][:count],
            "coverage": len(rows), "missing": not rows,
            "source": (observation.get("providerSources") or {}).get("families") if rows else None}


def _frame(db, day, session):
    fields = ("broken", "stocks", "floors", "sectors", "metrics", "ready")
    columns = ",".join("json_extract(payload,'$."+f+"')" for f in fields)
    row = db.execute(f"SELECT {columns} FROM limit_radar_day WHERE day=?", (day,)).fetchone()
    frame = dict(session.get("limitRadar") or {})
    if row:
        for key, raw in zip(fields, row):
            if raw is not None:
                frame[key] = loads_json(raw) if isinstance(raw, (bytes, str)) else raw
    return frame


def _stock(row, by_symbol, transitions):
    symbol = row["symbol"]
    events = transitions.get(symbol, {})
    result = {k: row.get(k) for k in ("name", "close", "upper", "change", "state", "streak", "openTimes")}
    result.update(symbol=symbol, code=symbol[2:], name=row.get("name") or symbol[2:],
                  firstSeal=_clock(row.get("firstSeal") or row.get("first_seal") or events.get("封板")),
                  openTime=events.get("开板"), resealTime=events.get("回封") or
                  (_clock(row.get("last_seal")) if (row.get("openTimes") or 0) > 0 and row.get("state") in ("封板", "回封", "封板收盘") else None),
                  tags=by_symbol.get(symbol, {}).get("tags", []), sectors=row.get("concepts") or [],
                  unsealTime=_clock(row.get("unseal_time")), unsealAmount=row.get("unseal_amount"),
                  rebound=row.get("rebound"), failed=row.get("failed"))
    return result


def _resonances(sectors, blocked, cfg):
    """First observable resonance per sector, timestamped at the confirming member."""
    nodes = []
    threshold = cfg["resonance_min_stocks"]
    span = dt.timedelta(minutes=cfg["resonance_window_minutes"]).total_seconds()
    for sector in sectors:
        name = sector.get("name")
        if not name or not allow_concept(name):
            continue
        seen = set()
        members = []
        timed = [r for r in sector.get("members", []) if _number(r.get("time")) is not None]
        for m in sorted(timed, key=lambda r: r["time"]):
            stamp, symbol = _number(m.get("time")), m.get("symbol")
            if not symbol or symbol[2:] in blocked or symbol in seen or stamp is None:
                continue
            seen.add(symbol)
            members = [(t,s) for t,s in members if stamp-t <= span]
            members.append((stamp, symbol))
            if len(members) >= threshold:
                nodes.append({"time": _clock(stamp), "kind": "板块首封共振", "dimension": "sector",
                              "name": name, "source": "雷达首封时序", "sectors": [name],
                              "symbols": [s for _,s in members]})
                break
    return nodes


def _stage_rows(db, session, nodes, reasons, blocked, cfg):
    previous = db.execute("""SELECT json_extract(payload,'$.clusterRotation.clusters') FROM session
                             WHERE day < ? ORDER BY day DESC LIMIT 1""", (session["date"],)).fetchone()
    prior = {g.get("key") for g in loads_json(previous[0]) if g.get("state") == "承接确认"} if previous and previous[0] else set()
    by_name = {n["name"]: n for n in nodes}
    stages = []
    for g in (session.get("clusterRotation") or {}).get("clusters", []):
        state = g.get("state")
        reversal = g.get("key") in prior and state in ("观察", "潜伏异动") and not g.get("confirmed")
        signal = SIGNALS.get("退潮" if reversal else state)
        if not signal:
            continue
        name = g["name"]
        row = by_name.get(name)
        symbols = [m["symbol"] for m in g.get("members", []) if m.get("symbol") and m["symbol"][2:] not in blocked]
        basis = ("前一交易日承接确认，本日"+state) if reversal else ("轮动矩阵 · "+state)
        if row:
            basis += " · " + row["time"] + " 首封共振"
        stages.append({"name": name, "label": signal[0], "basis": basis, "tone": signal[1],
                       "symbols": symbols, "tags": [name]})
    tags = {tag for item in reasons.get("bySymbol", {}).values() for tag in item.get("tags", [])}
    groups = [g for g in reasons.get("groups", []) if g.get("codes") and g.get("name") in tags]
    for group in groups[:cfg["board_reason_leaders"]]:
        if group["name"] in {s["name"] for s in stages}:
            continue
        # One day's absolute ranking alone cannot establish a change in market leadership.
        node = by_name.get(group["name"])
        if node:
            stages.append({"name": group["name"], "label": "主线强化", "tone": "strong", "symbols": group["codes"],
                           "tags":[group["name"]], "basis": f'原因榜 {group["count"]} 只 · {node["time"]} 首封共振'})
    return stages


def build(db, session, reasons, excluded_codes, cfg, *, service, evidence):
    day = session["date"]
    stocks = [s for s in session["stocks"] if s["code"] not in excluded_codes]
    sealed = {r["symbol"]: r for r in stocks}
    levels = Counter(r["streak"] for r in stocks if r.get("streak"))
    stats = reasons.get("stats") or {}
    pulse = session.get("pulse") or {}
    radar = _frame(db, day, session)
    covered = bool(radar.get("ready") or radar.get("captured") or radar.get("stocks") or radar.get("broken"))
    by_symbol = reasons.get("bySymbol", {})
    all_rows = {r["symbol"]: r for r in [*radar.get("stocks", []), *radar.get("broken", [])] if r.get("symbol")}
    floors = {r["symbol"]:r for r in radar.get("floors", [])}
    for symbol, payload in db.execute("SELECT symbol,payload FROM intraday_floor WHERE day=?", (day,)):
        if symbol in floors:
            continue
        row = loads_json(payload)
        if row.get("visible"):
            floors[symbol] = dict(row,symbol=symbol)
    all_rows.update(floors)
    transitions = defaultdict(dict)
    events = []
    for symbol, stamp, kind, source, payload in db.execute(
        "SELECT symbol,stamp,kind,source,payload FROM intraday_limit_event WHERE day=? ORDER BY stamp,id", (day,)):
        if symbol[2:] in excluded_codes or kind not in FLOOR_KINDS | BREAK_KINDS | SEAL_KINDS:
            continue
        raw = loads_json(payload)
        at = _clock(stamp)
        if at is None:
            continue
        times = transitions[symbol]
        if kind == "回封":
            times[kind] = at
        else:
            times.setdefault(kind, at)
        row = all_rows.get(symbol, sealed.get(symbol, {}))
        events.append({"symbol":symbol,"name":raw.get("name") or row.get("name") or symbol[2:],"time":at,"kind":kind,
                       "dimension":"floor" if kind in FLOOR_KINDS else "break" if kind in BREAK_KINDS else "seal",
                       "source":source,"sectors":row.get("concepts") or [], "tags":by_symbol.get(symbol, {}).get("tags",[])})
    real = bool(events)
    if not real:
        for r in stocks:
            if at := _clock(r.get("firstSeal")):
                events.append({"symbol":r["symbol"],"name":r["name"],"time":at,"kind":"首封","dimension":"seal",
                               "source":"收盘归档回算","tags":by_symbol.get(r["symbol"],{}).get("tags",[]),
                               "sectors":[g.split(":",1)[-1] for g in r.get("groups",[])]})
    nodes = _resonances(radar.get("sectors", []), excluded_codes, cfg)
    for node in nodes:
        node["tags"] = sorted({tag for s in node["symbols"] for tag in by_symbol.get(s,{}).get("tags",[])})
    events.extend(nodes)
    events.sort(key=lambda e: e["time"])
    broken = [_stock(r,by_symbol,transitions) for r in radar.get("broken",[]) if r["symbol"][2:] not in excluded_codes
              and r["symbol"] not in sealed]
    resealed = []
    for symbol, stock in sealed.items():
        row = {**all_rows.get(symbol,{}),**stock}
        if (row.get("openTimes") or 0)>0 or "回封" in transitions.get(symbol,{}):
            resealed.append(_stock(row,by_symbol,transitions))
    floor_rows = [_stock(r,by_symbol,transitions) for s,r in floors.items() if s[2:] not in excluded_codes]
    stages = _stage_rows(db, session, nodes, reasons, excluded_codes, cfg)
    blow = _number((radar.get("metrics") or {}).get("blowRate"))
    if blow is None:
        blow = _number(pulse.get("blowRate"))
    support = next((s for s in stages if s["tone"]=="strong"), None) or next(iter(stages),None)
    if blow is not None and blow*100 > cfg["board_break_warning_pct"]:
        headline = {"label":"分歧退潮","basis":f"本地炸板率 {blow:.1%}","tone":"weak"}
    elif support:
        headline = {k:support[k] for k in ("label","tone")}
        headline["basis"] = support["name"]+" · "+support["basis"]
    else:
        headline = {"label":"待核","basis":"板块时序与轮动证据暂缺","tone":"neutral"}
    seal = _number(stats.get("seal_rate"))
    ladder = {"total":len(stocks),"highest":max(levels, default=None),
              "levels":[{"level":l,"count":levels[l]} for l in sorted(levels,reverse=True)],
              "sealRate": seal if seal is not None else (1-blow if blow is not None else None),
              "promotionRate": _number(stats.get("promotion_rate")),
              "source":"扶摇官方封板率" if seal is not None else "本地复盘"}
    limit = len(events) if service else cfg["max_timeline_items_offline"]
    return {"day":day,"ladder":ladder,"stats":stats,"broken":broken,"resealed":resealed,"floors":floor_rows,
            "stages":stages,"headline":headline,"flow":_flow(day,evidence,cfg),"timeline":events[:limit],
            "timelineTotal":len(events),"timelineTruncated":limit<len(events),
            "timelineSource":"盘中雷达实录" if real else "由收盘归档回算，无盘中秒级实录",
            "coverage":{"radar":covered,"broken":len(broken) if covered else None,
                        "resealed":len(resealed) if covered or resealed else None,"floors":len(floor_rows) if covered or floor_rows else None}}
