"""Point-in-time limit board transitions. All event stamps are observation times."""
import datetime as dt
from collections import defaultdict
from statistics import median

from market_ladder.feeds.market import SHANGHAI, growth_board, market_board
from market_ladder.review.sectors import rank_groups

from market_ladder.limit import floor
from market_ladder.limit.rotation import live_sectors
from market_ladder.limit.hours import clock, closing_auction

SEALED = {"封板","回封","封板收盘"}
BROKEN = {"开板","炸板收盘"}
FINAL = {"封板收盘","炸板收盘"}


class Radar:
    def __init__(self,day,universe,groups,previous,floor_meta=None):
        self.day,self.universe,self.groups,self.previous = day,universe,groups,previous
        self.concepts = defaultdict(list)
        self.concept_sizes = {}
        for group in groups:
            if group["kind"]=="concept":
                self.concept_sizes[group["name"]] = group.get("fullSize", len(group["symbols"]))
                for symbol in group["symbols"]:
                    self.concepts[symbol].append(group["name"])
        self.rows = {}
        self.quotes = {}
        self.pending = {}
        self.hot = set()
        self.down = set()
        self.provider_down = set()
        self.prior_quotes = {}
        self.polled = {}
        self.events = []
        self.dirty = set()
        self.floor_meta = floor_meta or {}
        self.floor_rows = {}
        self.baskets = []
        self.market_medians = {}
        self.floor_dirty = set()
        self.floor_watched = {s for s, m in self.floor_meta.items() if "观察池" in m.get("labels", ())}
        self.floor_risks = {s for s, m in self.floor_meta.items() if m.get("riskBlocked")}

    def floor_identity(self, symbol):
        meta = self.floor_meta.get(symbol, {})
        labels = [label for label in meta.get("labels", ()) if label != "观察池"]
        if symbol in self.floor_watched:
            labels.append("观察池")
        return dict(labels=labels, prominent=bool(labels),
                    riskBlocked=bool(meta.get("archiveRisk", meta.get("riskBlocked")) or symbol in self.floor_risks))

    def update_floor_identity(self, watched, risks):
        self.floor_watched, self.floor_risks = watched, risks
        for symbol, row in self.floor_rows.items():
            identity = self.floor_identity(symbol)
            if any(row.get(key) != val for key, val in identity.items()):
                row.update(identity)
                self.floor_dirty.add(symbol)

    def floor_quote(self, q, now, closing):
        symbol = q["symbol"]
        if q.get("lower") is None or (symbol not in self.floor_rows and not q.get("down_book")):
            return
        if symbol not in self.floor_rows:
            if closing:
                return
            self.floor_rows[symbol] = {**floor.floor_row(symbol,self.universe[symbol],self.concepts[symbol]),
                                       **self.floor_identity(symbol)}
        row = self.floor_rows[symbol]
        floor.observe(row, q, now, clock(now), clock(q["stamp"]),
                      self.floor_meta.get(symbol, {}).get("previousAmount"), self.events, closing=closing)
        self.floor_dirty.add(symbol)

    def row(self,symbol):
        if symbol not in self.rows:
            self.rows[symbol] = {"symbol":symbol,"name":self.universe[symbol],"state":"未触板",
                "first_touch":None,"first_seal":None,"last_seal":None,"open_count":0,
                "seal_peak":None,"seal_now":None,"board_level":self.previous.get(symbol,0)+1,
                "concepts":self.concepts[symbol],"ownSeen":None,"ownSeal":None,"fbt":None,
                "onePrice":False,"updated":0}
        return self.rows[symbol]

    def transition(self,row,state,now,source):
        if row["state"]==state or (row["state"] in FINAL and state not in FINAL):
            return
        row["state"]=state
        if state=="触板":
            row["first_touch"]=now
        if state=="开板":
            row["onePrice"]=False
            row["seal_now"]=0
        self.events.append({"stamp":now,"symbol":row["symbol"],"name":row["name"],"kind":state,
                            "source":source,"level":row["board_level"],"opens":row["open_count"]})
        self.dirty.add(row["symbol"])

    def seal(self,row,now,source,start):
        if row["state"] not in SEALED and row["state"] not in FINAL:
            row["first_seal"] = row["fbt"] or row["first_seal"] or start
            row["last_seal"] = start
            self.transition(row,"回封" if row["state"]=="开板" else "封板",now,source)

    def quote(self,q,now,*,closing=False):
        if q.get("stamp") is None or closing_auction(now) or closing_auction(q["stamp"]):
            return
        closing = closing or clock(now) >= "15:00:00"
        if closing and (clock(now) < "15:00:00" or clock(q["stamp"]) < "15:00:00"):
            return
        s=q["symbol"]
        prior=self.quotes.get(s,{})
        if s not in self.universe or now<prior.get("received",0) or q["stamp"]<prior.get("stamp",0):
            return
        self.quotes[s]={**q,"received":now}
        if q["down"]:
            self.down.add(s)
        else:
            self.down.discard(s)
        self.floor_quote(q, now, closing)
        track_floor = s in self.floor_rows or s in self.provider_down or q["down"]
        if (track_floor and not self.floor_identity(s)["riskBlocked"]) or q["change"] >= (10 if growth_board(s) else 5):
            self.hot.add(s)
        elif s not in self.rows:
            self.hot.discard(s)
        auction = "09:25:00" <= clock(q["stamp"]) < "09:30:00" and clock(now)<"09:30:00"
        hit = q["close"]==q["upper"]
        if not hit and q["high"]!=q["upper"] and s not in self.rows:
            return
        row=self.row(s)
        if row["state"] in FINAL and not closing:
            return
        self.hot.add(s)
        self.dirty.add(s)
        row.update({k:v for k,v in q.items() if k in ("close","previous","upper","change","amount","turnover","floatCap") and v is not None})
        row["ownSeen"]=row["ownSeen"] or now
        row.update(updated=now,lastBook=now,bookAtLimit=hit and q["book"] is not False,source=q["source"])
        if closing:
            # The executed closing price is final even when both sides of the book are empty.
            if (not hit and row["first_seal"] is None and row["open_count"] == 0
                    and row["state"] not in SEALED | BROKEN
                    and row.get("eastClose", {}).get("state") != "broken"):
                # The daily high proves a touch, but gives neither a seal nor a touch time.
                row.update(state="触板", quoteCloseState="触板", seal_now=0)
                return
            terminal = "封板收盘" if hit else "炸板收盘"
            row["quoteCloseState"] = terminal
            self.transition(row, terminal, now, q["source"])
            return
        if row["state"]=="未触板":
            self.transition(row,"触板",now,q["source"])
        if auction and hit and q.get("open") in (None,0,q["upper"]) and not row.get("auctionLimit"):
            row.update(auctionLimit=True,onePrice=True)
            self.events.append({"symbol":s,"name":row["name"],"kind":"竞价一字","stamp":now,"source":q["source"],"level":row["board_level"]})
        if q["book"] and hit:
            since,last=self.pending.get(s,(now,now))
            tolerance = 21 if q["source"]=="腾讯" else 7
            if now-last>tolerance or now<last or prior.get("source",q["source"])!=q["source"]:
                since=now
            self.pending[s]=since,now
            row["seal_now"]=q["fund"]
            if q["fund"] is not None:
                row["seal_peak"]=max(row["seal_peak"] or 0,q["fund"])
            if now-since>=6:
                row["ownSeal"]=row.get("ownSeal") or since
                self.seal(row,now,q["source"],since)
        else:
            pending = self.pending.pop(s,None)
            if not hit or q["book"] is False:
                row.update(seal_now=0, onePrice=False)
                if pending and row["state"]=="触板":
                    row["unconfirmedRetreat"] = True
                if row["state"] in SEALED:
                    row["open_count"]+=1
                    self.transition(row,"开板",now,q["source"])

    def pool(self,kind,entries,now,*,closing=False,source="东财"):
        if closing_auction(now) or (closing and clock(now) < "15:00:00"):
            return
        closing = closing or clock(now) >= "15:00:00"
        entries={s:v for s,v in entries.items() if s in self.universe and
                 (v.get("stamp") is None or not closing_auction(v["stamp"]))}
        self.polled[kind]=now
        if kind=="down":
            self.provider_down=set(entries)
            self.hot.update(s for s in entries if not self.floor_identity(s)["riskBlocked"])
            if closing:
                for s in entries.keys() & self.floor_rows.keys():
                    floor.settle(self.floor_rows[s], True, now, source, self.events)
                    self.floor_dirty.add(s)
            return
        if kind=="yesterday":
            self.prior_quotes={s:r["change"] for s,r in entries.items() if r.get("change") is not None}
            return
        for s,e in entries.items():
            if e.get("fbt") and e["fbt"]>now:
                continue
            row=self.row(s)
            self.dirty.add(s)
            self.hot.add(s)
            row.update({k:v for k,v in e.items() if k in ("industry","floatCap","turnover","providerLevel") and v is not None})
            if closing:
                terminal = "封板收盘" if kind == "sealed" else "炸板收盘"
                row["eastClose"] = {"state":kind,"openTimes":e.get("zbc"),"firstSeal":clock(e.get("fbt"))}
                if e.get("fbt") and (kind == "sealed" or e.get("zbc") or row["first_seal"]):
                    row["fbt"] = row["first_seal"] = e["fbt"]
                own_close = row.get("quoteCloseState")
                if own_close in (None, terminal) or (own_close == "触板" and kind == "broken"):
                    row.update({k:e[k] for k in ("amount","change","close") if e.get(k) is not None})
                    if e.get("zbc") is not None:
                        row["open_count"] = int(e["zbc"])
                    if kind == "sealed":
                        row["last_seal"] = e.get("lbt") or row["last_seal"]
                        if e.get("fund") is not None:
                            row["seal_now"] = e["fund"]
                            row["seal_peak"] = max(row["seal_peak"] or 0,e["fund"])
                    else:
                        row["seal_now"] = 0
                    self.transition(row, terminal, now, source+"收盘池")
                row["updated"] = max(row["updated"],now)
                continue
            if row["state"] in FINAL:
                continue
            if kind=="broken" and row["state"]=="触板" and (s in self.pending or row.get("unconfirmedRetreat")):
                row["updated"] = max(row["updated"],now)
                continue
            if e.get("fbt") and (kind=="sealed" or e.get("zbc") or row["state"] in SEALED):
                row["fbt"] = e["fbt"]
                if row["first_seal"] or e.get("zbc"):
                    row["first_seal"] = e["fbt"]
            if row["state"]=="未触板":
                self.transition(row,"触板",now,source)
            # A recent price observation wins over a periodically refreshed pool.
            ttl = 25 if row.get("source") == "腾讯" else 7
            recent = 0 <= now-row.get("lastBook",0) <= ttl
            if recent:
                continue
            row.update({k:v for k,v in e.items() if k in ("amount","change","close") and v is not None})
            opens=int(e.get("zbc") or 0)
            if kind=="sealed":
                reported = e.get("lbt") or row["fbt"] or row["first_seal"]
                if reported and 6 <= now-reported:
                    self.seal(row,now,source,reported or now)
                    if e.get("fund") is not None:
                        row["seal_now"]=e["fund"]
                        row["seal_peak"]=max(row["seal_peak"] or 0,e["fund"])
            else:
                # Pool membership alone can also mean a brief touch. A reported
                # break count or a previously confirmed seal establishes a break.
                if row["state"] in SEALED or opens > 0:
                    if row["state"] not in BROKEN:
                        row["open_count"]+=1
                    self.transition(row,"开板",now,source)
            row["open_count"]=max(row["open_count"],opens)
            row["updated"]=max(row["updated"],now)


    def snapshot(self,now):
        sealed,broken=[],[]
        leaders=defaultdict(list)
        offsets=[]
        for s,row in self.rows.items():
            item={**row,"code":s[2:],"market":market_board(s),"streak":row["board_level"],"groups":[],
                  "firstSeal":clock(row["first_seal"]),"openTimes":row["open_count"],"amount":row.get("amount") or 0,
                  "sealAmount":row["seal_now"]}
            if row["state"] in SEALED:
                sealed.append(item)
            elif row["state"] in BROKEN:
                broken.append(item)
            if row["first_seal"] and (row["state"] in SEALED or row["open_count"]):
                for concept in row["concepts"]:
                    leaders[concept].append((row["first_seal"],s))
            if row["fbt"] and row["ownSeen"]:
                offsets.append(row["ownSeen"]-row["fbt"])
        timeline=[]
        for name,items in leaders.items():
            ordered=sorted(items)
            first=ordered[0][0]
            timeline.append({"name":name,"size":self.concept_sizes.get(name),"first":first,"members":[{"symbol":s,"name":self.rows[s]["name"],
                "time":stamp,"role":"先手" if stamp==first else "10分钟跟风" if stamp-first<=600 else "后续"}
                for stamp,s in ordered]})
        timeline.sort(key=lambda x:(-len(x["members"]),x["first"],x["name"]))
        sealed.sort(key=lambda r:(-r["streak"],r["firstSeal"] or "99",r["code"]))
        quotes={s:{"close":q["close"],"previous":q["previous"]} for s,q in self.quotes.items()}
        groups=rank_groups(self.groups,sealed,quotes)
        # Use the previous trading day's actual archived cohort for both denominators.
        changes={s:(self.quotes[s]["change"] if s in self.quotes and (s not in self.prior_quotes or
                    self.quotes[s]["received"]>=self.polled.get("yesterday",0)) else self.prior_quotes.get(s)) for s in self.previous}
        changes=[v for v in changes.values() if v is not None]
        confirmed = [r for r in self.rows.values() if r["first_seal"] is not None]
        highest_pool = confirmed or self.rows.values()
        height = max((r["board_level"] for r in highest_pool), default=0)
        down=set(self.provider_down)
        for s,q in self.quotes.items():
            if q["received"]>=self.polled.get("down",0):
                if q["down"]: down.add(s)
                else: down.discard(s)
        touched=len(sealed)+len(broken)
        metrics={"asOf":now,"touched":touched,"sealed":len(sealed),"down":len(down) if self.polled.get("down") or self.quotes else None,
                 "confirmedHeight":height if confirmed else 0,
                 "broken":len(broken),"blowRate":len(broken)/touched if touched else None,
                 "premium":sum(changes)/len(changes) if changes else None,"premiumSamples":len(changes),
                 "previousCount":len(self.previous),"promotion":sum(r["symbol"] in self.previous for r in sealed)/len(self.previous) if self.previous else None,
                 "highest":[{"symbol":r["symbol"],"name":r["name"],"level":height,"state":r["state"]} for r in highest_pool if r["board_level"]==height],
                 "delaySamples":len(offsets),"medianSeenMinusFbt":median(offsets) if offsets else None,
                 "p95AbsoluteSeenMinusFbt":sorted(abs(x) for x in offsets)[int(.95*(len(offsets)-1))] if offsets else None}
        floors, floor_watch, floor_metrics = floor.snapshot(self.floor_rows.values(), now)
        metrics.update(floor_metrics)
        return {"date":self.day,"floors":floors,"floorWatch":floor_watch,"captured":dt.datetime.fromtimestamp(now,SHANGHAI).isoformat(timespec="seconds"),
                "updated":now,"stocks":sealed,"broken":broken,"metrics":metrics,"groups":groups,"sectors":timeline,
                "liveSectors":live_sectors(self,now),
                "coverage":{"expected":len(self.universe),"quotes":len(self.quotes)},"poolAt":dict(self.polled),
                "issues":[],"sources":{},"liveRadar":True}
