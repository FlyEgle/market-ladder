"""Keep model recommendations intact and persist the securities the user verified."""

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from contextlib import suppress
from threading import Lock, Thread
from uuid import uuid4

from market_ladder.catalyst.funnel import core_quality, normalize_topic
from market_ladder.catalyst.personal_store import pool_reason, queued_at, risk_flags, saved_notes
from market_ladder.catalyst.session import CUTOFF
from market_ladder.catalyst.store import archived, dump, state
from market_ladder.catalyst.manual import trading_day
from market_ladder.core.db import connect_sqlite
from market_ladder.core.keychain import KeychainError
from market_ladder.core.time_utils import day_time
from market_ladder.feeds.disclosures import SourceError, auction_quotes, clock
from market_ladder.feeds.deepseek import MODEL, TOKEN_ENV, DeepSeekError, interpret, probe, token_valid
from market_ladder.feeds.market import market_board, risky_name
from market_ladder.paths import ROOT
from market_ladder.watch.adjustments import DEEPSEEK_ROLE, read_pool, undo_special_watch, watch_prices, write_watch_adjustment

MAX_TEXT = 2400
MAX_STOCKS = 8
QUEUE_SEATS = 6
IMPACTS = {"positive", "negative", "mixed", "unclear"}
RELATIONSHIPS = {"direct", "supply_chain", "peer", "other"}
SECRET = re.compile(r"(?i)\bsk-[A-Za-z0-9_-]{16,}")
CODE = re.compile(r"[0-9]{6}\Z")
MAX_AGE = 20 * 60


def text_field(value, maximum=180):
    return " ".join(SECRET.sub("[已过滤密钥]",value).split())[:maximum] if isinstance(value, str) else ""


def norm(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def options(value):
    return value if isinstance(value, list) else []


def impact_of(value, fallback="unclear"):
    label = text_field(value,12)
    return label if label in IMPACTS else fallback


def recommendations(response):
    """Apply schema and length limits only; retain the model's choices and ordering."""
    impact = impact_of(response.get("impact"))
    topics = list(dict.fromkeys(text_field(value,32) for value in options(response.get("topics"))[:6] if text_field(value,32)))[:3]
    stocks, seen = [], set()
    for item in options(response.get("recommendations")):
        if not isinstance(item,dict) or not (name := text_field(item.get("name"),36)):
            continue
        raw_code = text_field(item.get("code"),12)
        code = raw_code if CODE.fullmatch(raw_code) else ""
        key = (norm(name), code)
        if key in seen:
            continue
        seen.add(key)
        relation = text_field(item.get("relationship"),20)
        stocks.append({"id":len(stocks),"name":name,"code":code,"impact":impact_of(item.get("impact"),impact),
                       "relationship":relation if relation in RELATIONSHIPS else "other",
                       "reason":text_field(item.get("reason"),200),"verify":text_field(item.get("verify"),180)})
        if len(stocks) >= MAX_STOCKS:
            break
    return {"summary":text_field(response.get("summary")), "check":text_field(response.get("check"),180),
            "impact":impact,"topics":topics,"stocks":stocks}


def archive_name(value):
    return re.sub(r"-(?:uw|sw|u|w)$","",norm(value))


def verified_stocks(db, result, selected, excluded, observed, *, quotes_live=None):
    """Check eligibility after user confirmation. Keep unsupported selections as research."""
    day, = db.execute("SELECT max(day) FROM session WHERE day<=?", (observed.date().isoformat(),)).fetchone()
    session = archived(db,day) if day else {}
    quotes = {**(session.get("marketQuotes") or {}), **(session.get("observationQuotes") or {})}
    floor = (observed.date()-dt.timedelta(days=4)).isoformat()
    blocked, denied = risk_flags(db,session,observed,floor)
    topics = {key for topic in result["topics"] for key in normalize_topic(topic)}
    stocks = []
    for item in selected:
        model = result["stocks"][item["id"]]
        code = item["code"]
        symbol = ("sh" if code.startswith("6") else "sz")+code
        board = market_board(symbol)
        quote = (quotes_live or {}).get(symbol,{})
        if not str(quote.get("stamp") or "").startswith(observed.date().strftime("%Y%m%d")):
            quote = {}
        name = quote.get("name") or quotes.get(symbol,{}).get("name") or ""
        position_risk = (code in excluded or bool(name and risky_name(name)) or symbol in blocked
                         or any((symbol,topic) in denied for topic in topics))
        if position_risk:
            status = "risk"
        elif not code or not board or not name:
            status = "unmatched"
        elif archive_name(name) != archive_name(model["name"]):
            status = "name-mismatch"
        else:
            status = "matched"
        stocks.append({"entry":item["id"], "name":model["name"],"code":code,"symbol":symbol if board else "",
                       "market":board,"association":model["relationship"],"impact":model["impact"],
                       "assessment":"risk" if position_risk or model["impact"]=="negative" else "pending",
                       "archiveStatus":status,"basis":"用户已核验 DeepSeek 推荐线索"})
    return day, stocks


def selected_recommendations(result, selected):
    if not isinstance(selected,list) or not 1<=len(selected)<=MAX_STOCKS:
        raise DeepSeekError("请选择你已核验的推荐标的",status=400)
    output = {}
    for item in selected:
        if not isinstance(item,dict):
            raise DeepSeekError("所选推荐标的格式无效",status=400)
        index, code = item.get("id"), item.get("code")
        if (type(index) is not int or not 0<=index<len(result["stocks"]) or not isinstance(code,str)
                or (code and not CODE.fullmatch(code)) or index in output):
            raise DeepSeekError("请核对所选标的及六位股票代码",status=400)
        output[index] = {"id":index,"code":code}
    return list(output.values())


def local_history(stamp, archive, stocks):
    env = {key: value for key, value in os.environ.items() if key != TOKEN_ENV}
    try:
        job = subprocess.run([sys.executable,"-m","market_ladder.catalyst.personal_history"], cwd=ROOT,
            input=json.dumps({"date":stamp,"archive":archive,"symbols":[row["symbol"] for row in stocks]}),
            text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=22, check=True, env=env)
        return json.loads(job.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"dates":[], "history":{}}


def target_day(db, now, dates, *, next_only=False):
    today = now.date().isoformat()
    verified = set(dates)
    verified.update(row[0] for row in db.execute("SELECT day FROM sprite_sessions WHERE day>=? ORDER BY day LIMIT 2", (today,)))
    verified.update(row[0] for row in db.execute("SELECT target_day FROM observation_pool WHERE target_day>=?", (today,)))
    eligible = [day for day in verified if day > today or not next_only and day == today and now.time() < CUTOFF
                and not (state(db, today, "lock") or {}).get("state") == "locked"]
    return min(eligible,default=None)


def scrub_model(value, token):
    if isinstance(value, str):
        return value.replace(token,"[已过滤密钥]") if token_valid(token) else value
    if isinstance(value, list):
        return [scrub_model(item,token) for item in value]
    if isinstance(value, dict):
        return {key:scrub_model(item,token) for key,item in value.items()}
    return value


def read_note(db,key):
    row = db.execute("SELECT payload FROM catalyst_personal WHERE id=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def save_note(db,note):
    db.execute("""INSERT INTO catalyst_personal VALUES(?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET target_day=excluded.target_day,payload=excluded.payload""",
        (note["id"],note["targetDay"],note["approvedAt"],dump(note)))


def watch_quotes(db, today, stocks):
    archive_day, = db.execute("SELECT max(day) FROM session WHERE day<?",(today,)).fetchone()
    archive = archived(db,archive_day) if archive_day else {}
    quotes = (archive.get("marketQuotes") or {}) | (archive.get("observationQuotes") or {})
    missing = [symbol for row in stocks if (symbol:=row["symbol"]) and not watch_prices(archive,symbol,quotes.get(symbol,{}))]
    if missing:
        with suppress(SourceError):
            return auction_quotes(missing)
    return {}


def watch_row(db, note, row, excluded, now, quote, verified_dates):
    today = now.date().isoformat()
    error = pool_reason(row,note.get("impact"),for_watch=True)
    if not error and trading_day(db,today) is not True and today not in verified_dates:
        error = "今日尚未核验为交易日"
    if not error:
        source, = db.execute("SELECT max(day) FROM session WHERE day<?", (today,)).fetchone()
        try:
            write_watch_adjustment(db,excluded,today,row["code"],"add",role=DEEPSEEK_ROLE,source_day=source,
                                   reason=row.get("reason") or note.get("summary") or "",
                                   origin=note["id"],live_quote=quote,today=today)
        except ValueError as failure:
            error = str(failure)
    row.update(watchError=error, watchAttemptDay=today)
    if not error:
        row["watchDay"] = today


def queued_symbols(db,target):
    cutoff = day_time(dt.date.fromisoformat(target),CUTOFF)
    return {row["symbol"] for note in saved_notes(db,day=target,before=cutoff) for row in note["stocks"]
            if queued_at(note,row,cutoff) and not pool_reason(row,note["impact"])}


def queue_stock(note, row, target, stamp, existing_queue):
    error = pool_reason(row,note["impact"]) or (None if target else "下一交易日尚未核验")
    if not error and row["symbol"] not in existing_queue and len(existing_queue) >= QUEUE_SEATS:
        error = f"该日 DeepSeek 预扫的 {QUEUE_SEATS} 个排队席位已满"
    row["queueError"] = error
    if not error:
        row["queuedAt"] = stamp if row.get("removedAt") else row.get("queuedAt") or stamp
        note["targetDay"] = target
        existing_queue.add(row["symbol"])


def visible_note(db,note,watched,today):
    obsolete_cap_errors = {"催化与研判的 6 个独立席位已满", "观察池已满 46 只，请先移出一只"}
    rows = []
    target = note.get("targetDay")
    locked = state(db,target,"lock") if target else None
    locked_symbols = {symbol for symbol, in db.execute("SELECT symbol FROM catalyst_candidate WHERE trade_day=?",(target,))} if locked else set()
    for index,row in enumerate(note["stocks"]):
        if row.get("removedAt"):
            continue
        queued_at = row.get("queuedAt") or (None if note.get("explicitFlows") else note["approvedAt"])
        queued = bool(target and queued_at and
                      (target>=today and not locked and not pool_reason(row,note["impact"]) or row["symbol"] in locked_symbols))
        queue_reason = "竞价锁池前未通过核验或配额已满" if target and locked and not queued and row.get("queuedAt") else None
        owner = db.execute("""SELECT json_extract(payload,'$.origin') FROM watch_adjustment
            WHERE target_day=? AND symbol=? AND action IN ('pin','add')""",(today,row["symbol"])).fetchone()
        watching = row["symbol"] in watched
        attempted_day = row.get("watchAttemptDay") or str(note.get("approvedAt") or "")[:10]
        watch_error = row.get("watchError") if not watching and attempted_day == today else None
        if watch_error in obsolete_cap_errors:
            watch_error = None
        flows = {"watch":watching,"owned":bool(owner and owner[0]==note["id"] and watching),
                 "queue":target if queued else None, "watchError":watch_error,
                 "reason":watch_error or row.get("queueError") or queue_reason or pool_reason(row,note["impact"])
                    or "等待人工选择入池路径"}
        if (next_day := row.get("nextQueueDay")) and next_day >= today:
            if not state(db, next_day, "lock") or db.execute(
                    "SELECT 1 FROM catalyst_candidate WHERE trade_day=? AND symbol=?", (next_day,row["symbol"])).fetchone():
                flows["queue"] = next_day
        rows.append({**row,"entry":row.get("entry",index),"flow":flows})
    return {**note,"stocks":rows}


class PersonalResearch:
    def __init__(self, path, excluded, *, credentials=None):
        self.path = path
        self.excluded = excluded
        self.guard = Lock()
        self.credential_guard = Lock()
        self.credentials = credentials
        self.loaded_keychain = False
        self.keychain_retry_at = 0.0
        self.saved_token = None
        self.credential_notice = ""
        self.token = os.environ.get(TOKEN_ENV)
        self.current = {}
        self.last_started = 0.0

    @property
    def connected(self):
        return token_valid(self.token)

    def load_credentials(self):
        if self.loaded_keychain or self.credentials is None or time.monotonic() < self.keychain_retry_at:
            return
        try:
            token = self.credentials.load()
        except KeychainError:
            self.keychain_retry_at = time.monotonic() + 15
            self.credential_notice = "暂时无法读取 macOS 钥匙串。解锁后可更新连接状态。"
            return
        self.loaded_keychain = True
        self.credential_notice = ""
        if token_valid(token):
            with self.guard:
                self.saved_token = self.token = token

    def credential_status(self):
        return {"connected": self.connected, "model": MODEL,
                "credentialPersistence": "keychain" if self.credentials is not None else None,
                "remembered": bool(self.saved_token and (self.token is None or self.token == self.saved_token)),
                "hasSavedKey": bool(self.saved_token), "credentialNotice": self.credential_notice}

    def connect(self, token=None, *, remember=False):
        if type(remember) is not bool:
            raise DeepSeekError("密钥保存选项无效", status=400)
        with self.credential_guard:
            self.load_credentials()
            token = self.token if token is None and remember else token
            probe(token)
            self.credential_notice = ""
            if remember and self.credentials is not None:
                try:
                    self.credentials.save(token)
                except KeychainError:
                    self.credential_notice = "钥匙串保存失败。本次连接可用，请解锁钥匙串后重试保存。"
                else:
                    self.saved_token = token
            elif remember:
                self.credential_notice = "当前环境无法使用 macOS 钥匙串，本次连接可用。"
            elif self.saved_token and self.saved_token != token:
                self.credential_notice = "本次使用临时密钥。重启后恢复使用此前存入钥匙串的密钥。"
            self.loaded_keychain = True
            with self.guard:
                self.token = token
            return self.credential_status()

    def forget(self):
        with self.credential_guard:
            self.load_credentials()
            if self.credentials is not None:
                try:
                    self.credentials.forget()
                except KeychainError:
                    raise DeepSeekError("暂时无法删除钥匙串密钥，请解锁后重试", status=503) from None
            self.loaded_keychain = True
            with self.guard:
                self.token = self.saved_token = None
                self.credential_notice = ""
            return self.credential_status()

    def start(self, text):
        if not isinstance(text, str) or not (2 <= len(text.strip()) <= MAX_TEXT):
            raise DeepSeekError(f"请输入 2–{MAX_TEXT} 字的消息", status=400)
        if SECRET.search(text):
            raise DeepSeekError("消息中含有疑似密钥，请先删除", status=400)
        if not self.loaded_keychain:
            with self.credential_guard:
                self.load_credentials()
        with self.guard:
            token = self.token
            if not token_valid(token):
                raise DeepSeekError("请先连接 DeepSeek", status=401)
            if self.current.get("state") == "running":
                raise DeepSeekError("已有一条消息正在研判", status=409)
            now = time.monotonic()
            if now - self.last_started < 4:
                raise DeepSeekError("两次研判请间隔至少 4 秒", status=429)
            self.last_started = now
            key = uuid4().hex
            self.current = {"id":key,"state":"running"}
        try:
            Thread(target=self.run,args=(key,token,text.strip()),name="catalyst-deepseek",daemon=True).start()
        except RuntimeError:
            with self.guard:
                self.current = {"id":key,"state":"error","error":"无法启动研判"}
            raise DeepSeekError("无法启动研判",status=503) from None
        return {"id":key,"state":"running"}

    def run(self, key, token, text):
        try:
            model = interpret(token,text)
            result = recommendations(scrub_model(model,token))
            finished = {"id":key,"state":"done","result":result,"expires":time.monotonic()+MAX_AGE}
        except DeepSeekError as error:
            finished = {"id":key,"state":"error","error":str(error)}
            if error.status == 401:
                with self.credential_guard, self.guard:
                    if self.token == token:
                        self.token = None
                        self.credential_notice = "DeepSeek 拒绝当前密钥，请更换后重新连接。"
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            finished = {"id":key,"state":"error","error":"DeepSeek 推荐暂未完成，请稍后再试"}
        with self.guard:
            if self.current.get("id") == key:
                self.current = finished

    def status(self, db, key):
        with self.credential_guard:
            self.load_credentials()
            credentials = self.credential_status()
        with self.guard:
            current = self.current if key and self.current.get("id") == key else {}
            if current.get("expires", float("inf")) <= time.monotonic():
                self.current = {}
                current = {}
            job = {name:value for name,value in current.items() if name in {"id","state","result","error"}}
        today = clock().date().isoformat()
        watched = {row["symbol"] for row in (read_pool(db,self.excluded(),target=today) or {}).get("stocks",())}
        saved = [visible_note(db,note,watched,today) for note in saved_notes(db)]
        return {**credentials, "workflow":"model-first", "flowVersion":2, "watchUncapped":False,
                "day":today, "job":job or None, "saved":[note for note in saved if note["stocks"]]}

    def confirm(self, db, key, selected, now=clock, *, intent=None):
        if intent is None:
            return self.confirm_legacy(db,key,selected,now)
        if intent not in {"watch","catalyst"} or not isinstance(key,str) or not key:
            raise DeepSeekError("请选择研判的入池去向",status=400)
        with self.guard:
            current = self.current
            if current.get("id")!=key or current.get("state")!="done" or current["expires"]<=time.monotonic():
                raise DeepSeekError("研判预览已过期，请重新研判",status=409)
            result = current["result"]
        observed = now()
        today = observed.date().isoformat()
        chosen = selected_recommendations(result,selected)
        excluded = self.excluded()
        day, stocks = verified_stocks(db,result,chosen,excluded,observed)
        live = {}
        if intent=="watch":
            live = watch_quotes(db,today,stocks)
            if live:
                day, stocks = verified_stocks(db,result,chosen,excluded,observed,quotes_live=live)
        wanted_history = [row for row in stocks if not pool_reason(row,result["impact"])] if intent=="catalyst" else []
        validation = (local_history(today,day or today,wanted_history) if intent=="catalyst" or trading_day(db,today) is None
                      else {"dates":[],"history":{}})
        for row in stocks:
            model = result["stocks"][row["entry"]]
            row.update(reason=text_field(model.get("reason"),200),verify=text_field(model.get("verify"),180))
            history = validation["history"].get(row["symbol"])
            if history:
                row.update(history=history,core=core_quality(history,row["symbol"]))

        with db:
            db.execute("BEGIN IMMEDIATE")
            committed = now()
            if committed.date() != observed.date():
                raise DeepSeekError("交易日日期已切换，请重新确认",status=409)
            target = target_day(db,committed,validation["dates"]) if intent=="catalyst" else None
            stamp = committed.isoformat(timespec="seconds")
            existing = read_note(db,key)
            if intent=="watch" and existing:
                prior_entries = {row.get("entry",idx):row for idx,row in enumerate(existing["stocks"])}
                if any((old:=prior_entries.get(row["entry"])) and (old.get("removedAt") or old.get("symbol")!=row["symbol"]) for row in stocks):
                    key = f"{key}:watch:{today}"
                    existing = read_note(db,key)
            if target and existing and existing.get("targetDay") not in (None,target):
                key = f"{key}:{target}"
                existing = read_note(db,key)
            note = existing or {"id":key,"targetDay":None,"approvedAt":stamp,"archiveDay":day,"impact":result["impact"],
                                "topics":result["topics"],"summary":text_field(result.get("summary")),"stocks":[],"explicitFlows":True}
            entries = {row.get("entry",index):row for index,row in enumerate(note["stocks"])}
            existing_queue = queued_symbols(db,target) if target else set()
            for row in stocks:
                old = entries.get(row["entry"],{})
                same_symbol = old.get("symbol")==row["symbol"]
                if intent=="watch":
                    watch_row(db,note,row,excluded,committed,live.get(row["symbol"]),validation["dates"])
                    if same_symbol and old.get("queuedAt"):
                        row = {**old,**{name:row[name] for name in ("watchDay","watchError","watchAttemptDay") if name in row}}
                else:
                    if same_symbol:
                        row = {**old,**row}
                    queue_stock(note,row,target,stamp,existing_queue)
                row.pop("removedAt",None)
                entries[row["entry"]] = row
            note["stocks"] = list(entries.values())
            save_note(db,note)
            watched = {row["symbol"] for row in (read_pool(db,excluded,target=committed.date().isoformat()) or {}).get("stocks",())}
        return visible_note(db,note,watched,committed.date().isoformat())

    def action(self, db, key, entry, action, now=clock):
        if not isinstance(key,str) or type(entry) is not int or action not in {"watch","unwatch","remove","queue"}:
            raise DeepSeekError("研判记录操作无效",status=400)
        def find(note):
            return next((row for index,row in enumerate(note["stocks"]) if row.get("entry",index)==entry and not row.get("removedAt")),None) if note else None

        observed = now()
        today = observed.date().isoformat()
        prior = read_note(db,key)
        row = find(prior)
        if not row:
            raise DeepSeekError("研判标的已移除或不存在",status=404)
        live = watch_quotes(db,today,[row]) if action=="watch" else {}
        verification = local_history(today,prior.get("archiveDay") or today,[]) if action=="watch" and trading_day(db,today) is None else {}
        if action == "queue" and not target_day(db, observed, (), next_only=True):
            verification = local_history(today,prior.get("archiveDay") or today,[])
        excluded = self.excluded()
        with db:
            db.execute("BEGIN IMMEDIATE")
            note = read_note(db,key)
            row = find(note)
            if not row:
                raise DeepSeekError("研判标的已移除或不存在",status=404)
            committed = now()
            if committed.date() != observed.date():
                raise DeepSeekError("交易日日期已切换，请重新确认",status=409)
            if action == "queue":
                target = target_day(db, committed, verification.get("dates", ()), next_only=True)
                if not target or state(db,target,"lock"):
                    raise DeepSeekError("下一交易日尚未核验或已锁池",status=409)
                if row["code"] in excluded:
                    raise DeepSeekError("该股已在排除名单",status=409)
                dest, selected = note, row
                stamp = committed.isoformat(timespec="seconds")
                if note.get("targetDay") not in (None,target):
                    child_key = f"{key}:queue:{entry}:{target}"
                    dest = read_note(db,child_key)
                    if dest is None:
                        selected = {k:v for k,v in row.items() if k not in {"queuedAt","nextQueueDay","queueNote"}}
                        dest = {**note,"id":child_key,"approvedAt":stamp,"explicitFlows":True,
                                "queueOrigin":key,"stocks":[selected]}
                    else:
                        selected = dest["stocks"][0]
                queue_stock(dest,selected,target,stamp,queued_symbols(db,target))
                if selected.get("queueError"):
                    raise DeepSeekError(selected["queueError"],status=409)
                if dest is not note:
                    save_note(db,dest)
                    row.update(nextQueueDay=target,queueNote=dest["id"])
            elif action=="watch":
                item = {"id":0,"name":row["name"],"relationship":row["association"],"impact":row.get("impact",note["impact"])}
                _, checks = verified_stocks(db,{**note,"stocks":[item]},[{"id":0,"code":row["code"]}],excluded,
                                            committed,quotes_live=live)
                candidate = {**row,**{name:checks[0][name] for name in ("archiveStatus","assessment")}}
                watch_row(db,note,candidate,excluded,committed,live.get(row["symbol"]),verification.get("dates",()))
                row.update({name:candidate[name] for name in ("watchDay","watchError","watchAttemptDay") if name in candidate})
            else:
                undo_special_watch(db,today,row["symbol"],key)
                row.pop("watchDay",None)
                row.pop("watchError",None)
                row.pop("watchAttemptDay",None)
                if action=="remove":
                    row["removedAt"] = committed.isoformat(timespec="seconds")
                    if row.get("queueNote") and (child := read_note(db,row["queueNote"])):
                        child["stocks"][0]["removedAt"] = row["removedAt"]
                        save_note(db,child)
            save_note(db,note)
            watched = {row["symbol"] for row in (read_pool(db,excluded,target=today) or {}).get("stocks",())}
        return visible_note(db,note,watched,today)

    def confirm_legacy(self, db, key, selected, now):
        if not isinstance(key,str) or not key:
            raise DeepSeekError("缺少研判标识",status=400)
        saved = db.execute("SELECT payload FROM catalyst_personal WHERE id=?", (key,)).fetchone()
        if saved:
            return json.loads(saved[0])
        with self.guard:
            current = self.current
            if current.get("id")!=key or current.get("state")!="done" or current["expires"]<=time.monotonic():
                raise DeepSeekError("研判预览已过期，请重新研判", status=409)
            result = current["result"]
        observed = now()
        selection = selected_recommendations(result,selected)
        day, stocks = verified_stocks(db,result,selection,self.excluded(),observed)
        eligible = [row for row in stocks if row["archiveStatus"]=="matched" and row["impact"]=="positive"]
        validated = local_history(observed.date().isoformat(),day or observed.date().isoformat(),eligible)
        for row in stocks:
            history = validated["history"].get(row["symbol"]) if row in eligible else None
            row.update(history=history,core=core_quality(history,row["symbol"]) if history else None)
        with db:
            db.execute("BEGIN IMMEDIATE")
            committed = now()
            target = target_day(db,committed,validated["dates"])
            stamp = committed.isoformat(timespec="seconds")
            note = {"id":key,"targetDay":target,"approvedAt":stamp,"archiveDay":day,"impact":result["impact"],
                    "topics":result["topics"],"stocks":stocks}
            db.execute("""INSERT INTO catalyst_personal VALUES(?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                       (key,target,stamp,dump(note)))
            raw, = db.execute("SELECT payload FROM catalyst_personal WHERE id=?", (key,)).fetchone()
        return json.loads(raw)
