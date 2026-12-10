"""Save verified closing evidence separately from the public archive and account data."""
import datetime as dt
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

from market_ladder.core.locks import database_lock
from market_ladder.core.settings import replace_text
from market_ladder.paths import CONFIG_DIR
from market_ladder.review.curated import load_baskets


def rules_for_collection():
    return json.loads((CONFIG_DIR / "qualification.json").read_text(encoding="utf-8"))


def _clock(now, rules):
    zone = ZoneInfo(rules["sources"]["timezone"])
    if now is None:
        return dt.datetime.now(zone)
    return now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)


def can_collect(day, now=None, *, rules=None):
    rules = rules if rules is not None else rules_for_collection()
    clock = _clock(now, rules)
    return str(day) == clock.date().isoformat() and clock.time() >= dt.time.fromisoformat(rules["sources"]["closeTime"])


def evidence_path(db_path):
    return Path(db_path).parent / "qualification" / "observations.json"


def _load(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("本地观测文件应为 JSON 对象")
    return data


def _write(path, data):
    replace_text(path, json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")))


def _archived_cycle(db, day):
    row = db.execute("SELECT json_extract(payload, '$.pulse.cycle') FROM session WHERE day=?", (day,)).fetchone()
    if row is None:
        raise ValueError("交易日尚未归档，无法登记收盘观测")
    return row[0]


def manual_levels(rules):
    return [stage["label"] for stage in rules["levels"] if "minMembers" in stage]


def effective_confirmation(records, key, day, version, rules):
    labels = {stage["label"] for stage in rules["levels"]}
    relevant = (row for row in records if row.get("key") == key
                and row.get("membersVersion") == version and row.get("ruleVersion") == rules["version"]
                and version <= row.get("day", "") <= day
                and (row.get("action") == "revoke" or row.get("level") in labels))
    last = max(relevant, key=lambda row: (row["day"], row.get("recordedAt", "")), default={})
    return last if last.get("action") != "revoke" else {}


def confirm_level(db, day, key, action, level=None, *, now=None):
    """Effective-dated local decision. A later revocation keeps prior days reproducible."""
    rules = rules_for_collection()
    clock = _clock(now, rules)
    day = dt.date.fromisoformat(str(day)).isoformat()
    if day > clock.date().isoformat():
        raise ValueError("不能确认未来交易日")
    _archived_cycle(db, day)
    if not isinstance(key, str):
        raise ValueError("请选择已生效的精选篮子")
    key = key.removeprefix("curated:")
    entry = load_baskets(day=day, strict=True).get(key)
    if entry is None:
        raise ValueError("所选篮子在该日尚未生效")
    if action not in ("confirm", "revoke"):
        raise ValueError("请选择确认或撤销")
    level = str(level) if action == "confirm" else None
    if action == "confirm" and level not in manual_levels(rules):
        raise ValueError("请选择可人工确认的等级")
    db_path = db.execute("PRAGMA database_list").fetchone()[2]
    if not db_path:
        raise ValueError("人工确认需要本地数据库")
    path = evidence_path(db_path)
    version = entry["members_version"]
    with database_lock(Path(db_path), "qualification-evidence", blocking=True):
        data = _load(path)
        records = data.setdefault("confirmedLevels", [])
        previous = effective_confirmation(records, key, day, version, rules)
        changed = previous.get("level") != level
        if changed:
            # Replacing the same effective-day decision gives deterministic ordering
            # even when two requests reach the service in the same clock tick.
            records[:] = [r for r in records if not (r.get("day") == day and r.get("key") == key
                         and r.get("membersVersion") == version and r.get("ruleVersion") == rules["version"])]
            records.append({"day": day, "key": key, "action": action, "level": level, "recordedAt": clock.isoformat(),
                            "membersVersion": version, "ruleVersion": rules["version"]})
            _write(path, data)
    return {"day": day, "key": "curated:" + key, "level": level, "action": action, "changed": changed}


def summary(day, row, member_target):
    return {"day": day, "source": row.get("source"), "snapshotId": row.get("snapshotId"),
            "families": len(row.get("families", {})), "members": len(row.get("memberNet", {})),
            "memberTarget": member_target, "indices": row.get("indexClose", {}),
            "cycle": row.get("cycle"), "marketDown": row.get("marketDown"),
            "providers": row.get("providerSources", {}), "warnings": row.get("issues", [])}


def collect_day(db_path, day, *, now=None):
    from market_ladder.feeds.qualification_sources import fetch_observations

    day = dt.date.fromisoformat(str(day)).isoformat()
    db_path = Path(db_path)
    rules = rules_for_collection()
    clock = _clock(now, rules)
    if not can_collect(day, clock, rules=rules):
        raise ValueError("仅支持采集当日本地交易日的盘后观测")
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        cycle = _archived_cycle(db, day)
    catalog = load_baskets(day=day, strict=True)
    versions = {k: v["members_version"] for k, v in catalog.items()}
    symbols = sorted({m["symbol"] for entry in catalog.values() for m in entry["members"]
                      if m["role"] in entry["aggregation_roles"]})
    try:
        batch = fetch_observations(day, symbols, rules, now=clock)
    except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
        batch = {"issues": [f"收盘行情来源待核（{type(exc).__name__}）"]}
    down = rules["sources"]["marketDownByCycle"].get(cycle)
    issues = list(batch.get("issues", []))
    if type(down) is not bool:
        down = None
        issues.append("当日归档市场阶段待核")
    path = evidence_path(db_path)
    with database_lock(db_path, "qualification-evidence", blocking=True):
        data = _load(path)
        days = data.setdefault("days", {})
        old = days.get(day, {})
        # Each route is a complete, single-source acquisition. Never union partial
        # member batches or attribute an older batch to new basket memberships.
        same_catalog = old.get("versions") == versions and old.get("observationKind") == "LIVE_OBSERVATION"
        if old and not same_catalog and old.get("observationKind") == "LIVE_OBSERVATION":
            # For a catalog revision, do not relabel old funds or erase a sound
            # observation because a replacement source timed out. Only switch the
            # complete day to the new identities once each retained route is covered.
            relevant = {"memberNet": set(symbols), "indexClose": set(rules["growthIndices"])}
            for field in ("families", "memberNet", "indexClose"):
                old_keys = set(old.get(field, {}))
                required = old_keys & relevant.get(field, old_keys)
                if required - (batch.get(field) or {}).keys():
                    result = summary(day, old, len(symbols))
                    result["warnings"] = [*issues, "成员版本已更新，待替代观测覆盖完整后更新"]
                    return result
        row = dict(old) if same_catalog else {}
        providers = dict(row.get("providerSources", {}))
        stamps = dict(row.get("sourceTimes", {}))
        for key in ("families", "memberNet", "indexClose"):
            incoming = batch.get(key) or {}
            provider = batch.get("providerSources", {}).get(key)
            existing = row.get(key) or {}
            if not provider or not incoming:
                continue
            if existing.keys() - incoming.keys():
                continue
            timing = batch.get("sourceTimes", {}).get(key) or {}
            old_time = stamps.get(key) or {}
            if providers.get(key) == provider and any(old_time.get(end, "") > timing.get(end, "")
                                                     for end in ("first", "last")):
                continue
            if key == "memberNet" and len(existing) == len(incoming) and providers.get(key) != provider:
                order = rules["sources"]["members"]["preferredSources"]
                old_provider = providers.get(key)
                if old_provider in order and (provider not in order or order.index(old_provider) < order.index(provider)):
                    continue
            row[key] = incoming
            providers[key] = provider
            stamps[key] = timing
        if down is not None or "marketDown" not in row:
            row.update(cycle=cycle, marketDown=down)
        persisted = any(row.get(k) for k in ("families", "memberNet", "indexClose")) or row.get("marketDown") is not None
        if persisted:
            row.update(versions=versions, providerSources=providers, sourceTimes=stamps,
                       observationKind="LIVE_OBSERVATION", source=" / ".join(dict.fromkeys(providers.values())) or "盘后归档")
            values = {k: v for k, v in row.items() if k not in ("snapshotId", "capturedAt", "issues")}
            digest = hashlib.sha256(json.dumps([day, values], sort_keys=True, allow_nan=False).encode()).hexdigest()
            row["snapshotId"] = digest
            if digest != old.get("snapshotId"):
                row["capturedAt"] = clock.isoformat()
            row["issues"] = issues
            if row != old:
                days[day] = row
                _write(path, data)
        result = summary(day, row if persisted else old, len(symbols))
        result["warnings"] = issues
        return result
