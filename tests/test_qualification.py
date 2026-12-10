import datetime as dt
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from market_ladder.core.db import open_database
from market_ladder.paths import CONFIG_DIR
from market_ladder.review.qualification import report


class Qualification(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db=open_database(Path(self.tmp.name)/"market.sqlite3")
        self.addCleanup(self.db.close)
        self.days=[]
        d=dt.date(2024,1,1)
        while len(self.days)<14:
            if d.weekday()<5: self.days.append(d.isoformat())
            d+=dt.timedelta(days=1)
        self.symbols=["sh600001","sz000002","sh600003"]
        self.rules=json.loads((CONFIG_DIR/"qualification.json").read_text())
        self.rules.update(core={"min":3,"max":4,"minNodes":2},ma={"slow":3,"fast":2,"slopeLookback":1,"holdDays":2},
                          growthIndices=["growth"])
        effective=self.days[0]
        self.rules["routes"].update(effectiveFrom=effective,byBasket={"beta":{
            "evidence_route":"EASTMONEY_LEAF","required_families":["one","two"]}})
        self.rules["funding"]["calibrationDays"]=2
        self.catalog={"beta":{"display_name":"动态篮子","members_version":effective,"aggregation_roles":{"core"},
                              "members":[dict(symbol=s,code=s[2:],node=s,role="core") for s in self.symbols]}}
        self.day=self.days[-1]
        self.evidence={"days":{}}
        for i,day in enumerate(self.days):
            self.db.execute("INSERT INTO sprite_sessions VALUES(?)",(day,))
            for s in self.symbols:
                close=10+i*.1
                self.db.execute("INSERT INTO market_daily_quotes(day,symbol,close,previous,amount) VALUES(?,?,?,?,?)",
                                (day,s,close,close-.1,50_000_000))
            self.evidence["days"][day]={"source":"同批资金源","snapshotId":day,"observationKind":"LIVE_OBSERVATION","marketDown":False,"versions":{"beta":effective},
                "indexClose":{"growth":10+i},"families":{k:{"net":600_000_000,"changePct":1,"rank":9} for k in ("one","two")},
                "memberNet":{s:2_000_000 for s in self.symbols}}
        self.db.commit()

    def card(self):
        before=self.db.total_changes
        cards=report(self.db,self.day,rules=self.rules,baskets=self.catalog,evidence=self.evidence)["cards"]
        self.assertEqual(before,self.db.total_changes)
        return cards[0]

    @staticmethod
    def get(c,key):
        return next(i for i in c["items"] if i["key"]==key)

    def test_configurable_indicator_and_two_routes(self):
        c=self.card()
        self.assertEqual(c["level"],"91-技术卡")
        self.assertEqual(self.get(c,"maBreadth")["value"],100)
        self.assertAlmostEqual(self.get(c,"maBias")["value"],(11.3/11.2-1)*100)
        self.evidence["days"][self.days[-4]]["families"]["one"]["net"]=-700_000_000
        self.assertEqual(self.get(self.card(),"flowStreak")["value"],3)
        self.rules["routes"]["byBasket"].clear()
        c=self.card()
        self.assertEqual(c["level"],"82")
        self.assertEqual(c["statusLevel"],"91-技术卡")
        self.assertEqual(self.get(c,"marketRank")["status"],"UNKNOWN")
        self.rules["ma"]["slow"]=5
        self.assertIn("MA5",self.get(self.card(),"maBreadth")["label"])

    def test_long_fast_window_and_invalid_config(self):
        self.rules["ma"]["fast"]=10
        self.assertEqual(self.get(self.card(),"maBreadth")["status"],"PASS")
        self.rules["ma"]["slow"]=0
        with self.assertRaisesRegex(ValueError, "资格规则配置无效.*slow"):
            self.card()

    def test_suspension_zero_volume_and_missing_prevent_downgrade(self):
        member=self.symbols[0]
        rules_version=self.rules["version"]
        self.evidence["confirmedLevels"]=[dict(key="beta",day=self.days[-2],level="82",ruleVersion=rules_version,
                                              membersVersion=self.days[0])]
        registry=dict(code=member[2:]+".SH",status="VERIFIED",since=self.day,until=self.day)
        self.evidence["suspensions"]=[registry]
        c=self.card()
        self.assertIsNone(c["downgrade"]); self.assertEqual(c["level"],"82")
        self.assertEqual(self.get(c,"maBreadth")["status"],"UNKNOWN")
        self.assertIn("停牌",self.get(c,"maBreadth")["reason"])
        self.evidence["suspensions"][0]["status"]="UNVERIFIED"
        self.assertEqual(self.card()["level"],"91-技术卡")
        self.db.execute("UPDATE market_daily_quotes SET amount=0 WHERE symbol=? AND day=?",(member,self.day))
        c=self.card()
        self.assertIsNone(c["downgrade"]); self.assertEqual(self.get(c,"trendFlow")["status"],"UNKNOWN")
        self.db.execute("DELETE FROM market_daily_quotes WHERE day=?",(self.day,))
        c=self.card()
        self.assertIsNone(self.get(c,"maBias")["value"])
        self.assertIsNone(c["downgrade"])

    def test_complete_failure_requests_review_and_newer_manual_anchor_wins(self):
        self.db.execute("UPDATE market_daily_quotes SET close=previous*.87 WHERE day=?",(self.day,))
        c=self.card()
        self.assertEqual(c["level"],"91-技术卡")
        self.assertEqual(c["recordedLevelSource"],"历史技术证据")
        self.assertNotEqual(c["evidenceLevel"], c["level"])
        self.assertEqual((c["downgrade"]["from"],c["downgrade"]["to"]),("91-技术卡","82"))
        self.assertTrue(any("广度" in x for x in c["downgrade"]["reasons"]))
        del self.evidence["days"][self.day]["versions"]["beta"]
        c=self.card()
        self.assertEqual(c["status"],"UNKNOWN"); self.assertIsNone(c["downgrade"])

    def test_high_anchor_survives_later_watch_only_and_manual_override(self):
        prior, uncertain, now=self.days[-3:]
        self.rules["routes"]["byBasket"].clear()  # member path can reach 82
        self.rules["ma"].update(slow=1, fast=1)
        for d,net in zip(self.days[-6:-1], (1e6,3e6,3e6,4e6,2.7e6)):
            self.evidence["days"][d]["memberNet"]={s:net for s in self.symbols}
        self.evidence["days"][uncertain]["indexClose"].clear()
        # Middle strongest node falls between the prior P80 and P90 thresholds.
        self.day=uncertain
        middle=self.card()
        self.assertEqual(middle["recordedLevel"],"82")
        self.assertEqual(middle["evidenceLevel"],"WATCH")
        self.assertEqual(middle["status"],"UNKNOWN")
        self.assertIsNone(middle["downgrade"])
        self.day=now
        # Same policy, new complete snapshot with a failing funding leg.
        for s in self.symbols:
            self.evidence["days"][now]["memberNet"][s]=-1
        last=self.card()
        self.assertEqual(last["recordedLevelDay"],prior)
        self.assertEqual(last["downgrade"]["from"],"82")
        self.evidence["confirmedLevels"]=[dict(key="beta",day=uncertain,level="WATCH",ruleVersion=self.rules["version"],
                                              membersVersion=self.days[0])]
        self.assertEqual(self.card()["recordedLevel"],"WATCH")
        self.assertIsNone(self.card()["downgrade"])

    def test_early_regime_independent_of_growth_gate_and_backfills_not_formal(self):
        self.evidence["days"][self.day]["indexClose"]["growth"]=1
        card=self.card()
        levels={l["label"]:l["status"] for l in card["levels"]}
        self.assertEqual((levels["73"],levels["82"]),("PASS","FAIL"))
        self.evidence["days"][self.day]["marketDown"]=True
        self.assertEqual(self.get(self.card(),"marketRegime")["status"],"FAIL")
        self.rules["routes"]["byBasket"].clear()
        self.evidence["days"][self.days[-2]]["observationKind"]="HISTORICAL_BACKFILL"
        card=self.card()
        self.assertEqual(self.get(card,"strictFlow")["status"],"UNKNOWN")
        self.assertEqual(self.get(card,"trendFlow")["status"],"UNKNOWN")

    def test_no_flow_archive_does_not_infer_from_rotation_and_no_future_evidence(self):
        self.evidence["days"].clear()
        self.db.execute("INSERT INTO curated_rotation_day VALUES(?,?,?)",(
            self.day,"curated:beta",json.dumps({"state":"承接确认","relVolRatio":12})))
        c=self.card()
        self.assertEqual((c["level"],c["rotationState"]),("研究登记","承接确认"))
        self.assertIsNone(self.get(c,"flowStreak")["value"])
        self.assertEqual(self.get(c,"maBreadth")["status"],"PASS")
        self.rules["ma"]["slow"]=len(self.days)+1
        self.assertEqual(self.get(self.card(),"maBreadth")["status"],"UNKNOWN")
        self.catalog["beta"]["members_version"]="2099-01-01"
        self.assertFalse(report(self.db,self.day,rules=self.rules,baskets=self.catalog,evidence=self.evidence)["cards"])

    def test_observations_accumulate_without_promoting_missing_days(self):
        # Prices and moving averages already have history when funding collection starts.
        records=self.evidence["days"]
        new_days=self.days[-self.rules["levels"][-1]["flowWindow"]:]
        for stamp in self.days:
            if stamp not in new_days:
                records[stamp].pop("families")
        self.day=new_days[0]
        c=self.card()
        self.assertEqual(c["evidenceLevel"],"WATCH")
        self.assertEqual(self.get(c,"netToday")["value"],1_200_000_000)
        self.assertIn("1/3",self.get(c,"strictFlow")["reason"])
        self.assertIn("1/5",self.get(c,"trendFlow")["reason"])
        self.day=new_days[self.rules["funding"]["strictWindow"]-1]
        c=self.card()
        self.assertEqual(c["evidenceLevel"],"73")
        self.day=new_days[-1]
        c=self.card()
        self.assertTrue(all(r["status"]=="PASS" for r in c["levels"]))
        self.assertEqual(c["evidenceLevel"],"91-技术卡")
        # A change only in index provider must not sever an otherwise identical funding series.
        for row in records.values():
            row.update(providerSources={"families":"EASTMONEY","memberNet":"ALTERNATE"},
                       source="mixed " + row["snapshotId"])
        self.assertEqual(self.card()["evidenceLevel"],"91-技术卡")
        records[self.days[-2]]["providerSources"]["families"]="OTHER"
        self.assertEqual(self.get(self.card(),"trendFlow")["status"],"UNKNOWN")

    def test_required_family_uses_a_single_verifiable_leaf_and_its_original_rank(self):
        route=self.rules["routes"]
        route["familyLeaves"]={"one":["raw:first","raw:second"]}
        family=self.evidence["days"][self.day]["families"]
        del family["one"]
        family["raw:parent"]={"net":1e10,"changePct":7,"rank":1}
        family["raw:first"]={"net":1e9,"changePct":5,"rank":12}
        family["raw:second"]={"net":1.1e9,"changePct":4,"rank":11}
        card=self.card()
        self.assertEqual(self.get(card,"netToday")["value"],1.7e9)
        self.assertEqual(self.get(card,"marketRank")["value"],11)
        self.assertIn("second",self.get(card,"netToday")["reason"])
        del family["raw:second"], family["raw:first"]
        card=self.card()
        self.assertEqual(self.get(card,"watchFlow")["status"],"UNKNOWN")
        self.assertEqual(self.get(card,"netToday")["value"],family["two"]["net"])
