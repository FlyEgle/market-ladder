"""Allowlisted, local operational views. Delivery payloads and destinations stay private."""
import datetime as dt
import hashlib
import json
import re
import sqlite3
from contextlib import closing

from market_ladder.catalyst.scheduler import next_scan
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.sprite.receipts import REASONS
from market_ladder.sprite.feishu import LINKED_GROUP_CONFIG, configuration, sending_enabled, valid_webhook


STATES = {"pending","preview","sending","sent","expired","destination_changed","unconfirmed",
          "retry","retry_exhausted","rejected","oversize"}
PRIVATE_TEXT = re.compile(r"https?://\S+|\bsk-[\w.-]+|\beyJ[\w.-]+|(?:webhook|secret|token|api[_ -]?key|密钥)\s*[:=：]\s*\S+", re.I)


def public_text(text, secrets, limit):
    if not isinstance(text, str):
        return ""
    for value in secrets:
        if isinstance(value,str) and value:
            text = text.replace(value, "〔已隐藏〕")
    return PRIVATE_TEXT.sub("〔已隐藏〕",text).strip()[:limit]


def delivery_state(value):
    return value if value in STATES else "unknown"


def linked_settings(path):
    try:
        value = json.loads(path.with_name(LINKED_GROUP_CONFIG).read_text(encoding="utf-8"))
        return value if isinstance(value,dict) else {}
    except (ValueError,OSError):
        return {}


def group_log(path, day, linked):
    address = linked.get("webhook")
    configured = isinstance(address,str) and valid_webhook(address) and bool(linked.get("secret"))
    ledger = path.with_name("feishu-group.sqlite3")
    receipts = {}
    if configured and ledger.is_file():
        key = hashlib.sha256(address.encode()).hexdigest()
        with closing(sqlite3.connect(ledger.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_receipts' AND type='table'").fetchone():
                receipts = {i:delivery_state(s) for i,s in conn.execute(
                    "SELECT id,state FROM group_receipts WHERE day=? AND recipient=?", (day,key))}
    counts = {}
    for state in receipts.values():
        counts[state] = counts.get(state,0)+1
    return {"configured":configured,"counts":counts}, receipts


def primary_counts(db, day):
    return {delivery_state(s):n for s,n in db.execute("SELECT state,COUNT(*) FROM sprite_cards WHERE day=? GROUP BY state",(day,))}


FAILURES = ("unconfirmed","rejected","expired","oversize","retry_exhausted","destination_changed")


def feishu_cards(db, path, day, private_values=(), *, state_filter="all"):
    linked = linked_settings(path)
    group, receipts = group_log(path,day,linked)
    secrets = (*private_values,*configuration(path),linked.get("webhook"),linked.get("secret"))
    wanted = {"failed": FAILURES, "sent": ("sent",)}.get(state_filter)
    params = [day]
    where = "day=?"
    if wanted:
        matches = [ident for ident, state in receipts.items() if state in wanted]
        where += " AND (state IN (SELECT value FROM json_each(?)) OR id IN (SELECT value FROM json_each(?)))"
        params.extend((json.dumps(wanted), json.dumps(matches)))
    rows = db.execute(f"""SELECT id,stamp,payload,state FROM sprite_cards WHERE {where}
                          ORDER BY stamp DESC,id DESC LIMIT 60""", params).fetchall()
    diagnostics = {}
    group_key = hashlib.sha256(linked["webhook"].encode()).hexdigest() if group["configured"] else ""
    for ident,route,attempt,started,reason,http,code,request_id in db.execute("""
        SELECT a.id,a.route,a.attempt,a.started,a.reason,a.http_status,a.business_code,a.request_id FROM feishu_card_attempt a
        LEFT JOIN sprite_card_delivery q ON q.day=a.day AND q.id=a.id
        WHERE a.day=? AND a.id IN (SELECT value FROM json_each(?))
        AND ((a.route='group' AND a.recipient=?) OR (a.route='primary' AND a.recipient=q.recipient))
        ORDER BY a.attempt""", (day,json.dumps([r[0] for r in rows]),group_key)):
        diagnostics[ident,route] = {"attempt":attempt, "time":dt.datetime.fromtimestamp(started,SHANGHAI).strftime("%H:%M:%S"),
                                    "reason":REASONS.get(reason), "http":http, "code":code, "requestId":public_text(request_id,secrets,80) or None}
    cards = []
    for ident,stamp,raw,state in rows:
        try:
            card = json.loads(raw)["card"]
            title = card["header"]["title"]["content"]
            lines = (e.get("text",{}).get("content","") for e in card.get("elements",[]) if isinstance(e,dict))
            first = next((line for msg in lines if isinstance(msg,str) for line in msg.splitlines() if line.strip()),"")
        except (KeyError,TypeError,ValueError,AttributeError):
            title,first = "卡片摘要暂缺",""
        cards.append({"id":public_text(ident,secrets,180),"time":dt.datetime.fromtimestamp(stamp,SHANGHAI).strftime("%H:%M:%S"),
                      "title":public_text(title,secrets,150),"preview":public_text(first,secrets,240),
                      "state":delivery_state(state),"groupState":receipts.get(ident),
                      "primaryReceipt":diagnostics.get((ident,"primary")),"groupReceipt":diagnostics.get((ident,"group"))})
    return {"day":day,"cards":cards,"counts":primary_counts(db,day),"group":group}


def file_sizes(path):
    def size(file):
        try:
            return file.stat().st_size
        except FileNotFoundError:
            return 0
    return {"bytes":size(path),"walBytes":size(path.with_name(path.name+"-wal"))}


def system_health(db, path, live, ifind, ds_connected, scheduled, now):
    day = now.date().isoformat()
    record = db.execute("""SELECT day,json_extract(payload,'$.updated'),json_extract(payload,'$.status'),
        json_extract(payload,'$.sources.books'),json_extract(payload,'$.poolCooldown'),
        json_extract(payload,'$.quoteEngine.active'),json_extract(payload,'$.quoteEngine.node'),
        json_extract(payload,'$.quoteEngine.retryIn')
        FROM limit_radar_day ORDER BY day DESC LIMIT 1""").fetchone()
    radar = dict(zip(("day","updated","status","source","cooldown","engine","node","retryIn"),record or (None,)*8))
    group,_ = group_log(path,day,linked_settings(path))
    primary = configuration(path)[0]
    upcoming = db.execute("SELECT MIN(target_day) FROM observation_pool WHERE target_day>?", (day,)).fetchone()[0]
    storage = file_sizes(path)
    storage["tables"] = {}
    for table in ("sprite_ticks","detail","session","market_daily_quotes"):
        n,days = db.execute(f"SELECT COUNT(*),COUNT(DISTINCT day) FROM {table}").fetchone()
        storage["tables"][table] = {"rows":n,"days":days}
    storage["lastMaintenance"] = db.execute("SELECT MAX(day) FROM maintenance_run").fetchone()[0]
    return {"day":day,"canMaintain":now.time()>=dt.time(15),"radar":radar,
            "sprite":{"phase":live.get("phase"),"priority":live.get("priority"),"latency":live.get("latency"),
                      "covered":live.get("fresh"),"total":len(live.get("rows",[]))},
            "catalyst":{"ifind":ifind.get("state"),"deepseekConnected":bool(ds_connected),
                       "nextScan":next_scan(now,dt.date.fromisoformat(upcoming) if upcoming else None) if scheduled else None},
            "feishu":{"configured":valid_webhook(primary),"enabled":sending_enabled(path),"counts":primary_counts(db,day),"group":group},
            "storage":storage}
