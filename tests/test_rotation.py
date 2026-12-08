import datetime as dt
import json
import unittest
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.limit.engine import Radar
from market_ladder.limit.rotation import market_baselines, progress
from market_ladder.limit.seats import adjust,extend_pool
from market_ladder.review.rotation import advance, CONFIRMED, WATCH, UNKNOWN, rotation, rank_hits
from market_ladder.sprite.resonance import SectorTape
from market_ladder.watch.adjustments import add_cluster_watch, adjust_watch_pool
from market_ladder.watch import selector
from market_ladder.watch.selector import cluster_candidates

DAY = "2026-12-07"
SYMS = [f"sh{600100+i}" for i in range(24)]


def setup_session():
    quotes = {s:dict(name=s,close=10.4,previous=10,high=10.5,upper=11,amount=(50+i)*2e6,turnover=6)
              for i,s in enumerate(SYMS)}
    return dict(date=DAY,issues=[],marketQuotes=quotes,risk={},membership=[
        dict(kind="concept",name="示例题材",symbols=SYMS[:12])])


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.db=open_database(":memory:")
        self.addCleanup(self.db.close)

    def test_daily_cores_replace_leaders_exclude_risks_and_preserve_asof(self):
        s=setup_session()
        days=[(dt.date.fromisoformat(DAY)-dt.timedelta(days=i)).isoformat() for i in range(1,22)]
        with self.db:
            self.db.executemany("INSERT INTO market_daily_quotes(day,symbol,close,previous,amount,turnover) VALUES(?,?,?,?,?,?)",
                [(d,sym,10,10,q["amount"],4) for d in days for sym,q in s["marketQuotes"].items()])
        s["marketQuotes"][SYMS[11]]["name"]="*ST样例"
        s["risk"][SYMS[10]]={"excluded":True}
        s["marketQuotes"][SYMS[9]]["amount"]=0
        with patch("market_ladder.review.rotation_history.day_history", side_effect=AssertionError("cache is warm")):
            result=rotation(self.db,s,None,{SYMS[8][2:]})
            basket=result["clusters"][0]
            self.assertEqual([m["symbol"] for m in basket["members"]],list(reversed(SYMS[:8])))
            self.assertAlmostEqual(result["marketMedianRet"],4)
            self.assertEqual(result["marketMedianVolRatio"],1)
            self.assertTrue(all(cell["excess"] is None for cell in basket["history"][:-1]))
            first=self.db.execute("SELECT payload FROM rotation_day WHERE day=?",(DAY,)).fetchone()[0]
            s["date"]="2026-12-08"
            s["marketQuotes"][SYMS[8]]["amount"]=5e9
            fresh=rotation(self.db,s,None)["clusters"][0]
            self.assertEqual(fresh["members"][0]["symbol"],SYMS[8])
            self.assertEqual(first,self.db.execute("SELECT payload FROM rotation_day WHERE day=?",(DAY,)).fetchone()[0])
            s['membership']=[]
            s['marketQuotes'][SYMS[0]]['amount']=63e6
            rotation(self.db,s,None)
            self.assertEqual(self.db.execute("SELECT amount FROM market_daily_quotes WHERE day=? AND symbol=?",(s["date"],SYMS[0])).fetchone(),(63e6,))

    def test_cold_backfill_deduplicates_only_cores_and_unknown_is_not_zero(self):
        s=setup_session()
        s["membership"].append(dict(s["membership"][0],name="第二题材"))
        def daily(bs,symbol,start,end):
            self.assertLess(end.isoformat(),DAY)
            return {}
        with patch("market_ladder.review.rotation_history.day_history",side_effect=daily) as fetch:
            result=rotation(self.db,s,None)
        expected=set(SYMS[4:12])
        self.assertEqual({c.args[1] for c in fetch.call_args_list},expected)
        self.assertEqual(fetch.call_count,8)
        for g in result["clusters"]:
            self.assertEqual(g["state"],UNKNOWN)
            self.assertIsNone(g["excess"])

    def test_twenty_market_archives_avoid_network_for_new_listings(self):
        s=setup_session()
        start=dt.date.fromisoformat(DAY)
        new_listing=SYMS[11]
        for i in range(1,21):
            quotes=dict(s["marketQuotes"])
            quotes.pop(new_listing)
            self.db.execute("INSERT INTO session VALUES(?,?)",(str(start-dt.timedelta(days=i)),
                            json.dumps({"marketQuotes":quotes,"marketExpected":len(quotes)})))
        self.db.commit()
        with patch("market_ladder.review.rotation_history.day_history",side_effect=AssertionError("already archived")):
            result=rotation(self.db,s,None)
        member=next(m for m in result["clusters"][0]["members"] if m["symbol"]==new_listing)
        self.assertIsNone(member["ma20"])
        self.assertEqual(result["fullVolumeSample"],len(SYMS)-1)

    def test_rejected_refresh_keeps_official_day_and_basket_together(self):
        from market_ladder.review.rotation import publish_rotation
        s=setup_session()
        with patch("market_ladder.review.rotation_history.day_history",return_value={}):
            draft=rotation(self.db,s,None,publish=False)
        for table in ("market_daily_quotes","rotation_day"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0],0)
        with self.assertRaises(RuntimeError), self.db:
            publish_rotation(self.db,s,draft)
            raise RuntimeError("观察池生成失败")
        self.assertEqual(self.db.execute("SELECT count(*) FROM rotation_day").fetchone(),(0,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM market_daily_quotes").fetchone(),(0,))

    def test_less_than_five_liquid_names_does_not_publish_actionable_cores(self):
        s=setup_session()
        for sym in SYMS[4:]:
            s["marketQuotes"][sym]["amount"]=1e6
        with patch("market_ladder.review.rotation_history.day_history",side_effect=AssertionError("no usable basket")):
            g=rotation(self.db,s,None)["clusters"][0]
        self.assertEqual((g["state"],g["members"],g["excess"]),(UNKNOWN,[],None))

    def test_cross_section_and_state_machine(self):
        rows=[dict(key=str(i),excess=20-i,relVolRatio=1.25,volRatio=1.25,upRatio=.75,topShare=.2,ma20Breadth=.6)
              for i in range(20)]
        rows[1]["topShare"]=.56
        rank_hits(rows)
        self.assertEqual([i for i,r in enumerate(rows) if r["watchHit"]],[0,2])
        prior=[]
        for hit,excess,expected in [(True,2,WATCH),(False,.5,"观察"),(True,2,CONFIRMED),
                                    (False,-1,CONFIRMED),(False,-1,"观察")]:
            r=dict(rows[0],watchHit=hit,excess=excess)
            advance(r,prior)
            self.assertEqual(r["state"],expected)
            prior.append(r)
        rows[0].update(excess=.1,topShare=.55)
        rank_hits(rows)
        self.assertFalse(rows[0]["watchHit"])

    def test_selector_excludes_sealed_broken_risky_and_unchecked(self):
        s=setup_session()
        members=[dict(symbol=sym,code=sym[2:],volRatio=2,medianAmount20=60e6) for sym in SYMS[:8]]
        s["clusterRotation"]={"clusters":[dict(key="a",name="A",state=CONFIRMED,excess3=4,relVolRatio=1.4,members=members)]}
        s["risk"]={sym:dict(checked=True,excluded=(i==2)) for i,sym in enumerate(SYMS[:8])}
        s["risk"].pop(SYMS[3])
        q=s["marketQuotes"]
        q[SYMS[1]]["high"]=11
        q[SYMS[4]]["name"]="ST样例"
        with patch("market_ladder.watch.selector.risks",return_value={}):
            picks,_=cluster_candidates(self.db,s,q,{SYMS[0]},[])
        self.assertEqual([p["symbol"] for p in picks],SYMS[5:7])
        self.assertTrue(all(p["clusterKey"]=="cluster:a" for p in picks))

    def test_confirmed_core_tags_reach_normal_next_day_pool(self):
        s=setup_session()
        members=[dict(symbol=sym,code=sym[2:],volRatio=1.5) for sym in SYMS[:8]]
        s.update(stocks=[],capacity=[],risk={m["symbol"]:{"checked":True,"excluded":False} for m in members},
                 clusterRotation={"clusters":[dict(key="concept:示例",name="示例",state=CONFIRMED,
                                                  excess3=5.,relVolRatio=1.5,members=members)]})
        with (patch.object(selector,"bao_connection"),patch.object(selector,"trading_dates",return_value=([DAY],"2026-12-08")),
              patch.object(selector,"fill_seals",return_value=(0,0))):
            pool=selector.generate_pool(self.db,s,s["marketQuotes"],None,set())
        self.assertEqual([m["primaryRole"] for m in pool["stocks"]],["产业潜伏核心"]*2)
        self.assertEqual(pool["sectors"][0]["codes"],SYMS[:2])
        self.assertEqual(pool["stocks"][0]["tags"],[{"role":"产业潜伏核心","sector":"cluster:concept:示例"}])

    def test_manual_batch_membership_is_persistent_and_resonates_at_two(self):
        s=setup_session(); target="2026-12-08"
        members=[dict(symbol=x,code=x[2:],name=x,change=2,meanAmount20=80e6) for x in SYMS[:7]]
        g=dict(key="concept:示例",name="示例",state="观察",members=members)
        self.db.execute("INSERT INTO session VALUES(?,?)",(DAY,json.dumps(s)))
        self.db.execute("INSERT INTO rotation_day VALUES(?,?,?)",(DAY,g["key"],json.dumps(g)))
        self.db.execute("INSERT INTO observation_pool VALUES(?,?,?)",(DAY,target,json.dumps(dict(stocks=[],sectors=[]))))
        self.db.commit()
        for _ in range(2):
            pool=add_cluster_watch(self.db,set(),target,g["key"])
        group=next(g for g in pool["sectors"] if g["kind"]=="cluster")
        self.assertEqual(group["codes"],SYMS[:3])
        tape=SectorTape(pool["sectors"])
        event=dict(kind="半路点火",time=1000,symbol=SYMS[0])
        self.assertFalse(tape.ingest(event))
        self.assertFalse(tape.ingest(dict(event,time=1050)))
        output=tape.ingest(dict(event,symbol=SYMS[1],time=1179))
        self.assertEqual((output[0]["sector"],output[0]["members"]),(group["key"],SYMS[:2]))

    def test_cluster_extension_and_existing_technical_role_survive_pinning_and_quota(self):
        s=setup_session()
        key="industry:C15酒"
        base=SYMS[0]
        g=dict(key=key,name="C15酒",members=[dict(symbol=x,code=x[2:],change=2) for x in SYMS[:16]])
        technical=dict(symbol=base,code=base[2:],primaryRole="前排连板",tags=[])
        target="2026-12-08"
        with self.db:
            self.db.execute("INSERT INTO rotation_day VALUES(?,?,?)",(DAY,key,json.dumps(g)))
            self.db.execute("INSERT INTO session VALUES(?,?)",(DAY,json.dumps(s)))
            self.db.execute("INSERT INTO observation_pool VALUES(?,?,?)",(DAY,target,json.dumps(
                dict(stocks=[technical],sectors=[],roles=["前排连板"]))))
        view=add_cluster_watch(self.db,set(),target,key)
        by_symbol={r["symbol"]:r for r in view["stocks"]}
        self.assertEqual(by_symbol[base]["primaryRole"],"前排连板")
        self.assertFalse(by_symbol[base].get("pinned"))
        self.assertEqual(by_symbol[base]["tags"],[{"sector":"cluster:"+key,"role":selector.CLUSTER_ROLE}])
        self.assertIn(selector.CLUSTER_ROLE,view["roles"])
        for sym in SYMS[1:3]:
            self.assertEqual(by_symbol[sym]["primaryRole"],selector.CLUSTER_ROLE)
            self.assertTrue(by_symbol[sym]["pinned"])
        other_key="concept:同名篮子"
        other=dict(g,key=other_key,name="同名篮子")
        with self.db:
            self.db.execute("INSERT INTO rotation_day VALUES(?,?,?)",(DAY,other_key,json.dumps(other)))
        for _ in range(2):
            other_pool=add_cluster_watch(self.db,set(),target,other_key,code=base[2:])
        self.assertEqual(len(other_pool["stocks"]),len(view["stocks"]))
        overlap=next(row for row in other_pool["stocks"] if row["symbol"]==base)
        self.assertEqual(overlap["primaryRole"],"前排连板")
        self.assertFalse(overlap.get("pinned"))
        self.assertCountEqual([t["sector"] for t in overlap["tags"]],["cluster:"+key,"cluster:"+other_key])
        for action in ("pin","unpin"):
            updated=adjust_watch_pool(self.db,set(),target,base[2:],action)
            row=next(r for r in updated["stocks"] if r["symbol"]==base)
            self.assertEqual(row["tags"],overlap["tags"])
            self.assertEqual(bool(row.get("pinned")),action=="pin")
        for sym in SYMS[3:13]:
            add_cluster_watch(self.db,set(),target,key,code=sym[2:])
        with self.assertRaisesRegex(ValueError,"12 个扩展席位已满"):
            add_cluster_watch(self.db,set(),target,key,code=SYMS[13][2:])

    def test_live_baselines_use_last_twenty_market_dates_and_even_median(self):
        end=dt.date.fromisoformat(DAY)
        with self.db:
            self.db.executemany("INSERT INTO market_daily_quotes(day,symbol,close,previous,amount,turnover) VALUES(?,?,?,?,?,?)",[
                (str(end+dt.timedelta(days=i)), SYMS[0], 1, 1, (20+i if -19<=i<0 else 1e9), 1)
                for i in range(-20,2)])
        self.assertEqual(market_baselines(self.db,DAY)[SYMS[0]],10.5)

    def test_afternoon_relative_volume_survives_linear_and_half_market_floors(self):
        now=dt.datetime(2026,12,7,13,15,tzinfo=SHANGHAI).timestamp()
        radar=Radar(DAY,{s:s for s in SYMS},[],{})
        radar.market_medians=dict.fromkeys(SYMS,100e6)
        radar.baskets=[dict(key="concept:A",name="A",state=WATCH,members=[
            dict(symbol=s,meanAmount20=800e6,ma20=10) for s in SYMS[:8]])]
        for i,sym in enumerate(SYMS):
            radar.quotes[sym]=dict(symbol=sym,previous=10,close=10.3 if i<8 else 10,change=3 if i<8 else 0,
                                   amount=24e6 if i<8 else 15e6,received=now,down=False)
        g=radar.snapshot(now)["liveSectors"][0]
        self.assertLess(g["liveVolRatio"],1.1)
        self.assertAlmostEqual(g["liveRelVolRatio"],1.6)
        self.assertTrue(all(m["medianAmount20"]==100e6 for m in g["members"]))

    def test_live_projection_coverage_concentration_and_temporary_seat(self):
        clock=lambda h,m: dt.datetime(2026,12,7,h,m,tzinfo=SHANGHAI).timestamp()
        self.assertIsNone(progress(clock(9,34)))
        self.assertEqual(progress(clock(13,0)),.5)
        now=clock(10,30)
        radar=Radar(DAY,{s:s for s in SYMS},[],{})
        members=[dict(symbol=s,meanAmount20=100e6,ma20=10) for s in SYMS[:8]]
        radar.baskets=[dict(key="concept:A",name="A",state=WATCH,members=members)]
        radar.market_medians=dict.fromkeys(SYMS,100e6)
        for i,s in enumerate(SYMS):
            change=3 if i<8 else 0
            radar.quotes[s]=dict(symbol=s,previous=10,close=10*(1+change/100),change=change,
                                 amount=(50e6 if i<8 else 25e6),received=now,down=False)
        frame=radar.snapshot(now)
        g=frame["liveSectors"][0]
        self.assertEqual((g["liveVolRatio"],g["excess"],g["previousState"]),(2,3,WATCH))
        self.assertAlmostEqual(g["topShare"],1/8)
        self.db.execute("INSERT INTO limit_radar_day VALUES(?,?)",(DAY,json.dumps(frame)))
        self.db.commit()
        with patch("market_ladder.limit.seats.time.time",return_value=now+3):
            adjust(self.db,DAY,SYMS[0],"add",set(),group_key=g["key"])
            with self.assertRaises(ValueError):
                adjust(self.db,DAY,SYMS[10],"add",set(),group_key=g["key"])
        self.assertEqual(extend_pool(self.db,None,DAY,set())["sectors"][0]["codes"],[SYMS[0]])
        radar.quotes[SYMS[0]]["amount"]=1e9
        self.assertFalse(radar.snapshot(now)["liveSectors"], "single-name turnover cannot promote the basket")
        radar.quotes[SYMS[0]]["amount"]=50e6
        for s in SYMS[1:8]:
            radar.quotes[s]["change"]=.01
        self.assertEqual(radar.snapshot(now)["liveSectors"],[])
        for s in SYMS[:2]: radar.quotes.pop(s)
        self.assertFalse(radar.snapshot(now)["liveSectors"])
