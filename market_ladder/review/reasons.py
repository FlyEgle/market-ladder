"""Market-wide limit-up reasons, using only information archived through the selected day."""
import re
from collections import Counter, defaultdict

from market_ladder.core.fast_json import loads_json
from market_ladder.feeds.market import decimal
from market_ladder.review.reason_notes import import_notes, notes_for


OFFICIAL = "hithink"
SOURCE_NAME = "同花顺扶摇"


def reason_text(db, day, symbol):
    """Read the official article for this specific limit-up, including legacy excerpt-only rows."""
    row = db.execute("""SELECT d.reason_summary, t.body FROM limit_reason_day AS d
                        LEFT JOIN limit_reason_text AS t USING(day, symbol, source)
                        WHERE d.day=? AND d.symbol=? AND d.source=?""",
                     (day, symbol, OFFICIAL)).fetchone()
    summary, body = row if row else (None, None)
    return {"day": day, "symbol": symbol, "status": "ok" if body else "missing",
            "body": body, "summary": summary}


def board_type(stock, quote, labels):
    def price(key):
        for candidate in (stock.get(key), quote.get(key)):
            value = decimal(candidate)
            if value is not None and value > 0:
                return value
        return None

    upper, opened, low, close = (price(k) for k in ("upper","open","low","close"))
    is_one = stock.get("onePrice")
    if upper is not None and ((close is not None and close != upper)
                              or (opened is not None and opened > upper)
                              or (low is not None and low > upper)
                              or (low is not None and opened is not None and low > opened)):
        return labels["unknown"]
    if is_one is True:
        if upper is not None and any(v is not None and v != upper for v in (opened, low)):
            return labels["unknown"]
        return labels["one_price"]
    if upper is not None and opened is not None:
        if opened < upper:
            return labels["turnover"]
        if low is not None and low < upper:
            return labels["t_board"]
        if low == upper and is_one is not False:
            return labels["one_price"]
    return labels["unknown"]


def _json(value, kind):
    try:
        obj = loads_json(value) if value else None
        return obj if isinstance(obj, kind) else kind()
    except (ValueError, TypeError):
        return kind()


def _numbers(db, day, stocks):
    """Use retained daily quotes first; old archives can still supply missing OHLC."""
    symbols = {s["symbol"] for s in stocks}
    if not symbols:
        return {}
    params = ",".join("?" for _ in symbols)
    official = {symbol:dict(zip(("open","low","upper","close"), values))
                for symbol,*values in db.execute(f"""SELECT symbol, open, low, upper, close FROM market_daily_quotes
                    WHERE day=? AND symbol IN ({params})""", (day,*symbols))}
    incomplete = {s["symbol"] for s in stocks if s.get("onePrice") is not True and any(
        not s.get(k) and not official.get(s["symbol"],{}).get(k) for k in ("open","low","upper"))}
    if incomplete:
        # Only decode the quote fields needed for the stocks that have no stored
        # daily bar. JSON paths are fixed, never derived from input.
        for path in ("$.marketQuotes","$.observationQuotes"):
            if not incomplete:
                break
            marks = ",".join("?" for _ in incomplete)
            rows = db.execute(f"""SELECT q.key,q.value FROM session s JOIN json_each(s.payload,?) q
                            WHERE s.day=? AND q.key IN ({marks})""", (path,day,*incomplete))
            for symbol, raw in rows:
                entry = official.setdefault(symbol,{})
                quote = _json(raw,dict)
                for k in ("open","low","upper","close"):
                    if not entry.get(k):
                        entry[k] = quote.get(k)
                if all(entry.get(k) for k in ("open","low","upper")):
                    incomplete.discard(symbol)
    return official


def _stock_row(day, stock, quote, entry, labels, config):
    raw, tags, summary, captured = entry or (None,None,None,None)
    raw = raw.strip() if isinstance(raw,str) and raw.strip() else None
    tags = [t.strip() for t in _json(tags,list) if isinstance(t,str) and t.strip()] if raw else []
    if raw and not tags:
        separators = [re.escape(s) for s in config["reason_separators"] if s]
        tags = [t.strip() for t in (re.split("|".join(separators), raw) if separators else [raw]) if t.strip()]
    symbol = stock["symbol"]
    limit = config["max_summary_chars"]
    return {"symbol":symbol,"code":symbol[2:],"name":stock.get("name") or symbol[2:],"date":day,
            "boardType":board_type(stock,quote,labels),"streak":stock.get("streak"),"firstSeal":stock.get("firstSeal"),
            "amount":stock.get("amount"),"sealAmount":stock.get("sealAmount"),"onePrice":stock.get("onePrice"),
            "tags":list(dict.fromkeys(tags)),"rawReason":raw,"summary":summary[:limit] if summary else None,
            "reasonStatus":"ok" if tags else "missing","source":SOURCE_NAME if entry else None,"capturedAt":captured}


def _rank(today, config):
    groups=defaultdict(list)
    for row in today.values():
        for tag in row["tags"]:
            groups[tag].append(row)

    def total(rows, key):
        values=[v for row in rows if (v:=decimal(row[key])) is not None]
        return float(sum(values)) if values else None

    coverage = sum(bool(row["tags"]) for row in today.values())/len(today) if today else None
    ranked=[]
    for tag,rows in groups.items():
        ordered=sorted(rows,key=lambda r: (-(r["streak"] or 0),r["firstSeal"] or "~",-(r["amount"] or 0),r["symbol"]))
        lead=ordered[0]
        counts=Counter(r["boardType"] for r in rows)
        effective=sum(config["one_price_weight"] if r["boardType"]==config["board_type_labels"]["one_price"]
                      else 1 for r in rows)
        ranked.append({"key":"reason:"+tag,"name":tag,"codes":[r["symbol"] for r in ordered],
                       "count":len(rows),"effective":effective,"height":lead["streak"],"boardTypes":dict(counts),
                       "leader":{k:lead[k] for k in ("symbol","name","streak")},"amount":total(rows,"amount"),
                       "sealAmount":total(rows,"sealAmount"),"sealAmountSamples":sum(r["sealAmount"] is not None for r in rows),
                       "coverage":coverage,"source":SOURCE_NAME})
    ranked.sort(key=lambda g:(-g["count"],-g["effective"],-(g["height"] or 0),-(g["amount"] or 0),g["name"]))
    return ranked


def _public_stats(raw):
    stats = _json(raw,dict)
    scalar = ("seal_rate","limit_up_stock_count","open_stock_count","touched_limit_up_stock_count","trade_date","timestamp")
    result={k:stats[k] for k in scalar if k in stats and isinstance(stats[k],(str,int,float))}
    for key,columns in (("page_boards",("board_level","promotion_rate","stock_count")),
                        ("exact_boards",("board_num","stock_count"))):
        if isinstance(stats.get(key),list):
            result[key]=[{k:row[k] for k in columns if k in row and isinstance(row[k],(int,float,str))}
                         for row in stats[key] if isinstance(row,dict)]
    return result


def build(db, session, excluded_codes, config, *, service, archive=None):
    day=session["date"]
    raw_days=db.execute("""SELECT day,CASE WHEN day != ? THEN json_extract(payload,'$.stocks') END FROM session
                         WHERE day<=? ORDER BY day DESC LIMIT ?""",(day,day,config["lookback_trading_days"])).fetchall()
    days=[d for d,_ in raw_days]
    by_symbol={}
    history=[]
    if days:
        marks=",".join("?" for _ in days)
        records={(d,s):values for d,s,*values in db.execute(
            f"""SELECT day,symbol,raw_reason,reason_tags,reason_summary,captured_at FROM limit_reason_day
                WHERE source=? AND day IN ({marks})""",(OFFICIAL,*days))}
    else:
        records={}
    allow_manual=bool(service and config["allow_manual_import"])
    notes=notes_for(db,days,excluded_codes) if service else []
    stock_notes=defaultdict(list)
    for note in notes:
        if note["symbol"]:
            stock_notes[note["day"],note["symbol"]].append(note)
    for date,raw in raw_days:
        stocks=session["stocks"] if date==day else _json(raw,list)
        stocks=[s for s in stocks if s.get("symbol") and s["symbol"][2:] not in excluded_codes]
        if date==day and archive is not None:
            current=archive.get("marketQuotes") or {}
            archived=archive.get("observationQuotes") or {}
            quotes={s["symbol"]:{**archived.get(s["symbol"],{}),**current.get(s["symbol"],{})} for s in stocks}
            incomplete=[s for s in stocks if s.get("onePrice") is not True and any(
                not s.get(k) and not quotes[s["symbol"]].get(k) for k in ("open","low","upper"))]
            if incomplete:
                for symbol, values in _numbers(db,date,incomplete).items():
                    quotes[symbol].update({k:v for k,v in values.items() if v is not None and not quotes[symbol].get(k)})
        else:
            quotes=_numbers(db,date,stocks)
        for stock in stocks:
            symbol=stock["symbol"]
            row=_stock_row(date,stock,quotes.get(symbol,{}),records.get((date,symbol)),config["board_type_labels"],config)
            if stock_notes.get((date,symbol)):
                row["manualNotes"]=stock_notes[date,symbol]
            history.append(row)
            if date==day:
                by_symbol[symbol]=row
    # A concept is selected on the as-of review date. Look up its members' past
    # seal events by symbol, even if they aren't sealed on the selected day.
    membership=(archive if archive is not None else session).get("membership")
    if membership is None:
        stored=db.execute("SELECT json_extract(payload,'$.membership') FROM session WHERE day=?",(day,)).fetchone()
        membership=_json(stored[0],list) if stored else []
    indices=defaultdict(list)
    for i,row in enumerate(history):
        indices[row["symbol"]].append(i)
    concept_history={}
    for group in membership:
        if group.get("kind")=="concept":
            matches=sorted({idx for symbol in group.get("symbols",()) for idx in indices.get(symbol,())})
            if matches:
                concept_history["concept:"+group["name"]]=matches
    meta=db.execute("SELECT status,stats_json FROM limit_reason_meta WHERE day=? AND source=?",(day,OFFICIAL)).fetchone()
    covered=sum(r["reasonStatus"]=="ok" for r in by_symbol.values())
    result={"date":day,"days":days,"lookback":config["lookback_trading_days"],"total":len(by_symbol),
            "covered":covered,"missing":len(by_symbol)-covered,"status":meta[0] if meta else "not_collected",
            "groups":_rank(by_symbol,config),"bySymbol":by_symbol,"history":history,"conceptHistory":concept_history,
            "stats":_public_stats(meta[1]) if meta else {},"summaryLimit":config["max_summary_chars"],"allowManualImport":allow_manual}
    if service:
        result["manualNotes"]=[note for note in notes if note["day"]==day]
        concept_notes=defaultdict(list)
        for note in notes:
            if note["theme"] and not note["symbol"]:
                concept_notes["concept:"+note["theme"]].append(note)
        result["conceptNotes"]=dict(concept_notes)
    return result


def overlay_watch(session, limit_reasons, board_review, qualifications=None):
    """Annotate the public view's watch rows without changing pool membership or ranking."""
    pool=session.get("observation")
    if not pool:
        return pool
    recent={}
    for row in limit_reasons["history"]:
        recent.setdefault(row["symbol"], row)
    by_code=defaultdict(list)
    by_tag=defaultdict(list)
    for stage in board_review.get("stages", []):
        for symbol in stage.get("symbols", ()):
            by_code[symbol].append(stage)
        for tag in {stage.get("name"), *stage.get("tags", ())}:
            if tag:
                by_tag[tag].append(stage)
    rotation={}
    clusters=(session.get("clusterRotation") or {}).get("clusters", [])
    for cluster in clusters:
        state=cluster.get("state")
        if not state or state=="UNKNOWN":
            continue
        for member in cluster.get("members", ()):
            rotation.setdefault(member["symbol"], {"label":state,"basis":cluster["name"]+" · 当日轮动矩阵","tone":"neutral"})
    qualified={}
    if qualifications:
        # Only the machine-assessed public evidence level is used here.
        grades={c["key"]:c for c in qualifications.get("cards", [])
                if c.get("evidenceLevel") and any(level.get("label")==c["evidenceLevel"]
                                                 for level in c.get("levels", []))}
        for cluster in clusters:
            card=grades.get(cluster.get("key"))
            if card:
                for member in cluster.get("members", ()):
                    qualified.setdefault(member["symbol"], card)
    sector_names={sector["key"]:sector.get("name") for sector in pool.get("sectors", []) if sector.get("key")}
    for stock in pool.get("stocks", []):
        symbol=stock["symbol"]
        last=recent.get(symbol,{})
        overlay={k:last.get(k) for k in ("rawReason","summary","boardType","source","capturedAt")}
        overlay.update(tags=last.get("tags", []),recentLimitDay=last.get("date"),status=last.get("reasonStatus","no_recent_limit"))
        if last.get("manualNotes"):
            overlay["manualNotes"]=last["manualNotes"]
        stock["reasonOverlay"]=overlay
        tags=[*overlay["tags"],*[(sector_names.get(t.get("sector")) or "") for t in stock.get("tags",()) if isinstance(t,dict)],
              *[k.partition(":")[-1] for k in stock.get("groups",()) if isinstance(k,str)]]
        matches=by_code.get(symbol) or [stage for name in tags for stage in by_tag.get(name,())]
        if matches:
            stage=matches[0]
            stock["themeStage"]={k:stage[k] for k in ("label","basis","tone")}
        elif symbol in qualified:
            card=qualified[symbol]
            stock["themeStage"]={"label":card["evidenceLevel"],"basis":card["name"]+" · 资格卡技术证据","tone":"neutral"}
        elif symbol in rotation:
            stock["themeStage"]=dict(rotation[symbol])
        else:
            stock["themeStage"]={"label":"待核","basis":"当日暂无匹配的题材阶段证据","tone":"neutral"}
    pool["themeHeadline"]=board_review.get("headline")
    return pool
