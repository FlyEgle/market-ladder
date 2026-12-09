import datetime as dt
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.core.models import Snapshot
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.limit_radar import ScanRing, book
from market_ladder.limit import floor
from market_ladder.limit.alerts import floor_notices
from market_ladder.limit.engine import Radar
from market_ladder.limit.seats import adjust, extend_pool
from market_ladder.limit.store import flush, report, restore, settle_archived_floors
from market_ladder.limit.universe import floor_metadata, formal_floor_risks
from market_ladder.sprite.engine import Tape
from market_ladder.sprite.alerts import event_cards

DAY = dt.date(2026, 12, 7)
T = dt.datetime.combine(DAY, dt.time(10), SHANGHAI).timestamp()
S = "sh600123"


def radar(names=None):
    names = names or {S:"样例"}
    return Radar(DAY.isoformat(), names, [{"kind":"concept","name":"信创","symbols":list(names)}],
                 {}, {S:{"previousAmount":1e9,"labels":["原5板"]}})


def tick(r, sec, cash, fund=60e6, price=9., vwap=9.5, s=S, closing=False, source="通达信"):
    t = T+sec
    locked = price == 9.
    q = dict(symbol=s, stamp=t, amount=cash, source=source, previous=10, close=price, upper=11.,
             high=10., change=(price/10.-1)*100., down=locked, book=False, lower=9.,
             ask=9. if locked else price+.01, down_book=locked, sell_fund=fund if locked else 0., vwap=vwap)
    r.quote(q,t,closing=closing)


def episode(r, symbol=S, *, real=True, start=0):
    for sec in range(0, 85, 3):
        cash = 1e8 + (sec*500_000 - (30e6 if sec<63 else 0) if real else sec*1000)
        tick(r, start+sec, cash, fund=60e6 if sec<45 else 25e6,
             price=9. if sec<63 else 9.25, s=symbol)


class FloorTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(Path(":memory:"))
        self.addCleanup(self.db.close)

    def test_only_actual_turnover_can_confirm_shrink_or_unseal(self):
        r = radar()
        episode(r, real=False)
        self.assertEqual([e["kind"] for e in r.events],[floor.LOCKED])
        self.assertEqual(r.snapshot(T+84)["floors"],[])
        self.assertEqual(r.floor_rows[S]["sell_seal_peak"],60e6)
        self.assertIn(S,r.hot)

    def test_sequence_minimum_holds_recovery_and_idempotent_failure(self):
        r = radar()
        for sec in range(0, 79, 3):
            tick(r,sec,1e8+sec*.5e6-(30e6 if sec<63 else 0), fund=60e6 if sec<45 else 25e6,price=9 if sec<63 else 9.25)
            if sec==3: self.assertIsNone(r.floor_rows[S]["first_down"])
            if sec==75: self.assertFalse(r.floor_rows[S]["held"])
        self.assertEqual([e["kind"] for e in r.events],[floor.LOCKED,floor.SHRINK,floor.OPEN])
        opened=r.floor_rows[S]
        self.assertEqual((opened["first_down"],opened["unseal_time"],opened["unseal_amount"]),(T,T+78,39e6))
        self.assertEqual(opened["amount60"],60e6)
        tick(r,81,141e6,price=9.52)
        self.assertEqual(r.events[-1]["kind"],floor.STRONG)
        f=r.snapshot(T+81)
        self.assertEqual(f["metrics"]["floorProminentUnsealed"],1)
        flush(self.db,r,f)
        new=radar()
        restore(self.db,new)
        self.assertEqual(new.floor_rows[S]["samples"][-1][0],T+81)
        for sec in (84,87,90,93): tick(new,sec,143e6)
        self.assertEqual([e["kind"] for e in new.events],[floor.RELOCK])
        self.assertEqual(new.floor_rows[S]["re_down_count"],1)
        m=new.snapshot(T+93)["metrics"]
        self.assertEqual((m["floorFailed"],m["floorUnsealed"]),(1,0))
        tick(new,5*3600,150e6,closing=True)
        flush(self.db,new,new.snapshot(T+5*3600))
        self.assertEqual(report(self.db,DAY.isoformat(),timeline=True)["events"][-1]["kind"],floor.CLOSE_DOWN)

    def test_switch_gap_and_cumulative_reset_cannot_manufacture_confirmation(self):
        for after,source,cash in [(16,"通达信",101e6),(6,"腾讯",101e6),(6,"通达信",98e6),(3*3600,"通达信",101e6)]:
            r=radar()
            tick(r,0,100e6)
            tick(r,after,cash,source=source)
            self.assertIsNone(r.floor_rows[S]["first_down"])
            self.assertEqual(r.floor_rows[S]["amount60"],0)

    def test_board_prices_queue_units_and_vwap(self):
        for symbol,lower,raw_lots,fund in [(S,9,1000,90000),("sz301001",8,1000,80000),("sh688787",8,100000,80000)]:
            row=dict(name="样例",stamp="20261207100000",previous=10,close=lower,upper=20-lower,low=lower,
                     high=10,lots=raw_lots,amount=900000,ask=lower,askLots=100,bid=0,bidLots=0)
            result=book(symbol,row,DAY,T,"腾讯")
            self.assertTrue(result["down_book"])
            self.assertEqual((result["lower"],result["sell_fund"],result["vwap"]),(lower,fund,9))
            mismatch = book(symbol,{**row, "lower":lower-.01},DAY,T,"腾讯")
            self.assertIsNotNone(mismatch)
            self.assertIsNone(mismatch["lower"])
            self.assertIsNone(mismatch["down_book"])
            del row["askLots"]
            self.assertIsNone(book(symbol,row,DAY,T,"腾讯")["down_book"])

    def test_tencent_jitter_and_closest_minute_sample(self):
        r = radar()
        for sec, cash, queue, price in [(0,100,60,9), (18,102,60,9), (48,122,25,9),
                                        (70,147,0,9.3), (95,151,0,9.3), (145,154,0,9.3)]:
            tick(r,sec,cash*1e6,fund=queue*1e6,price=price,source="腾讯")
        row = r.floor_rows[S]
        self.assertEqual(len(row["samples"]), 6)
        self.assertEqual(row["amount60"], 3.6e6)  # 3 million over the closest 50-second span.
        self.assertEqual(row["awaySince"], T+70)
        self.assertEqual([e["kind"] for e in r.events], [floor.LOCKED, floor.SHRINK, floor.OPEN])
        self.assertEqual((row["lastLockAt"],row["lastLockAmount"],row["lastLockPeak"]), (T+48,122e6,60e6))
        tick(r, 212, 160e6, price=9.3, source="腾讯")
        self.assertEqual(len(row["samples"]), 1)
        self.assertEqual(row["lastLockAt"],T+48)

    def test_flash_or_consolidation_with_checkpoint_and_cancellation_control(self):
        for seconds, traded, expected in [(48,25e6,True), (270,25e6,True), (270,20e6,False), (630,25e6,False)]:
            with self.subTest(seconds=seconds, traded=traded):
                r = radar()
                for t in (0, 10, 20):
                    tick(r,t,100e6)
                for t in range(24,seconds+1,6):
                    price = 9.31 if t>=seconds else 9.08
                    tick(r,t,100e6+traded,price=price)
                    if t==222:
                        flush(self.db,r)
                        r=radar()
                        restore(self.db,r)
                self.assertEqual(r.floor_rows[S]["held"], expected)
                if expected:
                    self.assertEqual(r.floor_rows[S]["unseal_amount"], traded)
                if seconds>200:
                    self.assertFalse(any(p[2] for p in r.floor_rows[S]["samples"]))

    def test_source_switch_or_short_gap_keeps_anchor_but_requires_new_hold(self):
        for gap, source in ((66,"腾讯"),(12,"通达信")):
            with self.subTest(gap=gap, source=source):
                r = radar()
                for t in (0,20):
                    tick(r,t,100e6,source="腾讯")
                tick(r,23,108e6,price=9.4,source="腾讯")
                t = 23+gap
                tick(r,t,125e6,price=9.4,source=source)
                row = r.floor_rows[S]
                self.assertEqual((row["lastLockAt"],row["lastLockAmount"],row["lastLockPeak"]),
                                 (T+20,100e6,60e6))
                self.assertEqual((len(row["samples"]),row["awaySince"],row["held"]),(1,T+t,False))
                tick(r,t+14,125e6,price=9.4,source=source)
                self.assertFalse(row["held"])
                tick(r,t+15,125e6,price=9.4,source=source)
                self.assertEqual((row["held"],row["unseal_amount"]),(True,25e6))

    def test_lunch_or_counter_rollback_discards_floor_anchor(self):
        for t,cash in ((3*3600,130e6),(28,90e6)):
            r = radar()
            for sec in (0,20):
                tick(r,sec,100e6,source="腾讯")
            tick(r,t,cash,price=9.4,source="通达信")
            tick(r,t+15,cash+40e6,price=9.4,source="通达信")
            row = r.floor_rows[S]
            self.assertEqual((row["lastLockAt"],row["lastLockAmount"],row["lastLockPeak"],row["held"]),
                             (None,None,0,False))

    def test_still_locked_on_new_feed_preserves_peak_for_cancellation_guard(self):
        r = radar()
        for sec in (0,6):
            tick(r,sec,100e6,fund=100e6)
        for sec in (10,28):
            tick(r,sec,101e6,fund=10e6,source="腾讯")
        for sec in (32,50):
            tick(r,sec,125e6,price=9.4,source="腾讯")
        self.assertEqual(r.floor_rows[S]["lastLockPeak"],100e6)
        self.assertFalse(r.floor_rows[S]["held"])

    def test_minute_rate_normalizes_eligible_spans_and_skips_short_samples(self):
        for span in (15,30,60,85):
            r = radar()
            tick(r,0,100e6,source="腾讯")
            if span == 85:
                tick(r,65,165e6,source="腾讯")
            tick(r,span,(100+span)*1e6,source="腾讯")
            self.assertEqual(r.floor_rows[S]["amount60"],60e6 if span>=30 else 0)

    def test_close_updates_book_rebound_and_vwap_without_inventing_an_unseal(self):
        for visible in (False,True):
            r = radar()
            if visible:
                episode(r)
            else:
                for sec in (0,6):
                    tick(r,sec,100e6)
            tick(r,5*3600,200e6,price=9.18,vwap=9.12,closing=True)
            tick(r,5*3600+1,200e6,price=9.18,vwap=9.12,closing=True)
            row = r.floor_rows[S]
            self.assertAlmostEqual(row["rebound"],2)
            self.assertEqual((row["aboveVwap"],row["sell_seal_now"]),(True,0))
            self.assertEqual(sum(e["kind"]==floor.CLOSE_OPEN for e in r.events),int(visible))
            self.assertEqual(row["state"], floor.CLOSE_OPEN if visible else floor.CLOSE_QUIET)

    def test_floor_session_rejects_closing_auction_on_either_clock(self):
        r = radar()
        tick(r,0,100e6)
        row = r.floor_rows[S]
        q = r.quotes[S]
        for wall, quote_wall in (("14:57:00","14:56:59"),("14:57:03","14:57:03"),("14:56:59","14:57:00")):
            floor.observe(row,q,T+1,wall,quote_wall,1e9,r.events,closing=False)
        self.assertEqual(row["updated"],T)

    def test_core_outranks_ordinary_and_cold_with_tencent_request_spacing(self):
        names = [f"sh{i:06}" for i in range(5000)]
        core = set(names[-210:])
        hot = set(names[:1500])
        ring = ScanRing(names)
        seen = {s:[] for s in core}
        cold = set()
        for i in range(260):
            now = 100+i*.55
            batch = ring.batch(now, hot, False, core)
            if i<2: self.assertTrue(set(batch)<=core)
            for symbol in batch:
                if symbol in core: seen[symbol].append(now)
                elif symbol not in hot: cold.add(symbol)
        self.assertTrue(cold)
        for times in seen.values():
            self.assertGreater(len(times),7)
            self.assertTrue(all(15 <= b-a <= 20 for a,b in zip(times,times[1:])))

    def test_floor_watch_counts_all_but_returns_ten_confirmed_live_books(self):
        names = {f"sh{600010+i}":f"样例{i}" for i in range(15)}
        r = radar(names)
        r.update_floor_identity(set(names),{min(names)})
        for i, s in enumerate(names):
            for t in (0,6):
                tick(r,t,100e6,fund=(i+1)*1e6,s=s)
        tick(r,9,100e6,price=9.1,s=max(names))
        frame = r.snapshot(T+9)
        self.assertEqual(frame["metrics"]["floorWatchCount"],14)
        self.assertEqual([row["sell_seal_now"] for row in frame["floorWatch"]],[i*1e6 for i in range(1,11)])
        self.assertTrue(frame["floorWatch"][0]["riskBlocked"])
        self.assertFalse(frame["floors"])
        self.assertFalse(r.snapshot(T+90)["floorWatch"])

    def test_five_distinct_opens_across_bucket_boundary_queue_one_wave(self):
        names=[S,"sh600124","sh600125","sh600126","sh600127"]
        row=dict(held=True,riskBlocked=False,labels=["观察池"],concepts=["信创"])
        rows=[]
        generated=[]
        for i,offset in enumerate((500,540,590,610,675)):
            now=T+offset
            rows.append(dict(row,symbol=names[i],name=names[i],unseal_time=now,prominent=i==0))
            frame={"updated":now,"floors":rows}
            event=dict(kind=floor.OPEN,symbol=names[i],stamp=now,cycle=1,amount=25e6,change=-7)
            wave=[item for item in floor_notices(frame,[event]) if item[0].startswith("floor-wave:")]
            generated.extend(wave)
            flush(self.db,radar(),frame,wave)
        self.assertEqual(len({key for key,_ in generated}),2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM limit_radar_alert WHERE key LIKE 'floor-wave:%'").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM sprite_alert_jobs").fetchone()[0],1)

    def test_relative_threshold_and_growth_board_rebound(self):
        symbol="sz300001"
        r=radar({symbol:"双创样例"})
        r.floor_meta[symbol]={"previousAmount":100e6}
        for sec in range(0,85,3):
            tick(r,sec,1e8+sec*100000,fund=10e6,price=9 if sec<63 else 9.27,s=symbol)
        self.assertFalse(r.floor_rows[symbol]["held"])
        tick(r,87,109e6,price=9.36,s=symbol)
        self.assertTrue(r.floor_rows[symbol]["held"])

    def test_only_prominent_nonrisk_alerts_and_persistent_wave_dedup(self):
        symbols=[S,"sh600124","sh600125","sh600126"]
        r=radar({s:s for s in symbols})
        r.update_floor_identity(set(),{symbols[-1]})
        for s in symbols: episode(r,s)
        frame=r.snapshot(T+84)
        alerts=list(floor_notices(frame,r.events))
        self.assertEqual(len(alerts),2)
        self.assertTrue(any("3 只" in line for _,line in alerts))
        self.assertFalse(any(symbols[-1] in key for key,_ in alerts))
        flush(self.db,r,frame,alerts)
        flush(self.db,r,{**frame,"updated":T+100},[("floor-wave:"+str(int(T+100)),"重复")])
        self.assertEqual(self.db.execute("SELECT count(*) FROM limit_radar_alert").fetchone()[0],2)
        for sec in (87,90,93):tick(r,sec,150e6)
        self.assertIn("回封跌停",list(floor_notices(r.snapshot(T+93),r.events))[0][1])
        for hour,minute in ((9,34),(12,0),(14,57)):
            stamp=dt.datetime.combine(DAY,dt.time(hour,minute),SHANGHAI).timestamp()
            self.assertEqual(list(floor_notices({**frame,"updated":stamp},r.events)),[])

    def test_watch_risk_and_prior_session_metadata_are_point_in_time(self):
        prior={"stocks":[{"symbol":S,"streak":5}],"capacity":[{"symbol":S}],"lhb":{S[2:]:{}},
               "marketQuotes":{S:{"amount":"300000000"}},"risk":{"sz000002":{"excluded":True}}}
        self.db.execute("INSERT INTO session VALUES(?,?)",("2026-12-04",json.dumps(prior)))
        self.db.execute("INSERT INTO session VALUES(?,?)",(DAY.isoformat(),json.dumps({"stocks":[{"symbol":S,"streak":8}]})))
        meta=floor_metadata(self.db,{S:"样例","sz000002":"样例2","sz000003":"*ST样例"},DAY,prior)
        self.assertEqual(meta[S]["labels"],["原5板","容量Top100","昨日龙虎榜"])
        self.assertTrue(meta["sz000002"]["riskBlocked"] and meta["sz000003"]["riskBlocked"])
        extra = floor_metadata(self.db, {"sz000005":"观察样例"}, DAY, prior, {"sz000005"}, {"sz000005"})
        live = Radar(DAY.isoformat(), {"sz000005":"观察样例"}, [], {}, extra)
        self.assertEqual(live.floor_identity("sz000005"), dict(labels=["观察池"],prominent=True,riskBlocked=True))
        live.update_floor_identity(set(), set())
        self.assertEqual(live.floor_identity("sz000005"), dict(labels=[],prominent=False,riskBlocked=False))
        now=dt.datetime.fromtimestamp(T,SHANGHAI)
        for i,(title,source,t,code) in enumerate([("重大诉讼公告","cninfo",T-20,S),
                ("不存在重大诉讼","cninfo",T-20,"sz000001"),("公布退市风险","cls",T-30,"sz000002"),
                ("终止重大重组","cninfo",T+40,"sz000003"),("终止重大重组","cninfo",T-17*86400,"sz000004")]):
            seen=dt.datetime.fromtimestamp(t,SHANGHAI).isoformat()
            self.db.execute("INSERT INTO catalyst_event VALUES(?,?,?,?,?)",(source,str(i),seen,seen,json.dumps({"title":title,"stocks":{code:"样例"}})))
        self.assertEqual(formal_floor_risks(self.db,now),{S})

    def test_floor_seat_uses_only_confirmed_right_side_signals_and_risk_blocks(self):
        day=DAY.isoformat()
        r=radar()
        episode(r)
        flush(self.db,r)
        with patch("market_ladder.limit.seats.time.time",return_value=T+84):
            adjust(self.db,day,S,"add",set())
        pool=extend_pool(self.db,None,day,set())
        stock=pool["stocks"][0]
        self.assertTrue(stock["radarFloor"] and stock["floorHeld"])
        tape=Tape([stock],{})
        def send(sec,price,cash):
            return tape.ingest(Snapshot(S,T+sec,price,cash,cash/9.5,11,"腾讯",10))[1]
        self.assertEqual(send(87,9.4,145e6),[])
        self.assertEqual(send(90,9.49,149e6),[])
        self.assertEqual(send(93,9.55,155e6)[0]["kind"],"弱转强")
        self.assertEqual(send(96,11,159e6)[0]["kind"],"反核涨停")
        for sec in (99,102,105):tick(r,sec,160e6+sec)
        flush(self.db,r)
        tape.stocks[S]=extend_pool(self.db,None,day,set())["stocks"][0]
        failure=send(108,9,161e6)
        self.assertEqual(failure[0]["kind"],"回封跌停警示")
        self.assertEqual(len(list(event_cards(failure,{S:stock}))),1)
        r.update_floor_identity(set(),{S})
        flush(self.db,r)
        self.assertEqual(extend_pool(self.db,None,day,set())["stocks"],[])
        with self.assertRaisesRegex(ValueError,"排雷"):
            adjust(self.db,day,S,"add",set())

    def test_close_archive_fills_only_confirmed_floor_final_state(self):
        r=radar()
        episode(r)
        f=r.snapshot(T+84)
        flush(self.db,r,f)
        archive=dict(date=DAY.isoformat(),captured="2026-12-07T15:15:00+08:00",marketQuotes={S:{"close":"9.4","lower":"9"}})
        settle_archived_floors(self.db, {**archive, "captured":"未知"})
        self.assertEqual(report(self.db,DAY.isoformat())["floors"][0]["state"],floor.OPEN)
        settle_archived_floors(self.db, {**archive, "captured":"2026-12-07T15:15:00"})
        settle_archived_floors(self.db,archive)
        result=report(self.db, DAY.isoformat(), timeline=True)
        self.assertEqual(result["floors"][0]["state"], floor.CLOSE_OPEN)
        self.assertEqual(sum(e["kind"]==floor.CLOSE_OPEN for e in result["events"]),1)
