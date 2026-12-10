"""Persist manual and automatic observation pool views."""

import datetime as dt
import json
import unicodedata

from market_ladder.core.retention import decode_archive
from market_ladder.feeds.market import SHANGHAI, decimal, limit_price, market_board, risky_name
from market_ladder.watch.selector import CLUSTER_ROLE, quote_change

MANUAL_SECTOR = "focus:手动自选"
MANUAL_ROLE = "手动自选"
CATALYST_ROLE = "盘前催化"
DEEPSEEK_ROLE = "DS研判"
CATALYST_ROLES = {CATALYST_ROLE, DEEPSEEK_ROLE}
TECHNICAL_POOL_LIMIT = 40
EXTENSION_POOL_LIMIT = 12
WATCH_POOL_LIMIT = TECHNICAL_POOL_LIMIT + EXTENSION_POOL_LIMIT


def read_pool(db, excluded_codes, *, source=None, target=None, adjusted=True):
    if source:
        query, args = "SELECT source_day,target_day,payload FROM observation_pool WHERE source_day=?", (source,)
    elif target:
        query, args = "SELECT source_day,target_day,payload FROM observation_pool WHERE target_day=?", (target,)
    else:
        query, args = "SELECT source_day,target_day,payload FROM observation_pool ORDER BY source_day DESC LIMIT 1", ()
    row = db.execute(query, args).fetchone()
    if row is None:
        if not (target and adjusted):
            return None
        seed = db.execute("""SELECT json_extract(payload,'$.sourceDate') FROM watch_adjustment
            WHERE target_day=? AND action='add' AND json_extract(payload,'$.primaryRole') IN (?,?)
            ORDER BY symbol LIMIT 1""", (target, CATALYST_ROLE, DEEPSEEK_ROLE)).fetchone()
        if not seed or not seed[0]:
            return None
        row = seed[0], target, '{"stocks":[],"sectors":[],"issues":[]}'
    source_day, target_day, payload = row
    pool = json.loads(payload)
    pool.setdefault("sourceDate", source_day)
    pool.setdefault("targetDate", target_day)
    pool["stocks"] = [row for row in pool["stocks"] if row["code"] not in excluded_codes][:TECHNICAL_POOL_LIMIT]
    if adjusted:
        edits = {symbol: (action, json.loads(payload) if payload else {}) for symbol, action, payload in db.execute(
            "SELECT symbol,action,payload FROM watch_adjustment WHERE target_day=? ORDER BY rowid", (pool["targetDate"],))
            if symbol[2:] not in excluded_codes}
        automatic = {row["symbol"]: row for row in pool["stocks"]}
        extensions = [dict(watch_style(edit),pinned=True,extensionSeat=True) for symbol,(action,edit) in edits.items()
                      if action=="add" and symbol not in automatic]
        if len(extensions) > EXTENSION_POOL_LIMIT:
            pool.setdefault("issues", []).append(f"扩展席位仅监控先加入的 {EXTENSION_POOL_LIMIT} 只，"
                                                 f"其余 {len(extensions)-EXTENSION_POOL_LIMIT} 只保留在本地记录")
            extensions = extensions[:EXTENSION_POOL_LIMIT]
        special = [edit for edit in extensions if edit.get("primaryRole") in CATALYST_ROLES]
        manual = [edit for edit in extensions if edit.get("primaryRole") not in CATALYST_ROLES]
        regular = [decorate_watch(row, *edits.get(symbol,(None,{}))) for symbol,row in automatic.items()
                   if edits.get(symbol,(None,))[0]!="remove"]
        ordered = special + regular + manual
        if not special:
            ordered = manual + regular
        ordered.sort(key=lambda row: (not row.get("pinned"), row.get("primaryRole") not in CATALYST_ROLES))
        pool["stocks"] = ordered
        sector_map = {g["key"]:g for g in pool["sectors"]}
        for row in ordered:
            for key,name in edits.get(row["symbol"],(None,{}))[1].get("clusterTags",{}).items():
                if key not in sector_map:
                    group = {"key":key,"name":name,"kind":"cluster","count":0,"codes":[]}
                    pool["sectors"].append(group)
                    sector_map[key] = group
                if row["symbol"] not in sector_map[key]["codes"]:
                    sector_map[key]["codes"].append(row["symbol"])
                if not any(tag["sector"] == key for tag in row.get("tags",())):
                    row.setdefault("tags",[]).append({"sector":key,"role":CLUSTER_ROLE})
        if any(tag["role"] == CLUSTER_ROLE for row in ordered for tag in row.get("tags", ())):
            pool["roles"] = list(dict.fromkeys([*pool.get("roles", ()), CLUSTER_ROLE]))
        for role in (MANUAL_ROLE, CATALYST_ROLE, DEEPSEEK_ROLE):
            codes = [item["symbol"] for item in ordered if any(tag["role"]==role for tag in item.get("tags",()))]
            if codes:
                pool["roles"] = list(dict.fromkeys([*(pool.get("roles") or
                    [tag["role"] for stock in automatic.values() for tag in stock.get("tags",())]), role]))
                pool["sectors"].append({"key":role_sector(role),"name":role,"kind":"focus","count":0,"codes":codes})
    present = {row["symbol"] for row in pool["stocks"]}
    for sector in pool["sectors"]:
        sector["codes"] = [symbol for symbol in sector["codes"] if symbol in present]
    return pool


def role_sector(role):
    return "focus:" + role


def watch_style(payload):
    return {key:value for key,value in payload.items() if key not in {"sourceDate","origin","restoreEdit"}}


def decorate_watch(row, action, edit):
    if action not in {"pin","add"}:
        return row
    if edit.get("primaryRole") not in CATALYST_ROLES:
        return dict(row,pinned=True)
    return {**row, "pinned":True, "primaryRole":edit["primaryRole"], "catalystReason":edit["catalystReason"],
            "tags":list({(tag["sector"],tag["role"]):tag for tag in [*edit["tags"], *row.get("tags",())]}.values())}



def watch_prices(session, symbol, quote):
    close, upper = (decimal(quote.get(key)) for key in ("close", "upper"))
    if (close and upper and 0 < close <= upper and quote.get("name") and not risky_name(quote["name"])
            and not (session.get("risk") or {}).get(symbol, {}).get("excluded")):
        return close, upper
    return None


def stock_key(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def lookup_watch_stocks(db, excluded, target, query):
    """Search the selected session's addable stock names and codes."""
    term = stock_key(query)
    if not term or len(term) > 48 or len(query) > 64:
        return []
    found = db.execute("""SELECT session.payload FROM observation_pool AS pool
        JOIN session ON session.day=pool.source_day WHERE pool.target_day=?""", (target,)).fetchone()
    if not found:
        return []
    session = decode_archive(db, found[0])
    matches = []
    for symbol, quote in (session.get("observationQuotes") or {}).items():
        name = quote.get("name") or ""
        code = symbol[2:]
        key = stock_key(name)
        if term not in key and not code.startswith(term):
            continue
        board = market_board(symbol)
        if not board or code in excluded or not watch_prices(session, symbol, quote):
            continue
        exact = term in (code, key)
        rank = 0 if exact else 1 if key.startswith(term) or code.startswith(term) else 2
        matches.append((rank, len(key), code, {"name":name, "code":code, "market":board, "exact":exact}))
    matches.sort(key=lambda item: item[:3])
    return [row for _, _, _, row in matches[:8]]


def adjust_watch_pool(db, excluded, target, code, action, *, live_quote=None, role=MANUAL_ROLE, reason="", source_day=None):
    with db:
        db.execute("BEGIN IMMEDIATE")
        write_watch_adjustment(db, excluded, target, code, action, live_quote=live_quote, role=role, reason=reason, source_day=source_day)
        return read_pool(db, excluded, target=target)


def write_watch_adjustment(db, excluded, target, code, action, *, live_quote=None, role=MANUAL_ROLE, reason="",
                           origin=None, source_day=None, today=None):
    """Compose a validated edit with other SQLite writes under the caller's write transaction."""
    symbol = ("sh" if code.startswith("6") else "sz") + code
    if not market_board(symbol) or code in excluded or action not in {"add", "pin", "unpin", "remove"}:
        raise ValueError("股票代码或观察池操作无效")
    current = read_pool(db, excluded, target=target)
    if not current and role in CATALYST_ROLES and action=="add" and source_day and source_day < target:
        current = {"sourceDate":source_day,"stocks":[]}
    if not current:
        raise ValueError("该日暂无观察池")
    present = next((row for row in current["stocks"] if row["symbol"] == symbol), None)
    saved = db.execute("SELECT action,payload FROM watch_adjustment WHERE target_day=? AND symbol=?",
                       (target,symbol)).fetchone()
    existing = (saved[0],json.loads(saved[1]) if saved[1] else {}) if saved else None
    if action == "unpin":
        if existing and existing[0] == "pin":
            if clusters := existing[1].get("clusterTags"):
                db.execute("UPDATE watch_adjustment SET action='tag',payload=? WHERE target_day=? AND symbol=?",
                           (json.dumps({"clusterTags":clusters},ensure_ascii=False),target,symbol))
                return
            db.execute("DELETE FROM watch_adjustment WHERE target_day=? AND symbol=?", (target,symbol))
        return
    payload = None
    if action == "add":
        original = read_pool(db, excluded, target=target, adjusted=False) or {}
        in_technical = any(row["symbol"] == symbol for row in original.get("stocks", ()))
        if not present and not in_technical:
            technical = {row["symbol"] for row in original.get("stocks", ())}
            if sum(row["symbol"] not in technical for row in current["stocks"]) >= EXTENSION_POOL_LIMIT:
                raise ValueError(f"手动自选、轮动核心、盘前催化与 DS 研判共用的 {EXTENSION_POOL_LIMIT} 个扩展席位已满，请先移出一只扩展股票")
        specialized = role in CATALYST_ROLES
        if role == MANUAL_ROLE and present and present.get("primaryRole") in CATALYST_ROLES:
            return
        if specialized:
            restore = None
            if existing:
                restore = existing[1].get("restoreEdit") if existing[1].get("primaryRole") in CATALYST_ROLES else existing
            payload = {"primaryRole":role,"catalystReason":reason,"tags":[{"sector":role_sector(role),"role":role}],
                       "sourceDate":current["sourceDate"],"origin":origin,"restoreEdit":restore}
        if in_technical:
            action = "pin"
        else:
            entry = db.execute("SELECT payload FROM session WHERE day=?", (current["sourceDate"],)).fetchone()
            session = decode_archive(db, entry[0]) if entry else {}
            quote = (session.get("observationQuotes") or {}).get(symbol) or (session.get("marketQuotes") or {}).get(symbol) or {}
            if not watch_prices(session,symbol,quote) and live_quote and target == (today or dt.datetime.now(SHANGHAI).date().isoformat()):
                reference = decimal(live_quote.get("previous"))
                if (str(live_quote.get("stamp") or "").startswith(target.replace("-","")) and reference and reference > 0
                        and decimal(live_quote.get("upper")) == limit_price(reference,symbol)):
                    quote = live_quote
            prices = watch_prices(session,symbol,quote)
            if prices is None:
                raise ValueError("该代码缺少当日有效报价或属于已排除股票")
            close, upper = prices
            payload = {"symbol":symbol,"code":code,"name":quote["name"],"market":market_board(symbol),"isST":False,
                       "close":float(close),"upper":float(upper),"amount":float(decimal(quote.get("amount")) or 0),
                       "change":quote_change(quote),"turnover":float(value) if (value:=decimal(quote.get("turnover"))) is not None else None,
                       "lhb":(session.get("lhb") or {}).get(code),"primaryRole":MANUAL_ROLE,
                       "tags":[{"sector":MANUAL_SECTOR,"role":MANUAL_ROLE}], **(payload or {})}
    elif not present:
        raise ValueError("该股票当前未入池")
    elif action == "pin" and existing:
        if existing[0]=="add" or existing[1].get("primaryRole") in CATALYST_ROLES:
            return
    if action in {"add","pin"} and existing and existing[1].get("clusterTags"):
        payload = {**(payload or {}), "clusterTags":existing[1]["clusterTags"]}
    encode = lambda value: json.dumps(value,ensure_ascii=False) if value else None
    db.execute("""INSERT INTO watch_adjustment VALUES(?,?,?,?)
                  ON CONFLICT(target_day,symbol) DO UPDATE SET action=excluded.action,payload=excluded.payload""",
               (target,symbol,action,encode(payload)))


def add_cluster_watch(db, excluded, target, key, code=None):
    """Attach a dated basket to the same manual seats, atomically for a three-stock add."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = read_pool(db,excluded,target=target)
        if not current or not isinstance(key,str):
            raise ValueError("该交易日暂无产业簇观察池")
        table = "curated_rotation_day" if key.startswith("curated:") else "rotation_day"
        found = db.execute(f"SELECT payload FROM {table} WHERE day=? AND group_key=?",
                           (current["sourceDate"],key)).fetchone()
        group = json.loads(found[0]) if found else {}
        if not group:
            raise ValueError("该日没有这个动态板块")
        members = group["members"]  # Archived liquidity order is also the order shown in the matrix.
        if code is not None:
            members = [m for m in members if m["code"]==code]
        archived = db.execute("SELECT payload FROM session WHERE day=?",(current["sourceDate"],)).fetchone()
        session = decode_archive(db, archived[0]) if archived else {}
        quotes = {**(session.get("marketQuotes") or {}), **(session.get("observationQuotes") or {})}
        eligible = [m for m in members if m["code"] not in excluded and m.get("change") is not None
                    and watch_prices(session,m["symbol"],quotes.get(m["symbol"],{}))]
        if not eligible:
            raise ValueError("没有通过当日行情及风险过滤的核心股")
        present = {r["symbol"] for r in current["stocks"]}
        for member in eligible[:3]:
            symbol = member["symbol"]
            if symbol not in present:
                write_watch_adjustment(db,excluded,target,member["code"],"add")
            saved = db.execute("SELECT action,payload FROM watch_adjustment WHERE target_day=? AND symbol=?",
                               (target,symbol)).fetchone()
            action,payload = (saved[0],json.loads(saved[1] or "{}")) if saved else ("tag",{})
            if symbol not in present and action == "add":
                payload.update(primaryRole=CLUSTER_ROLE, tags=[])
            payload.setdefault("clusterTags",{})["cluster:"+key] = group["name"]
            db.execute("""INSERT INTO watch_adjustment VALUES(?,?,?,?)
                ON CONFLICT(target_day,symbol) DO UPDATE SET action=excluded.action,payload=excluded.payload""",
                       (target,symbol,action,json.dumps(payload,ensure_ascii=False)))
        return read_pool(db,excluded,target=target)


def undo_special_watch(db, target, symbol, origin):
    row = db.execute("SELECT payload FROM watch_adjustment WHERE target_day=? AND symbol=?", (target,symbol)).fetchone()
    payload = json.loads(row[0]) if row and row[0] else {}
    if not origin or payload.get("origin")!=origin:
        return False
    db.execute("DELETE FROM watch_adjustment WHERE target_day=? AND symbol=?", (target,symbol))
    if restore := payload.get("restoreEdit"):
        action, previous = restore
        db.execute("INSERT INTO watch_adjustment VALUES(?,?,?,?)",
                   (target,symbol,action,json.dumps(previous,ensure_ascii=False) if previous else None))
    return True
