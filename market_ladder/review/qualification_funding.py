"""Read-only funding evidence for a frozen industrial basket. Currency is CNY."""
import math


def number(x):
    return x if type(x) in (int, float) and math.isfinite(x) else None


def percentile(values, q):
    values = sorted(values)
    ix = (len(values) - 1) * q
    return values[math.floor(ix)] + (values[math.ceil(ix)] - values[math.floor(ix)]) * (ix % 1)


class Funding:
    """An observation needs one dated batch and a named source. Missing is distinct from net zero."""

    def __init__(self, key, entry, members, history, evidence, rules):
        self.key, self.members, self.history = key, members, history
        self.days, self.bars = history.days, history.bars
        self.evidence, self.rules, self.version = evidence, rules, entry["members_version"]
        routes = rules["routes"]
        self.route = routes["byBasket"].get(key, {"evidence_route":routes["default"]})
        self.leaf = self.route["evidence_route"] == "EASTMONEY_LEAF"
        self.memo = {}
        self.topology = (rules["core"]["min"] <= len(members) <= rules["core"]["max"]
                         and len({m["node"] for m in members if m.get("node")}) >= rules["core"]["minNodes"]
                         and all(m.get("node") for m in members))
        self.effective = max(self.version, routes["effectiveFrom"])

    def provider(self, day):
        data = self.evidence.get(day, {})
        field = "families" if self.leaf else "memberNet"
        return data.get("providerSources", {}).get(field, data.get("source") if "providerSources" not in data else None)

    def observation(self, day, source, *, formal=True):
        key = (day,source,formal)
        if key not in self.memo:
            self.memo[key] = self._observe(day, source, formal)
        return self.memo[key]

    def _observe(self, day, source, formal):
        if not self.topology or not source:
            return None
        data = self.evidence.get(day, {})
        if self.provider(day) != source:
            return None
        if formal and (data.get("observationKind") != "LIVE_OBSERVATION" or not data.get("snapshotId") or day < self.effective
                       or data.get("versions",{}).get(self.key) != self.version):
            return None
        # A suspended core member blocks formal qualification on both routes.
        if any(self.bars.get((m["symbol"],day)) is None for m in self.members):
            return None
        if self.leaf:
            families = self.route.get("required_families", [])
            rows = [row for _, row in self.family_rows(data)]
            if not families or len(families) != len(rows):
                return None
            return {"net":sum(r["net"] for r in rows), "nodes":{f:r["net"] for f,r in zip(families,rows)},
                    "active":[f for f,r in zip(families,rows) if r["net"]>0 and r["changePct"]>0],
                    "strongest":max(rows,key=lambda r:r["net"])}
        return self.member_flow(data,day)

    def member_flow(self,data,day):
        cfg = self.rules["funding"]
        nodes, positives, net, rising = {}, [], 0, 0
        for m in self.members:
            symbol = m["symbol"]
            flow = number(data.get("memberNet",{}).get(symbol))
            if flow is None:
                return None
            close, previous, amount = self.bars[symbol,day]
            node = nodes.setdefault(m["node"], {"net":0, "amount":0,"up":0,"count":0})
            node["net"] += flow
            node["amount"] += amount
            node["count"] += 1
            node["up"] += close > previous
            rising += close > previous
            net += flow
            if flow > 0:
                positives.append(flow)
        return {"net":net, "nodes":{key:v["net"] for key,v in nodes.items()},
                "active":[k for k,v in nodes.items() if v["net"]>0 and 100*v["up"]/v["count"]>cfg["memberMajorityPct"]],
                "strongest":max(n["net"]/n["amount"] for n in nodes.values()),
                "broad":(net>cfg["positiveFloor"] and 100*len(positives)/len(self.members)>cfg["memberMajorityPct"]
                         and 100*rising/len(self.members)>cfg["memberMajorityPct"]
                         and positives and 100*max(positives)/sum(positives)<=cfg["maxConcentrationPct"])}

    def window(self,day,n):
        ix = self.days.index(day)+1
        source = self.provider(day)
        dates=self.days[max(0,ix-n):ix]
        if any(d in self.history.gaps for d in dates[1:]):
            return []
        return [self.observation(d,source) for d in dates]

    def family_rows(self, data):
        raw = data.get("families", {})
        aliases = self.rules["routes"].get("familyLeaves", {})
        for family in self.route.get("required_families", []):
            leaves = aliases.get(family, [family])
            if family in raw and "providerSources" not in data:
                # Earlier local observations may already use the registered family key.
                leaves = [family]
            candidates = [(code, raw[code]) for code in leaves if code in raw]
            valid = [(code, row) for code, row in candidates if number(row.get("net")) is not None
                     and number(row.get("changePct")) is not None and type(row.get("rank")) is int and row["rank"] > 0]
            if valid:
                yield max(valid, key=lambda pair: (pair[1]["net"], -pair[1]["rank"]))

    def coverage(self, day):
        batch = self.evidence.get(day, {})
        if self.leaf:
            flows = [row["net"] for _, row in self.family_rows(batch)]
            return len(flows), len(self.route.get("required_families", [])), sum(flows) if flows else None
        else:
            values = {m["symbol"]: batch.get("memberNet", {}).get(m["symbol"]) for m in self.members}
        flows = [v for v in values.values() if number(v) is not None]
        return len(flows), len(values), sum(flows) if flows else None

    def basic(self,day,level):
        cfg=self.rules["funding"]
        strict=level["id"]=="strict"
        size=cfg["strictWindow"] if strict else 1
        rows=self.window(day,size)
        if len(rows)!=size or not all(rows):
            return None, None, f'同版本同源完整观测 {sum(bool(r) for r in rows)}/{size} 日'
        latest=rows[-1]
        active=latest["active"]
        passed=sum(sum(row["nodes"].get(node,0)>0 for row in rows)>=cfg["persistentDays"]
                   for node in active)>=cfg["minNodes"] if strict else len(active)>=cfg["minNodes"]
        if self.leaf:
            top=latest["strongest"]
            passed=passed and top["net"]>=level["leafMinNet"] and top["changePct"]>0 and top["rank"]<=cfg["leafRankMax"]
            return bool(passed),top["net"],f'最强行业原榜排名 {top["rank"]}，有效细分 {len(active)} 个'
        end=self.days.index(day)+1-cfg["strictWindow"]
        src=self.provider(day)
        observations=(self.observation(d,src,formal=False) for d in reversed(self.days[:max(0,end)]))
        values=[]
        for row in observations:
            if row is not None:
                values.append(row["strongest"])
                if len(values)==cfg["calibrationDays"]:
                    break
        if len(values)<cfg["calibrationDays"]:
            return None,None,f'窗口前有效标定 {len(values)}/{cfg["calibrationDays"]} 日'
        cut=percentile(values,level["quantile"])
        return bool(passed and latest["broad"] and latest["strongest"]>=cut), latest["strongest"]*100, f'节点标定阈值 {cut*100:.2f}%'
