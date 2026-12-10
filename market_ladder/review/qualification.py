"""As-of, read-only research cards for the curated trend ladder."""
import datetime as dt
import json
from functools import lru_cache
from pathlib import Path
from statistics import mean

from market_ladder.paths import CONFIG_DIR
from market_ladder.feeds.qualification_obs import effective_confirmation, manual_levels, summary
from market_ladder.review.curated import load_baskets
from market_ladder.review.ledger_history import next_weekday
from market_ladder.review.qualification_funding import Funding, number


def _read(path, default=None):
    if not path.is_file():
        return {} if default is None else default
    return json.loads(path.read_text(encoding="utf-8-sig"))


def item(key, label, passed, value=None, unit="", rule="", reason=""):
    return {"key":key, "label":label, "status":"UNKNOWN" if passed is None else "PASS" if passed else "FAIL",
            "value":value, "unit":unit, "rule":rule, "reason":reason}


def _all_checks(checks):
    states = [c["status"] for c in checks]
    return "UNKNOWN" if "UNKNOWN" in states else "FAIL" if "FAIL" in states else "PASS"


def _aggregate(checks, required=None):
    if required is None or any(c["status"]=="UNKNOWN" for c in checks):
        return _all_checks(checks)
    return "PASS" if sum(c["status"]=="PASS" for c in checks)>=required else "FAIL"


def suspensions(items):
    registry = {}
    for row in items:
        if row.get("status") != "VERIFIED":
            continue
        try:
            since=dt.date.fromisoformat(row["since"]).isoformat()
            until=dt.date.fromisoformat(row["until"]).isoformat() if row.get("until") else None
            code=row["code"].lower().replace(".", "")
            if code.endswith(("sh","sz")):
                code=code[-2:]+code[:-2]
            registry.setdefault(code,[]).append((since,until))
        except (ValueError,KeyError,TypeError,AttributeError):
            continue
    return registry


class History:
    def __init__(self, db, day, symbols, evidence):
        self.days=[r[0] for r in db.execute("""SELECT day FROM sprite_sessions WHERE day<=?1
            UNION SELECT DISTINCT day FROM market_daily_quotes WHERE day<=?1
            UNION SELECT day FROM session WHERE day<=?1 ORDER BY day""",(day,))]
        self.positions={d:i for i,d in enumerate(self.days)}
        official=[r[0] for r in db.execute("SELECT day FROM sprite_sessions WHERE day<=? ORDER BY day",(day,))]
        edges=set(zip(official,official[1:]))
        edges.update(db.execute("SELECT source_day,target_day FROM observation_pool WHERE target_day<=?",(day,)))
        self.gaps={second for first,second in zip(self.days,self.days[1:])
                   if (first,second) not in edges and next_weekday(first)!=second}
        positions=self.positions
        self.bars, self.stops = {}, suspensions(evidence.get("suspensions",[]))
        self.nontrading=set()
        for symbol in symbols:
            for d,close,prev,amount in db.execute("""SELECT day,close,previous,amount FROM market_daily_quotes
                    WHERE symbol=? AND day<=?""",(symbol,day)):
                if number(amount) is not None and amount<=0:
                    self.nontrading.add((symbol,d))
                if all(number(v) is not None and v>0 for v in (close,prev,amount)):
                    self.bars[symbol,d]=(close,prev,amount)
            # Fill missing daily factors using one as-of adjusted series. Never chain
            # absolute prices from different adjustment bases or across a missing session.
            historic=db.execute("""SELECT json_extract(payload,'$.day') FROM detail WHERE day<=? AND symbol=?
                AND json_array_length(payload,'$.day')>0 ORDER BY day DESC LIMIT 1""",(day,symbol)).fetchone()
            candles=json.loads(historic[0]) if historic else []
            for prev,bar in zip(candles,candles[1:]):
                if not isinstance(prev,list) or not isinstance(bar,list) or len(prev)<5 or len(bar)<6:
                    continue
                d=bar[0]
                if d not in positions or d in self.gaps or positions.get(prev[0])!=positions[d]-1:
                    continue
                values=(bar[4],prev[4],bar[5])
                if all(number(v) is not None and v>0 for v in values):
                    self.bars.setdefault((symbol,d),values)
        for symbol,d in list(self.bars):
            if (symbol,d) in self.nontrading or self.suspended(symbol,d):
                del self.bars[symbol,d]

    def suspended(self,symbol,d):
        return any(a<=d and (b is None or d<=b) for a,b in self.stops.get(symbol,()))

    def trend(self,symbol,day,ma):
        end=self.positions[day]+1
        n=max(ma["fast"], ma["slow"]+max(ma["slopeLookback"],ma["holdDays"]-1))
        factors=[]
        for d in self.days[max(0,end-n):end]:
            if d in self.gaps:
                factors=[]
            bar=self.bars.get((symbol,d))
            if not bar:
                factors=[]
                continue
            factors.append(bar[0]/bar[1])
        if len(factors)<max(ma["slow"],ma["fast"]):
            return None
        # The last close is the numeraire. Earlier adjusted prices derive only
        # from observed close / exchange reference-close factors through 'day'.
        prices=[1.]
        for f in reversed(factors[1:]):
            prices.append(prices[-1]/f)
        def avg(period,lag=0):
            segment=prices[lag:lag+period]
            return mean(segment) if len(segment)==period else None
        slow,fast=avg(ma["slow"]),avg(ma["fast"])
        above=prices[0]>=slow
        old=avg(ma["slow"],ma["slopeLookback"])
        held=None if old is None or len(prices)<ma["slow"]+ma["holdDays"]-1 else (
            slow>=old and all(prices[i]>=avg(ma["slow"],i) for i in range(ma["holdDays"])))
        return {"above":above,"early":above or fast>=slow,"strong":above and fast>=slow,
                "bias":100*(prices[0]/slow-1),"fastBias":100*(fast/slow-1),
                "held":held,"jump":100*(factors[-1]-1)}


def growth_evidence(history,day,evidence,rules):
    days=history.days
    size=rules["ma"]["slow"]
    stop=days.index(day)+1
    window=days[max(0,stop-size):stop]
    if any(d in history.gaps for d in window[1:]):
        window=[]
    hits=[]
    coverage=[]
    for symbol in rules["growthIndices"]:
        values=[number(evidence.get(d,{}).get("indexClose",{}).get(symbol)) for d in window]
        coverage.append(f'{symbol} {sum(v is not None and v>0 for v in values)}/{size} 日')
        if len(values)==size and all(v is not None and v>0 for v in values):
            hits.append(values[-1]>=mean(values))
    condition=True if any(hits) else False if hits and len(hits)==len(rules["growthIndices"]) else None
    return item("market","成长指数环境",condition,sum(hits) if hits else None,"只",
                f'任一配置成长指数收盘不低于 MA{size}',f'可核指数 {len(hits)}/{len(rules["growthIndices"])} · '+ '，'.join(coverage))


def evaluate(day,basket,history,funding,rules,trend_for):
    members=funding.members
    count=len(members)
    vals=[(m,trend_for(m["symbol"],day)) for m in members]
    good=[(m,v) for m,v in vals if v is not None]
    full=bool(good) and len(good)==count
    ma=rules["ma"]["slow"]
    status_today=[m["code"] for m in members if history.suspended(m["symbol"],day) or (m["symbol"],day) in history.nontrading]
    missing_today=[m["code"] for m in members if (m["symbol"],day) not in history.bars and m["code"] not in status_today]
    explanation=f'覆盖 {len(good)}/{count} 只核心股'
    if status_today: explanation+=" · 停牌/无成交 "+"、".join(status_today)
    if missing_today: explanation+=" · 当日缺行情 "+"、".join(missing_today)
    if not full and good: explanation+=" · 所列数值仅为已覆盖样本"
    breadth=100*mean(v["above"] for _,v in good) if good else None
    bias=mean(v["bias"] for _,v in good) if good else None
    base=next(l for l in rules["levels"] if l["id"]=="trend")
    items=[item("maBreadth",f'MA{ma} 广度',breadth>=base["breadthPct"] if full else None,breadth,"%",
                f'≥ {base["breadthPct"]}%（{base["label"]}）',explanation),
           item("maBias",f'平均距 MA{ma}',base["minBiasPct"]<=bias<=base["maxBiasPct"] if full else None,bias,"%",
                f'{base["minBiasPct"]}% 至 {base["maxBiasPct"]}%（{base["label"]}）',explanation)]
    day_obs=funding.evidence.get(day,{})
    source=funding.provider(day)
    observed, required, total = funding.coverage(day)
    verified = funding.observation(day, source) is not None
    route = "行业" if funding.leaf else "成员"
    flow_note = f'{source or "来源待核"} · {route}覆盖 {observed}/{required}'
    if funding.leaf and observed:
        code, leader = max(funding.family_rows(day_obs), key=lambda pair: (pair[1]["net"], -pair[1]["rank"]))
        flow_note += f' · 最强 {code.removeprefix("raw:")}，涨跌 {leader["changePct"]:+.2f}%，全榜第 {leader["rank"]} 名'
    if observed and not verified:
        flow_note += " · 所示为已覆盖部分，未参与正式资金判定"
    items.append(item("netToday",route+"当日净流入",True if verified else None,total,"元",
                      "同来源盘后净流入合计",flow_note))
    streak,exact=0,False
    for d in reversed(history.days[:history.days.index(day)+1]):
        observation=funding.observation(d,source)
        if observation is None: break
        if observation["net"]<=rules["funding"]["positiveFloor"]:
            exact=True
            break
        streak+=1
        if d in history.gaps: break
    items.append(item("flowStreak","连续净流入",streak>0 if exact else None,
                      streak if streak or exact else None,"天","按同来源连续有效资金观测计数",
                      ("最近窗口可核" if exact else "之前资金观测缺失，所列为可证下限" if streak else "缺同日、同版本完整资金观测")))
    market=growth_evidence(history,day,funding.evidence,rules)
    items.append(market)
    down=day_obs.get("marketDown")
    measured=(day_obs.get("observationKind")=="LIVE_OBSERVATION" and day_obs.get("snapshotId") and type(down) is bool)
    market_regime=item("marketRegime","市场阶段",not down if measured else None,
                       (day_obs.get("cycle") or ("单边下跌" if down else "未触发单边下跌")) if measured else None,"",
                       "同日市场环境未触发单边下跌","需已核验的市场阶段观测")
    items.append(market_regime)
    levels=[]
    for level in rules["levels"]:
        typ,label=level["id"],level["label"]
        if typ in ("watch","strict"):
            passed,value,note=funding.basic(day,level)
            unit="元" if funding.leaf else "%"
            criterion=(f'最强细分净流入 ≥ {level["leafMinNet"]:,} 元，行业排名 ≤ {rules["funding"]["leafRankMax"]}' if funding.leaf
                       else f'最强节点资金强度 ≥ P{level["quantile"]*100:g}，标定 {rules["funding"]["calibrationDays"]} 日')
            check=item(typ+"Flow",label+" 资金结构",passed,value,unit,criterion,note)
            items.append(check); levels.append({"label":label,"status":check["status"],"checks":[check]})
            continue
        checks=[]
        win=level["flowWindow"]
        rows=funding.window(day,win)
        complete=len(rows)==win and all(rows)
        pos=sum(r["net"]>rules["funding"]["positiveFloor"] for r in rows if r) if complete else None
        flow=pos>=level["flowDays"] and rows[-1]["net"]>rules["funding"]["positiveFloor"] if complete else None
        checks.append(item(typ+"Flow",label+" 资金持续性",flow,pos,"天",f'近 {win} 日 ≥ {level["flowDays"]} 日净流入且最新日为正',
                           f'有同口径资金观测 {sum(bool(r) for r in rows)}/{win} 日'))
        valid=full and count>=level["minMembers"]
        strong=sum(v["early" if typ=="early" else "strong"] for _,v in good)
        if typ=="early":
            trend=strong>0
        elif typ=="trend":
            trend=bool(good) and bias>=0 and mean(v["fastBias"] for _,v in good)>=0
        else:
            covered_held=[v["held"] for _,v in good if v["held"] is not None]
            held=100*mean(covered_held) if covered_held else None
            trend=held>=level["trendPct"] if valid and len(covered_held)==count else None
        trend_value=held if typ=="technical" else bias if typ=="trend" else strong
        trend_rule={"early":f'代表股收盘或 MA{rules["ma"]["fast"]} 达 MA{ma}',
                    "trend":f'平均价格、短均线均达 MA{ma}',
                    "technical":f'≥ {level.get("trendPct","")}%，MA{ma} 上行且守住 {rules["ma"]["holdDays"]} 日'}[typ]
        checks.append(item(typ+"Trend",label+" 趋势",trend if valid else None,trend_value,"只" if typ=="early" else "%",trend_rule,explanation))
        nodes=len({m["node"] for m,v in good if v["strong"]})
        breadth_pass=(breadth>=level["breadthPct"] and strong>=level["minStrong"] and
                      ("minStrongNodes" not in level or nodes>=level["minStrongNodes"])) if valid else None
        checks.append(item(typ+"Breadth",label+" 广度共振",breadth_pass,breadth,"%",
                           f'广度 ≥ {level["breadthPct"]}%，强股 ≥ {level["minStrong"]} 只'
                           +(f'，业务节点 ≥ {level["minStrongNodes"]}' if "minStrongNodes" in level else ""),
                           f'实测强股 {strong} 只 / {nodes} 个强节点 · {explanation}' if good else explanation))
        jump=max((v["jump"] for _,v in good),default=None)
        checks.append(item(typ+"Position",label+" 位置",level["minBiasPct"]<=bias<=level["maxBiasPct"] and
                           jump<=level["maxJumpPct"] if valid else None,bias,"%",
                           f'偏离在 {level["minBiasPct"]}% 至 {level["maxBiasPct"]}%，单日涨幅 ≤ {level["maxJumpPct"]}%',
                           (f'最大单日涨幅 {jump:.2f}% · ' if jump is not None else '')+explanation))
        if typ=="technical":
            current=funding.observation(day,source)
            rank=current["strongest"]["rank"] if current and funding.leaf else None
            checks.append(item("marketRank","全市场行业资金排名",rank<=level["rankMax"] if rank is not None else None,
                               rank,"名",f'原始行业榜 ≤ {level["rankMax"]} 名',
                               "成员路径尚无全市场可比排名" if not funding.leaf else "需同日完整行业榜"))
        group=_aggregate(checks,level.get("minChecks"))
        guard=market_regime if typ=="early" else market
        evidence=checks+[guard]
        total=_all_checks([guard,{"status":group}])
        items.extend(checks); levels.append({"label":label,"status":total,"checks":evidence})
    return levels,items


def validate_rules(rules):
    def ensure(condition, field):
        if not condition:
            raise ValueError(f"资格规则配置无效 · {field}")

    def positive_counts(record, fields):
        for field in fields:
            ensure(type(record[field]) is int and record[field]>0,field)
    try:
        ensure(isinstance(rules["version"], str) and rules["version"].strip(), "version")
        ma,core,funding=rules["ma"],rules["core"],rules["funding"]
        positive_counts(ma,("fast","slow","holdDays","slopeLookback"))
        positive_counts(core,("min","max","minNodes"))
        ensure(core["min"]<=core["max"],"core.min / max")
        positive_counts(funding,("calibrationDays","persistentDays","strictWindow","minNodes","leafRankMax"))
        ensure(funding["persistentDays"]<=funding["strictWindow"],"persistentDays")
        ensure(number(funding["positiveFloor"]) is not None,"positiveFloor")
        for field in ("memberMajorityPct","maxConcentrationPct"):
            ensure(number(funding[field]) is not None and 0<=funding[field]<=100,field)
        levels=rules["levels"]
        ensure([r["id"] for r in levels]==["watch","strict","early","trend","technical"],"levels.id")
        ensure(len({r["label"] for r in levels})==len(levels),"levels.label")
        for level in levels:
            if "quantile" in level:
                ensure(number(level["quantile"]) is not None and 0<=level["quantile"]<=1,"quantile")
                ensure(number(level["leafMinNet"]) is not None and level["leafMinNet"]>=0,"leafMinNet")
            else:
                positive_counts(level,("minMembers","flowWindow","flowDays","minStrong"))
                ensure(level["flowDays"]<=level["flowWindow"],"flowDays")
                ensure(all(number(level[k]) is not None for k in ("minBiasPct","maxBiasPct","maxJumpPct","breadthPct")),
                       "bias / breadth / jump")
                ensure(level["minBiasPct"]<=level["maxBiasPct"] and 0<=level["breadthPct"]<=100,
                       "bias / breadth")
                if level["id"]=="early": positive_counts(level,("minChecks",))
                if level["id"]=="technical":
                    positive_counts(level,("minStrongNodes","rankMax"))
                    ensure(number(level["trendPct"]) is not None and 0<=level["trendPct"]<=100,"trendPct")
        ensure(isinstance(rules["growthIndices"],list) and rules["growthIndices"],"growthIndices")
        dt.date.fromisoformat(rules["routes"]["effectiveFrom"])
        hints=rules["exitHints"]
        ensure(all(number(hints[k]) is not None and 0<=hints[k]<=100 for k in ("corePct","tradingPct"))
               and hints["corePct"]+hints["tradingPct"]==100,"exitHints")
    except (KeyError,TypeError) as error:
        raise ValueError(f"资格规则配置无效 · {error}") from None


def report(db,day=None,*,rules=None,baskets=None,evidence=None):
    """Calculate a dated technical review; nothing is persisted or sent to monitors."""
    rules=rules if rules is not None else _read(CONFIG_DIR/"qualification.json")
    validate_rules(rules)
    if not day:
        day=db.execute("SELECT max(day) FROM session").fetchone()[0]
    reply={"day":day,"manualLevels":manual_levels(rules),"version":rules["version"],"exitHints":rules["exitHints"],"cards":[]}
    if not day:
        return reply
    day=dt.date.fromisoformat(str(day)).isoformat()
    entries=load_baskets(day=day,strict=True) if baskets is None else baskets
    if evidence is None:
        filename=db.execute("PRAGMA database_list").fetchone()[2]
        evidence=_read(Path(filename).parent/"qualification"/"observations.json") if filename else {}
    selected={key:[m for m in entry["members"] if m["role"] in entry["aggregation_roles"]]
              for key,entry in entries.items() if entry["members_version"]<=day}
    unique_symbols={m["symbol"] for group in selected.values() for m in group}
    reply["observation"]=summary(day, evidence.get("days",{}).get(day,{}), len(unique_symbols))
    history=History(db,day,unique_symbols,evidence)
    if day not in history.days:
        return reply
    @lru_cache(None)
    def trend_for(symbol,stamp):
        return history.trend(symbol,stamp,rules["ma"])
    observations=evidence.get("days",{})
    dated_batches=[d for d in history.days if d<day and observations.get(d,{}).get("snapshotId")]
    labels=[l["label"] for l in rules["levels"]]
    rotation=dict(db.execute("SELECT group_key,json_extract(payload,'$.state') FROM curated_rotation_day WHERE day=?",(day,)))
    for key,members in selected.items():
        entry=entries[key]
        funding=Funding(key,entry,members,history,observations,rules)
        levels,items=evaluate(day,entry,history,funding,rules,trend_for)
        # Require every lower rung before calling a higher technical grade achieved.
        eligible=[]
        for stage in levels:
            if stage["status"]!="PASS":
                break
            eligible.append(stage["label"])
        best=eligible[-1] if eligible else "研究登记"
        review=None
        last_anchor=effective_confirmation(evidence.get("confirmedLevels",[]),key,day,entry["members_version"],rules)
        previous=last_anchor.get("level")
        previous_day=last_anchor.get("day")
        if not previous:
            for stamp in reversed(dated_batches):
                if stamp<funding.effective:
                    break
                past,_=evaluate(stamp,entry,history,funding,rules,trend_for)
                for index,stage in enumerate(past):
                    if stage["status"]!="PASS": break
                    if previous is None or index>labels.index(previous):
                        previous,previous_day=stage["label"],stamp
                if previous==labels[-1]:
                    break
        if previous:
            idx=labels.index(previous)
            current=levels[idx]
            if "minMembers" in rules["levels"][idx] and current["status"]=="FAIL":
                failures=[c["label"]+"（"+c["rule"]+"）" for c in current["checks"] if c["status"]=="FAIL"]
                review={"from":previous,"to":labels[idx-1],"reasons":failures}
        target=levels[min(len(eligible),len(levels)-1)]
        proposed=best
        if previous and "minMembers" in rules["levels"][labels.index(previous)] and previous not in eligible:
            best=previous
            target=levels[labels.index(previous)]
        reply["cards"].append({"key":"curated:"+key,"name":entry["display_name"],"membersVersion":entry["members_version"],
            "coreCount":len(members),"level":best,"status":target["status"],"statusLevel":target["label"],
            "rotationState":rotation.get("curated:"+key),"route":funding.route["evidence_route"],"evidenceLevel":proposed,
            "recordedLevelSource":("人工确认" if last_anchor else "历史技术证据") if previous else None,
            "confirmedLevel":last_anchor.get("level"),"recordedLevel":previous,"recordedLevelDay":previous_day,"items":items,"levels":[{"label":r["label"],"status":r["status"]} for r in levels],
            "downgrade":review})
    return reply
