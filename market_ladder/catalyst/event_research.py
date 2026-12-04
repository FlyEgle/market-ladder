"""Point-in-time research cards from disclosures, named leads and overseas evidence."""

import datetime as dt
from hashlib import sha256
import json
from pathlib import Path
import re
import unicodedata
from zoneinfo import ZoneInfo

from market_ladder.catalyst.funnel import NEWS_DIGEST, headline_topics
from market_ladder.catalyst.parsers import CONTROL, PROCEDURAL, TERMINATED, control_stage, risk_kind
from market_ladder.catalyst.store import archived
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.event_research import us_close_time
from market_ladder.feeds.market import market_board, risky_name
from market_ladder.review.universe import active, cached_rows, metadata

TOPICS = r"光刻机|算力租赁|抗量子(?:密码)?|固态电池|光模块|商业航天|大模型安全|电子特气"
DENIED = re.compile(rf"(?:不涉及|未开展|未从事|尚未开展|不会从事|未涉及|不从事)(?:任何)?(?:相关)?(?:的)?({TOPICS})")
MATERIAL = re.compile(r"组建|控股|控制权|实控人|重组|收购|转让|中标|合同|订单|增持|回购注销|业绩预增|业绩预告|复牌|终止|澄清")
US_TZ = ZoneInfo("America/New_York")
CLARIFICATION = re.compile(r"澄清|辟谣|回应")
NO_BUSINESS = re.compile(r"(?:不涉及|未涉及|未开展|不从事|未从事|没有开展|无相关).{0,32}(?:业务|产品|合作|订单|产能|项目)")
HARM = re.compile(r"受损|损失|下滑|承压|受影响|被吞|计提|败诉|被判|被冻|判赔|赔偿|冻结|风险|诉讼|仲裁")
GROUP = r"[\u4e00-\u9fff]{2,30}?集团有限公司"


def text_key(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value)).casefold()


def review_notice(title, original=""):
    body = re.sub(r"\s+", "", original)
    denied = sorted(set(DENIED.findall(title + "。" + body)))
    if denied:
        return {"kind": "题材澄清", "status": "risk", "denyTopics": denied, "subject": "、".join(denied),
                "note": "公司披露否认相关业务，请撤销相应题材关联"}
    if kind := risk_kind(title):
        return {"kind": kind, "status": "risk", "note": "原文披露终止、取消或解除事项" if kind == "终止事项"
                else "关联交易或公告进入监管核查或风险观察"}
    if CONTROL.search(title):
        owned = re.search(rf"(?:直接|间接)?持有的({GROUP})", body)
        moved = re.search(rf"(?:归入|划入|组建|成立)[，：:]?({GROUP})", body)
        national = re.search(rf"(中国{GROUP})(?:[（(][^）)]{{1,35}}[）)])?的?工商登记", body)
        named = moved or owned or national
        subject = re.sub(r"^(?:(?:直接|间接)?持有的|将|向|由|拟|所)+", "", named[1]) if named else ""
        if re.search(r"股权|持有|无偿|划转|登记|通过|拟由", subject):
            subject = ""
        stage = control_stage(title, body)
        note = ("原文确认托管安排，无偿划转或控制权交割仍待法定程序" if "托管" in body and stage != "完成过户复牌"
                else f"控制权交易阶段 · {stage}")
        return {"kind": "控制权进展", "status": "verified" if stage == "完成过户复牌" else "pending",
                "subject": subject, "stage": stage, "note": note}
    return None


def issuer_names(session, excluded):
    names = {}
    catalog = dict(session.get("securityNames", {}))
    catalog.update({symbol: quote.get("name", "") for symbol, quote in
                    (session.get("marketQuotes") or session.get("observationQuotes", {})).items()})
    for symbol, name in catalog.items():
        code = symbol[2:]
        if market_board(symbol) and code not in excluded and not risky_name(name) and len(name) >= 3:
            names.setdefault(name, []).append(symbol)
    return {name: symbols[0] for name, symbols in names.items() if len(symbols) == 1}


def research_archive(db, source_day):
    session = archived(db, source_day.isoformat())
    filename = db.execute("PRAGMA database_list").fetchone()[2]
    if filename:
        source = Path(filename).parent / "provider" / f"bao-master-{source_day}.json"
        securities = metadata(cached_rows(source))
        session["securityNames"] = {symbol: securities[symbol].get("code_name", "")
                                    for symbol in active(securities, source_day)}
    return session


def named_issuer(title, names):
    normalized = unicodedata.normalize("NFKC", title)
    # Restrict title matching to the named subject. A name elsewhere in a headline can be a peer or counterparty.
    head = re.split(r"[:：，。]", normalized, maxsplit=1)[0].lstrip("【「")
    for length in range(min(len(head), 16), 2, -1):
        if (name := head[:length]) in names:
            return names[name], name
    return None


def legal_risk_issuer(title, names, *, clarification=False):
    if issuer := named_issuer(title, names):
        return issuer
    if not (clarification or risk_kind(title)):
        return None
    _, *clauses = re.split(r"[,，]", title)
    affected = {issuer for clause in clauses if (NO_BUSINESS.search(clause) if clarification else HARM.search(clause))
                and (issuer := named_issuer(clause.strip(), names))}
    return next(iter(affected)) if len(affected) == 1 else None


def cls_clarification(title, body):
    if not CLARIFICATION.search(title):
        return None
    denied = sorted(set(DENIED.findall(title + "。" + re.sub(r"\s+", "", body))))
    repudiated = re.search(r"辟谣|澄清.{0,20}(?:传闻|消息|报道|不实|失实)|(?:传闻|消息|报道).{0,12}不实", title)
    if not denied and not (repudiated or NO_BUSINESS.search(title + "。" + body)):
        return None
    return {"kind": "题材澄清", "status": "risk", "denyTopics": denied, "topicScoped": True,
            "note": "财联社转述澄清，待核验公司原文"}



def ifind_leads(db, key, names):
    leads = {}
    for raw, in db.execute("SELECT payload FROM catalyst_scan WHERE trade_day=? AND source='ifind' ORDER BY stamp", (key,)):
        for row in json.loads(raw).get("rows", []):
            title = row["title"]
            if NEWS_DIGEST.search(title):
                continue
            issuer = legal_risk_issuer(title, names)
            kind = risk_kind(title)
            # Exchange-led phrasing is allowed to name its explicit recipient.
            if kind == "监管问询" and not issuer:
                match = re.search(r"(?:交易所|上交所|深交所)(?:向|对|就)(.{3,28}?)(?:下发|发出|发送|发来|重组|收购)", title)
                issuer = named_issuer(match[1], names) if match else None
            if kind and not issuer and re.search(r"[!！]", title):
                issuer = named_issuer(re.split(r"[!！]", title, maxsplit=1)[1], names)
            topics = headline_topics(title)
            if not (issuer and (MATERIAL.search(title) or DENIED.search(title) or kind) or topics):
                continue
            stocks = {issuer[0]: issuer[1]} if issuer else {}
            identity = text_key(title)
            leads.setdefault(identity, {"source": "ifind", "publisher": row.get("source"), "title": title,
                "id": identity, "url": row.get("url", ""), "published": row.get("published"),
                "precision": row.get("precision", "unknown"), "seen": row["seen"], "stocks": stocks, "topics": topics,
                "review": {"kind": kind or ("题材澄清" if DENIED.search(title) else "媒体事件"),
                           "status": "risk" if kind and issuer else "lead",
                           "note": "媒体报道风险，待核验交易所或公司原文" if kind else "媒体线索，待核验原文"}})
    return list(leads.values())


def event_key(item):
    return item["source"], item.get("id") or text_key(item["title"])


def regulatory_subject(stocks, title):
    for symbol, name in stocks.items():
        if name and (title.lstrip("【「").startswith(name)
                     or re.search(r"(?:向|对|就)" + re.escape(name) + r".{0,15}(?:下发|发出|问询|收购|购买|资产|重组)", title)):
            return symbol
    return None


def risk_symbols(item):
    kind = (item.get("review") or {}).get("kind") or risk_kind(item["title"])
    stocks = item.get("stocks", {})
    if kind == "监管问询" and item["source"] != "cninfo":
        # A media story may tag both the subject of the letter and a transaction counterparty.
        recipient = regulatory_subject(stocks, item["title"])
        return {recipient} if recipient else set(stocks) if len(stocks)==1 else set()
    if item["source"] in {"cls", "ifind"} and len(stocks) > 1 and kind:
        issuer = legal_risk_issuer(item["title"], {name: symbol for symbol, name in stocks.items() if name},
                                   clarification=kind == "题材澄清")
        return {issuer[0]} if issuer else set()
    return set(stocks)


def evidence_status(item):
    review, proof = item.get("review") or {}, item.get("proof") or {}
    if review.get("status") == "risk" or item.get("risk") or risk_kind(item["title"]):
        if item["source"] == "cninfo" or risk_symbols(item):
            return "risk"
        if review.get("status") == "risk" or item.get("risk"):
            return None
    # A pending deal can be a verified formal disclosure while its closing remains pending.
    if proof:
        return "verified"
    if review:
        return review["status"]
    if item["source"] == "cninfo" and item.get("checked"):
        return "rejected"
    if (item.get("stocks") and MATERIAL.search(item["title"]) and not PROCEDURAL.search(item["title"])) or item.get("topics"):
        return "lead"
    return None


def evidence(item):
    review = item.get("review") or {}
    return {key: item.get(key) for key in ("source", "id", "publisher", "title", "url", "published", "seen", "precision")} | {
        "note": review.get("note") or (item.get("proof") or {}).get("note"), "kind": review.get("kind")}


def research_identity(item):
    review = item.get("review") or {}
    if review.get("kind") in {"央企组建", "控制权进展"} and review.get("subject"):
        return "reorg:" + text_key(review["subject"])
    issuers = ",".join(sorted(risk_symbols(item) if evidence_status(item) == "risk" else item["stocks"]))
    if issuers and review.get("kind") == "题材澄清":
        return "denial:" + issuers
    if issuers and (review.get("kind") == "监管问询" or risk_kind(item["title"]) == "监管问询"):
        return "inquiry:" + issuers
    if issuers and review.get("kind") == "终止事项":
        stopped = next((topic for topic in ("重组", "收购", "中标", "合同") if topic in item["title"]), "其他")
        return f"terminated:{issuers}:{stopped}"
    title = re.split(r"[：:]", item["title"], maxsplit=1)[-1]
    return issuers + ":" + text_key(title.split("预计", 1)[0])[:70]


def add_target(card, symbol, name, role, note, session, *, evidence_status=None):
    quote = session.get("marketQuotes", {}).get(symbol) or session.get("observationQuotes", {}).get(symbol) or {}
    ranked = quote and {key: quote.get(key) for key in ("close", "amount", "turnover")}
    row = {"symbol": symbol, "name": name, "role": role, "note": note, "quote": ranked or {},
           "quoteDay": session.get("date"), "evidenceStatus": evidence_status}
    previous = card["targets"].get(symbol, {})
    if not previous or role == "直接关联" and previous.get("role") != "直接关联":
        card["targets"][symbol] = row


def collect_research_items(db, key, start, now, cutoff, session, excluded, foreign=()):
    observed = min(now + dt.timedelta(microseconds=1), cutoff)
    items = [item for raw, in db.execute("""SELECT payload FROM catalyst_event
        WHERE published>=? AND published<? AND seen<? ORDER BY published DESC LIMIT 400""",
        (start.date().isoformat(), cutoff.isoformat(), observed.isoformat())) if
        (item := json.loads(raw)).get("precision") == "date" or dt.datetime.fromisoformat(item["published"]) < observed]
    items.extend(row for row in ifind_leads(db, key, issuer_names(session, excluded))
                 if dt.datetime.fromisoformat(row["seen"]) < observed and (
                     not row.get("published") or row["precision"] != "time" or dt.datetime.fromisoformat(row["published"]) < observed))
    return [*items, *foreign]


def research_cards(db, key, start, now, cutoff, session, excluded, us=None, *, items=None, outcomes=None, rejections=()):
    items = items if items is not None else collect_research_items(
        db, key, start, now, cutoff, session, excluded, list(us_events(us or {}, cutoff)))
    routed = (outcomes or {}).get("routes", {})
    mapped = (outcomes or {}).get("mapped", {})
    rejected = {(*event_key(row["event"]), row["symbol"]) for row in rejections if row["event"]["source"] == "cninfo"}
    cards, issuer_originals, issuer_inquiries = {}, {}, {}
    for item in sorted(items, key=lambda item: (item["source"] not in {"sasac", "cninfo", "us-ir", "overseas"},
                                               evidence_status(item) != "risk")):
        if item["source"] in {"cls", "ifind"} and NEWS_DIGEST.search(item["title"]):
            continue
        review, proof = item.get("review") or {}, item.get("proof") or {}
        status = evidence_status(item)
        if not status:
            continue
        risk_codes = risk_symbols(item) if status == "risk" else set()
        item_key = event_key(item)
        visible_stocks = {symbol: name for symbol, name in item["stocks"].items()
                          if status == "risk" or (*item_key, symbol) not in rejected}
        if item["stocks"] and not visible_stocks:
            continue
        code = next(iter(risk_codes or visible_stocks), "")
        flagged = {issuer_inquiries[symbol] for symbol in item["stocks"] if symbol in issuer_inquiries}
        if status != "risk" and flagged and re.search(r"购买|收购|受让|并购|重组|控制权|股权", item["title"]):
            if all(symbol in issuer_inquiries for symbol in item["stocks"]):
                for inquiry in flagged:
                    cards[inquiry]["evidence"].append(evidence(item))
                continue

        if item["source"] in {"ifind", "cls"}:
            options = [(kind, identity) for (issuer, kind), identity in issuer_originals.items() if code == issuer]
            comparable = {"重大合同或中标": r"中标|合同|订单", "并购或控制权取得": r"收购|受让|控股|控制权",
                          "资产重估或转让增利": r"出售|转让", "业绩超预期": r"业绩|净利润"}
            matching = next((identity for kind, identity in options if review.get("kind") == kind
                             and kind in {"终止事项", "题材澄清", "监管问询"}
                             or kind == "题材澄清" and re.search(r"停牌|复牌|核查|澄清", item["title"])
                             or CONTROL.search(item["title"]) and kind == "控制权进展"
                             or kind == proof.get("kind")
                             or (status != "risk" and kind in comparable
                                 and re.search(comparable[kind], item["title"]))), None)
            if matching:
                cards[matching]["evidence"].append(evidence(item))
                continue
        kind = review.get("kind") or proof.get("kind") or risk_kind(item["title"]) or ("官方风险公告" if status == "risk" else "公司公告" if status == "rejected" else "媒体事件")
        identity = research_identity(item)
        title = (review["subject"] + "：控制权与重组进展"
                 if identity.startswith("reorg:") and not item.get("proof") else item["title"])
        title_priority = (item["source"] == "cninfo", "复牌" in item["title"] and bool(review.get("denyTopics")),
                          str(item.get("published") or ""))
        card = cards.setdefault(identity, {"id": sha256(identity.encode()).hexdigest()[:16], "title": title,
            "kind": kind, "status": status, "targets": {}, "evidence": [], "relative": item.get("relative"),
            "denyTopics": [], "titlePriority": title_priority, "stage": proof.get("stage") or review.get("stage")})
        if kind == "监管问询":
            for symbol in risk_codes:
                issuer_inquiries[symbol] = identity
        if title_priority > card["titlePriority"]:
            card.update(title=title, titlePriority=title_priority)
        card["evidence"].append(evidence(item))
        if item.get("marketEvidence"):
            card["evidence"].append(evidence(item["marketEvidence"]))
        card["denyTopics"].extend(review.get("denyTopics", []))
        targets = [(symbol, name, "直接关联" if item["source"] == "cninfo" else "媒体点名")
                   for symbol, name in visible_stocks.items() if not risk_codes or symbol in risk_codes]
        if mapping := mapped.get(event_key(item)):
            card.update(board=mapping["board"], market=mapping["market"])
            targets.extend((symbol, name, "媒体点名" if explicit else "板块核心")
                           for symbol, (name, explicit) in mapping["links"].items() if symbol not in item["stocks"] and (*item_key, symbol) not in rejected)
        for symbol, name, role in targets:
            if not market_board(symbol) or symbol[2:] in excluded or risky_name(name):
                continue
            if item["source"] == "cninfo":
                issuer_originals[(symbol, kind)] = identity
                if proof.get("kind"):
                    issuer_originals[(symbol, proof["kind"])] = identity
            route = routed.get((*event_key(item), symbol), {})
            note = (route.get("reason") or item.get("rejectionReason") or review.get("note") or
                    proof.get("note") or "查看公告原文或结构化媒体关联")
            state = "risk" if status == "risk" else route.get("route") or ("rejection" if status == "rejected" else "lead")
            add_target(card, symbol, name, role, note, session, evidence_status=state)
        if item.get("topics"):
            card["topics"] = item["topics"]

    compact = []
    for card in cards.values():
        card["targets"] = list(card["targets"].values())
        card["denyTopics"] = sorted(set(card["denyTopics"]))
        card["evidence"] = sorted(card["evidence"], key=lambda row: (
            row["source"] == "cninfo", str(row.get("published") or row.get("seen") or "")), reverse=True)[:5]
        card.pop("titlePriority")
        # Unmapped thematic events still carry their own source evidence.
        if card["targets"] or card.get("topics") or card["kind"] == "央企组建":
            compact.append(card)

    def rank(card):
        states = {row["evidenceStatus"] for row in card["targets"]}
        return ("candidate" not in states, not bool(card.get("board")), card["status"] != "verified", -len(card["evidence"]))

    main = sorted((card for card in compact if card["status"] != "risk"), key=rank)
    risks = sorted((card for card in compact if card["status"] == "risk"),
                   key=lambda card: (not bool(card["denyTopics"]), card["kind"] != "监管问询",
                                     -len(card["evidence"])))
    return main + risks


def us_events(data, cutoff):
    for row in data.get("rows", ()):
        if row["symbol"] != "SMH" or row["stale"] or row["relative"] < 1 or row["change"] < .5:
            continue
        previous_day = dt.date.fromisoformat(row["previous"])
        previous_close = dt.datetime.combine(previous_day, us_close_time(previous_day), US_TZ)
        close = dt.datetime.fromisoformat(row["closeAt"])
        for release in data.get("releases", ()):
            published = dt.datetime.fromisoformat(release["published"])
            if previous_close < published <= close and dt.datetime.fromisoformat(release["seen"]) < cutoff:
                note = f"SMH 同交易日较 SPY 强 {row['relative']:.2f} 个百分点"
                yield {**release, "relative": row["relative"], "proof": {"kind": "隔夜公告与板块共振", "theme": True, "note": note},
                       "marketEvidence": {"source": "us-sectors", "publisher": row.get("provider"), "title": note,
                           "url": row.get("url"), "published": row["closeAt"], "precision": "time",
                           "seen": release["seen"], "review": {"note": "按常规收盘价比较同一美股交易日"}}}
