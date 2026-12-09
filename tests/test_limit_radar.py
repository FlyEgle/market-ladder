import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

from market_ladder.core.db import open_database
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.limit_radar import EastPools, MarketBooks, ScanRing, book
from market_ladder.limit.alerts import notices
from market_ladder.limit.engine import Radar
from market_ladder.limit.hours import closing_auction
from market_ladder.limit.runner import phase, run_day
from market_ladder.limit.seats import adjust, extend_pool
from market_ladder.limit.store import add_close_groups, flush, reconcile, report, restore, update_archived_groups
from market_ladder.sprite.engine import Tape
from market_ladder.core.models import Snapshot
from market_ladder.feeds.live import tdx_ready
from market_ladder.sprite.alerts import event_cards

DAY=dt.date(2026,12,4)
STAMP=DAY.isoformat()
S="sh600000"


def at(hms):
    return dt.datetime.combine(DAY,dt.time.fromisoformat(hms),SHANGHAI).timestamp()


def quote(t,s=S,hit=True,source="通达信"):
    return {"symbol":s,"name":"测试","close":11 if hit else 10.8,"high":11,"upper":11,"change":10 if hit else 8,
            "previous":10,"stamp":t,"amount":2e7,"down":False,"book":hit,"fund":2e6 if hit else None,"source":source}


def radar(count=1):
    names={f"sh{600000+i}":f"测试{i}" for i in range(count)}
    return Radar(STAMP,names,[{"kind":"concept","name":"电网","symbols":list(names)}],{S:2})


class RadarTests(unittest.TestCase):
    def test_old_close_and_unpublished_frame_have_live_sector_list(self):
        self.assertEqual(report(self.db,STAMP)["liveSectors"],[])
        with self.db:
            self.db.execute("INSERT INTO limit_radar_day VALUES(?,?)",(STAMP,json.dumps({"metrics":{},"status":"收盘核验"})))
        self.assertEqual(report(self.db,STAMP)["liveSectors"],[])

    def setUp(self):
        self.db=open_database(Path(":memory:"))
        self.addCleanup(self.db.close)

    def test_brief_touch_then_retreat_never_creates_a_break_or_reseal(self):
        t = at("09:30:00")
        for fell in (True,False):
            with self.subTest(price_fell=fell):
                r = radar()
                r.quote(quote(t),t)
                r.pool("broken",{S:{"fbt":t,"zbc":1}},t+1)
                r.quote({**quote(t+3,hit=not fell),"book":False},t+3)
                r.pool("broken",{S:{"fbt":t,"zbc":1}},t+10)
                row = r.rows[S]
                self.assertEqual((row["state"],row["open_count"],row["seal_now"]),("触板",0,0))
                self.assertEqual([e["kind"] for e in r.events],["触板"])
                self.assertFalse(list(notices(r.snapshot(t+10),r.events,{}, {S})))
                for delta in (12,15,18):
                    r.quote(quote(t+delta),t+delta)
                self.assertEqual((row["state"],row["open_count"],row["first_seal"]),("封板",0,t+12))
                for delta in (21,24):
                    r.quote({**quote(t+delta),"book":False},t+delta)
                self.assertEqual((row["state"],row["open_count"]),("开板",1))

    def test_touch_only_excluded_until_close_pool_confirms_in_either_arrival_order(self):
        t = at("14:56:53")
        end = at("15:00:00")
        for order in ((), ("quote","pool"), ("pool","quote")):
            with self.subTest(order=order):
                r = radar(2)
                other = "sh600001"
                r.quote(quote(t-6,other),t-6)
                r.quote(quote(t,other),t)
                r.quote(quote(t),t)
                r.quote(quote(t+3,hit=False),t+3)
                for i, source in enumerate(order or ("quote",)):
                    if source == "quote":
                        r.quote(quote(end+i,hit=False),end+i,closing=True)
                    else:
                        r.pool("broken",{S:{"zbc":0}},end+i,closing=True)
                f = r.snapshot(end+2)
                self.assertEqual({r["symbol"] for r in f["broken"]}, {S} if order else set())
                self.assertEqual(f["metrics"]["blowRate"], .5 if order else 0)
                self.assertEqual(r.rows[S]["state"], "炸板收盘" if order else "触板")
                self.assertEqual(sum(e["kind"]=="炸板收盘" for e in r.events), int(bool(order)))
                self.assertEqual(r.rows[S]["open_count"],0)
                self.assertIsNone(r.rows[S]["first_seal"])

    def test_highest_and_alert_follow_confirmed_seals_including_a_break(self):
        r = radar(3)
        t = at("10:00:00")
        higher, tied = "sh600001","sh600002"
        r.previous.update({higher:5, tied:2})
        for symbol in (higher,tied):
            r.quote(quote(t,symbol),t)
        before = r.snapshot(t)["metrics"]
        self.assertEqual([x["symbol"] for x in before["highest"]],[higher])
        self.assertEqual(before["confirmedHeight"],0)
        r.quote(quote(t),t)
        r.quote(quote(t+6),t+6)
        for offset, kind in ((9,"开板"),(72,"回封")):
            if kind=="回封":
                r.quote(quote(t+offset-6),t+offset-6)
            r.quote(quote(t+offset,hit=kind=="回封"),t+offset)
            frame = r.snapshot(t+offset)
            self.assertEqual(frame["metrics"]["highest"],[dict(symbol=S,name="测试0",level=3,state=kind)])
            self.assertEqual(frame["metrics"]["confirmedHeight"],3)
            alerts = list(notices(frame,[r.events[-1]],before,set()))
            self.assertTrue(any("高标" in line and kind in line for _,line in alerts))
            before = frame["metrics"]

    def test_feishu_sentiment_waits_for_time_and_coverage_without_spending_daily_keys(self):
        r = radar()
        prev = {}
        def sample(hms, **changes):
            nonlocal prev
            t = at(hms)
            f = r.snapshot(t)
            f["metrics"].update({"premium":-1,"previousCount":22,"premiumSamples":11,
                                 "blowRate":.5,"touched":15,**changes})
            alerts = list(notices(f,[],prev,set()))
            flush(self.db,r,f,alerts)
            prev = f["metrics"]
            return [key for key,_ in alerts]
        self.assertEqual(sample("09:30:10",touched=2),[])
        self.assertEqual(sample("09:34:59"),[])
        self.assertEqual(sample("09:35:00",previousCount=12,premiumSamples=9),[])
        self.assertEqual(sample("09:35:01",premiumSamples=10),[])
        self.assertEqual(sample("09:35:02"),["premium-negative"])
        self.assertEqual(sample("09:44:59"),[])
        self.assertEqual(sample("09:45:00",touched=14),[])
        self.assertEqual(sample("09:45:01",blowRate=.4),[])
        self.assertEqual(sample("09:45:02"),["blow-40"])
        self.assertEqual(sample("09:45:04"),[])
        sample("09:46:00",premium=1,blowRate=.2)
        sample("09:47:00")
        keys = {k for k, in self.db.execute("SELECT key FROM limit_radar_alert")}
        self.assertEqual(keys,{"premium-negative","blow-40"})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM sprite_alert_jobs").fetchone()[0],2)

    def test_overlapping_concepts_choose_specific_name_across_frames_and_restarts(self):
        r = radar()
        t = at("10:01:00")
        f = r.snapshot(t)
        def group(name, size, codes):
            return {"name":name,"size":size,"members":[{"symbol":s,"name":s,"time":t} for s in codes]}
        f["sectors"] = [group("过宽",251,"abc"), group("大题材",250,"abc"),
                        group("窄主线",12,"abc"), group("近似别名",20,"abcd"),group("独立",250,"xyz")]
        alerts = list(notices(f,[],{},set()))
        self.assertEqual({k for k,_ in alerts},{"sector:窄主线","sector:独立"})
        flush(self.db,r,f,alerts)
        f["sectors"] = [group("延迟上报的别名",8,"abc")]
        flush(self.db,radar(),f,notices(f,[],{},set()))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM limit_radar_alert").fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM sprite_alert_jobs").fetchone()[0],1)

    def test_close_strength_uses_all_same_day_members_and_preserves_observed_ticks(self):
        r = radar(3)
        t = at("15:03:00")
        r.pool("sealed",{S:{"fbt":t-30,"zbc":0}},t,closing=True)
        frame = {**r.snapshot(t),"status":"盘后补录","ready":True}
        session = {"date":STAMP,"captured":"2026-12-04T15:30:00+08:00","membership":r.groups,
                   "marketQuotes":{S:{"close":"11","previous":"10"},"sh600001":{"close":"9.6","previous":"10"},
                                   "sh600002":{"close":"5","previous":0}}}
        self.assertFalse(add_close_groups(frame,{**session,"date":"2026-12-03"}))
        self.assertFalse(add_close_groups({**frame,"status":"盘中采集"},session))
        self.assertFalse(add_close_groups(frame,{**session,"marketQuotes":{}}))
        self.assertIsNone(frame["groups"][0]["average"])
        flush(self.db,r,frame)
        update_archived_groups(self.db, session)
        fresh = report(self.db,STAMP)
        self.assertEqual((fresh["groups"][0]["average"],fresh["groups"][0]["sample"]),(3,2))
        self.assertEqual(fresh["groupQuoteArchive"],session["captured"])
        self.assertEqual((fresh["coverage"]["quotes"],fresh["updated"],fresh["metrics"]),(0,t,frame["metrics"]))
        self.assertTrue(add_close_groups(frame,session))
        self.assertEqual(fresh["stocks"],frame["stocks"])

    def test_auction_seconds_first_seen_six_seconds_open_reseal_close(self):
        r=radar(2)
        auction=at("09:25:05")
        r.quote(quote(auction),auction)
        self.assertTrue(r.rows[S]["auctionLimit"])
        s="sh600001"
        t=at("09:30:00")
        r.quote(quote(t+1,s),t+2)
        flush(self.db,r)
        self.assertEqual(report(self.db,STAMP)["events"][0]["kind"],"触板")
        self.assertLessEqual(self.db.execute("SELECT first_touch FROM intraday_limit WHERE symbol=?",(s,)).fetchone()[0]-t,3)
        for seconds in (5,7):
            r.quote(quote(t+seconds,s),t+seconds)
        self.assertEqual(r.rows[s]["state"],"触板")
        r.quote(quote(t+8,s),t+8)
        self.assertEqual(r.rows[s]["state"],"封板")
        r.pool("sealed",{s:{"fbt":t+1,"lbt":t+1,"zbc":0}},t+9)
        self.assertEqual(r.snapshot(t+9)["metrics"]["medianSeenMinusFbt"],1)
        for sec,hit in [(10,False),(13,False),(16,True),(19,True),(22,True)]:
            r.quote(quote(t+sec,s,hit),t+sec)
        self.assertEqual((r.rows[s]["state"],r.rows[s]["open_count"]),("回封",1))
        r.quote(quote(at("14:59:59"),s,False),at("15:00:01"),closing=True)
        self.assertEqual(r.rows[s]["state"],"回封")
        end=at("15:00:04")
        r.quote(quote(end,s,False),end,closing=True)
        self.assertEqual(r.rows[s]["state"],"炸板收盘")
        frame=r.snapshot(end)
        flush(self.db,r,{**frame,"ready":True})
        new=radar(2); restore(self.db,new)
        self.assertEqual(new.rows[s]["open_count"],1)
        events=report(self.db,STAMP,timeline=True)["events"]
        self.assertEqual([e["kind"] for e in events if e["symbol"]==s],["触板","封板","开板","回封","炸板收盘"])
        self.assertEqual(new.rows[S]["board_level"],3)

    def test_closing_auction_freezes_books_pools_metrics_and_alerts(self):
        r = radar()
        before = at("14:56:40")
        r.quote(quote(before,source="腾讯"),before)
        r.quote(quote(before+18,source="腾讯"),before+18)
        base = r.snapshot(before+18)
        events = list(r.events)
        for hms in ("14:57:00","14:57:03","14:59:40","14:59:59"):
            now = at(hms)
            r.quote({**quote(now,source="腾讯"), "book":False},now)
            r.pool("broken",{S:{"zbc":9}},now)
            r.pool("sealed",{S:{"fbt":before,"lbt":before}},now)
            self.assertEqual(r.rows[S]["state"],"封板")
            self.assertEqual(r.rows[S]["open_count"],0)
            self.assertEqual(r.snapshot(now)["metrics"]["blowRate"],base["metrics"]["blowRate"])
            self.assertEqual(r.events,events)
            self.assertEqual(list(notices(r.snapshot(now),r.events,{}, {S})),[])
        close = at("15:00:06")
        r.quote(quote(at("14:59:40"),hit=False),close,closing=True)
        r.pool("broken",{S:{"stamp":at("14:59:40"),"zbc":12}},close,closing=True)
        self.assertEqual(r.rows[S]["state"],"封板")
        r.quote({**quote(close),"book":False,"fund":None},close,closing=True)
        r.pool("sealed",{S:{"fbt":before,"lbt":before,"zbc":2,"fund":3000000}},close+4,closing=True)
        self.assertEqual((r.rows[S]["state"],r.rows[S]["open_count"],r.rows[S]["seal_now"]),
                         ("封板收盘",2,3000000))
        self.assertEqual([e["kind"] for e in r.events[len(events):]],["封板收盘"])

    def test_tencent_18_second_books_take_precedence_over_both_pool_directions(self):
        r=radar()
        t=at("10:00:00")
        for sec in (0,18):
            r.quote(quote(t+sec,source="腾讯"),t+sec)
        for sec in (27,35,43):
            r.pool("broken",{S:{"zbc":4}},t+sec)
        self.assertEqual((r.rows[S]["state"],r.rows[S]["open_count"]),("封板",0))
        r.quote(quote(t+44,hit=False,source="腾讯"),t+44)
        for sec in (52,61):
            r.pool("sealed",{S:{"fbt":t,"lbt":t,"zbc":4}},t+sec)
        self.assertEqual((r.rows[S]["state"],r.rows[S]["open_count"]),("开板",1))
        for sec in (62,80):
            r.quote(quote(t+sec,source="腾讯"),t+sec)
        self.assertEqual([e["kind"] for e in r.events],["触板","封板","开板","回封"])
        r.pool("broken",{S:{"zbc":2}},t+106)
        self.assertEqual((r.rows[S]["state"],r.rows[S]["open_count"]),("开板",2))

    def test_stock_alert_cooldown_survives_new_radar_and_suppresses_opposite_direction(self):
        t=at("14:54:00")
        for sec,kind in [(0,"开板"),(18,"回封"),(45,"开板"),(59,"回封"),(60,"回封")]:
            r=radar()
            frame=r.snapshot(t+sec)
            event=dict(symbol=S,kind=kind,level=3,stamp=t+sec,name="样例")
            flush(self.db,r,frame,notices(frame,[event],{},{S}))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM sprite_alert_jobs").fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM limit_radar_alert").fetchone()[0],2)

    def test_noncontinuous_frames_cannot_emit_sentiment_or_delayed_turns(self):
        r=radar()
        for hms in ("09:25:05","11:31:00","14:57:00","15:00:00"):
            t=at(hms)
            frame=r.snapshot(t)
            frame["metrics"].update(touched=100,blowRate=.919,premium=-3,premiumSamples=40,previousCount=40)
            event=dict(kind="开板",symbol=S,name="样例",level=5,stamp=at("14:56:58"))
            self.assertEqual(list(notices(frame,[event],{}, {S})),[])
        for hms,expected in [("14:56:59","trade"),("14:57:00","closing_auction"),
                             ("14:59:59","closing_auction"),("15:00:00","close")]:
            self.assertEqual(phase(dt.datetime.fromtimestamp(at(hms),SHANGHAI)),expected)

    def test_edge_cards_delivered_after_aggregation_and_dirty_auction_card_expires(self):
        from market_ladder.sprite.alerts import AlertWorker
        worker = AlertWorker.__new__(AlertWorker)
        worker.day, worker.stocks = STAMP, {}
        worker.channel = lambda: ("https://open.feishu.cn/open-apis/bot/v2/hook/test","")
        worker.post = Mock(return_value=("sent",0))
        for hms in ("11:29:58","11:30:00","14:56:58"):
            t = at(hms)
            r = radar()
            flush(self.db, r, r.snapshot(t),[(hms,hms)])
            worker.stage_cards(self.db,t+3)
            worker.deliver_next(None,self.db,t+3)
            self.assertEqual(self.db.execute("SELECT state FROM sprite_cards WHERE stamp=?",(t,)).fetchone(),("sent",))
        # A dirty card staged by an older worker can already be pending when delivery resumes.
        t = at("14:57:05")
        self.db.execute("INSERT INTO sprite_cards VALUES(?,?,?,?,?)",(STAMP,"limit:dirty",t,"{}","pending"))
        self.db.execute("""INSERT INTO sprite_card_delivery(day,id,recipient,due,priority)
            SELECT day,'limit:dirty',recipient,?,0 FROM sprite_card_delivery LIMIT 1""",(t,))
        worker.deliver_next(None,self.db,t+3)
        self.assertEqual(self.db.execute("SELECT state FROM sprite_cards WHERE id='limit:dirty'").fetchone(),("expired",))
        self.assertEqual(worker.post.call_count,3)
        self.assertFalse(closing_auction(None))

    def test_gap_and_lunch_break_cannot_confirm_seal_or_backdate(self):
        r=radar()
        for time in ("11:30:00","13:00:00","13:00:04"):
            t=at(time); r.quote(quote(t),t)
        self.assertEqual(r.rows[S]["state"],"触板")
        t=at("13:00:06")
        r.quote(quote(t),t)
        self.assertEqual(r.rows[S]["state"],"封板")
        r.quote(quote(t-10,hit=False),t+1)
        self.assertEqual(r.rows[S]["state"],"封板")

    def test_collector_flushes_pending_turn_using_last_session_frame_time(self):
        from market_ladder.limit import runner
        for hms in ("11:29:58","14:56:58"):
            with self.subTest(hms=hms):
                t = at(hms)
                r = radar()
                for when in (t-10,t-4):
                    r.quote(quote(when),when)
                flush(self.db,r)
                instants = iter((t-1,t,t+3,t+86400))
                wall = [t-1]
                def advance(tz):
                    wall[0] = next(instants)
                    return dt.datetime.fromtimestamp(wall[0],tz)
                dates = Mock(wraps=dt.datetime)
                dates.now.side_effect = advance
                timing = Mock(time=lambda:wall[0],monotonic=lambda:wall[0])
                source = Mock(until=0)
                books = Mock(tencent_next={})
                books.status.return_value = {"active": "legacy"}
                books.batch.side_effect = [[quote(t-1)],[quote(t,hit=False)]]
                pool = Mock()
                pool.__enter__ = Mock(return_value=pool)
                pool.__exit__ = Mock(return_value=False)
                pool.submit.return_value.done.return_value = False
                with (patch.object(runner,"dt",SimpleNamespace(time=dt.time,datetime=dates)),
                      patch.object(runner,"time",timing), patch.object(runner,"ThreadPoolExecutor",return_value=pool),
                      patch.object(runner,"context",return_value=(r.universe,r.groups,r.previous,"本地回放",True,{})),
                      patch.object(runner,"read_excluded_codes",return_value=set()),
                      patch.object(runner,"formal_floor_risks",return_value=set()),
                      patch.object(runner,"watch_set",return_value={S}),patch.object(runner,"ScanRing") as ring,
                      patch.object(runner,"MarketBooks",return_value=books),patch.object(runner,"EastPools",return_value=source)):
                    ring.return_value.batch.return_value = [S]
                    ring.return_value.due = {}
                    run_day(Path(":memory:"),self.db,DAY)
                frame = report(self.db,STAMP)
                self.assertEqual(frame["updated"],t)
                self.assertEqual(frame["metrics"]["broken"],1)
                self.assertEqual(self.db.execute("SELECT queued_at FROM limit_radar_alert WHERE key=?",
                                                 (f"{S}:开板:{t}",)).fetchone(),(t,))
                self.assertEqual(self.db.execute("SELECT count(*) FROM sprite_alert_jobs WHERE stamp=?",(t,)).fetchone(),(1,))

    def test_run_day_samples_heat_once_and_finishes_close_even_on_timeout(self):
        from market_ladder.limit import runner
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                instants = iter(at(t) for t in ("14:59:59","15:00:00","15:03:59","15:05:00","15:05:01"))
                wall = at("14:59:59")
                def now(tz):
                    nonlocal wall
                    wall = next(instants)
                    return dt.datetime.fromtimestamp(wall,tz)

                sampled_at = []
                def sample(db, stamp):
                    db.execute("SELECT 1")  # SQLite enforces the owning thread.
                    sampled_at.append(wall)
                    if timeout:
                        raise requests.Timeout()

                books = Mock(tencent_next={})
                books.status.return_value = {"active": "eltdx", "node": "test-node"}
                books.batch.side_effect = lambda symbols,day: [quote(wall)]
                dates = Mock(wraps=dt.datetime)
                dates.now.side_effect = now
                with (patch.object(runner,"dt",SimpleNamespace(time=dt.time,datetime=dates)),
                      patch.object(runner,"time",Mock(time=lambda:wall,monotonic=lambda:wall)),
                      patch.object(runner,"context",return_value=({S:"测试"},[],{},"回放",True,{})),
                      patch.object(runner,"read_excluded_codes",return_value=set()),
                      patch.object(runner,"EastPools",return_value=Mock(until=at("15:06:00"))),
                      patch.object(runner,"MarketBooks",return_value=books),
                      patch.object(runner,"ScanRing") as ring,
                      patch.object(runner,"sample_close_heat",side_effect=sample) as sampled):
                    ring.return_value.batch.return_value = [S]
                    ring.return_value.due = {}
                    run_day(Path(":memory:"),self.db,DAY)
                sampled.assert_called_once_with(self.db,STAMP)
                self.assertEqual(sampled_at,[at("15:00:00")])
                self.assertEqual(books.batch.call_count,3)
                frame=report(self.db,STAMP)
                self.assertEqual((frame["status"],frame["updated"]),("收盘核验",at("15:05:00")))
                self.assertEqual(frame["quoteEngine"], books.status.return_value)

    def test_east_first_seal_without_future_leak_and_close_conflict(self):
        r=radar()
        t=at("10:00:00")
        r.pool("sealed",{S:{"fbt":t+20}},t)
        self.assertNotIn(S,r.rows)
        r.pool("sealed",{S:{"fbt":t,"lbt":t}},t+2)
        self.assertEqual(r.rows[S]["state"],"触板")
        r.pool("sealed",{S:{"fbt":t,"lbt":t}},t+18)
        r.quote(quote(at("15:00:00")),at("15:00:01"),closing=True)
        r.pool("broken",{S:{"zbc":2}},at("15:00:10"),closing=True)
        frame=r.snapshot(at("15:01:00"))
        flush(self.db,r,{**frame,"ready":True,"closePools":{"broken":True}})
        session={"date":STAMP,"issues":[],"stocks":[{"symbol":S,"code":S[2:],"streak":3,"amount":1}]}
        reconcile(self.db,session,{S[2:]:{"fbt":100001,"zbc":2}})
        self.assertEqual(session["stocks"][0]["firstSeal"],"10:00:00")
        self.assertIn(S,session["limitRadar"]["conflicts"])

    def test_sector_order_metrics_and_idempotent_aggregated_alerts(self):
        r=radar(4)
        t=at("10:00:00")
        for s,offset in zip(r.universe,(0,9,600,601)):
            r.pool("sealed",{s:{"fbt":t+offset,"lbt":t+offset}},t+offset+6)
        r.pool("yesterday",{S:{"change":-2}},t+607)
        r.pool("down",{S:{}},t+607)
        f=r.snapshot(t+607)
        self.assertEqual([x["role"] for x in f["sectors"][0]["members"]],["先手","10分钟跟风","10分钟跟风","后续"])
        self.assertEqual((f["metrics"]["premium"],f["metrics"]["promotion"],f["metrics"]["down"]),(-2,1,1))
        messages=list(notices(f,r.events,{"premium":0},{S}))
        self.assertTrue(any(k.startswith("sector:") for k,_ in messages))
        self.assertEqual(sum(k.startswith("sh") for k,_ in messages),1)
        flush(self.db,r,f,messages); flush(self.db,r,f,messages)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM sprite_alert_jobs").fetchone()[0],1)

    def test_date_prices_and_share_units(self):
        self.assertTrue(tdx_ready({"last_close":10,"servertime":"9:25:05.000"}))
        t=at("09:25:05")
        row={"name":"测试","stamp":"20261204092505","previous":10,"close":12,"open":12,"high":12,"upper":12,
             "bid":12,"ask":0,"bidLots":100,"amount":100000}
        self.assertEqual(book("sh688001",row,DAY,t,"腾讯")["fund"],120000)
        self.assertEqual(book("sz300001",row,DAY,t,"腾讯")["fund"],120000)
        late={**row,"stamp":"20261204153934"}
        self.assertIsNotNone(book("sh688001",late,DAY,at("15:40:00"),"腾讯"))
        self.assertIsNone(book("sh688001",late,DAY,t,"腾讯"))
        for update in ({"stamp":"20261203092505"},{"amount":0},{"name":"*ST测试"},{"upper":13}):
            self.assertIsNone(book("sh688001",{**row,**update},DAY,t,"腾讯"))

    def test_star_bid_lots_are_independent_of_cumulative_volume_units(self):
        price = 111.52
        row = dict(name="海天瑞声", stamp="20261204140000", previous=92.93, close=price,
                   high=price, low=100, upper=price, bid=price, ask=0, bidLots=7535, amount=630_000_000)
        for source, volume in (("腾讯", 6_000_000), ("通达信", 60_000)):
            with self.subTest(source=source):
                result = book("sh688787", {**row, "lots": volume}, DAY, at("14:00:00"), source)
                self.assertTrue(result["book"])
                self.assertEqual(result["fund"], 84_030_320)
                self.assertEqual(result["vwap"], 105)

    def test_close_pool_deadline_and_retry_after(self):
        provider=EastPools(); self.addCleanup(provider.http.close)
        response=Mock(status_code=429,headers={"Retry-After":"90"})
        response.raise_for_status.side_effect=requests.HTTPError()
        with patch.object(provider.http,"get",return_value=response) as fetch, patch("time.monotonic",return_value=100):
            with self.assertRaises(requests.HTTPError): provider.fetch("sealed",DAY)
            with self.assertRaisesRegex(RuntimeError,"冷却"): provider.fetch("broken",DAY)
            self.assertGreaterEqual(provider.until,190)
            fetch.assert_called_once()
        provider.until=0
        response.raise_for_status.side_effect=None
        response.status_code=200
        response.json.return_value={"data":{"qdate":20261203,"pool":[]}}
        with patch.object(provider.http,"get",return_value=response), self.assertRaises(ValueError):
            provider.fetch("sealed",DAY)

    def test_close_only_never_invents_intraday_transitions_and_cards_coalesce(self):
        r=radar()
        t=at("15:32:00")
        r.pool("broken",{S:{"fbt":at("09:32:00"),"zbc":2}},t,closing=True,source="盘后补录·东财")
        self.assertEqual([e["kind"] for e in r.events],["炸板收盘"])
        self.assertIsNone(r.rows[S]["first_touch"])
        cards=list(event_cards([{"kind":"涨停雷达摘要","lines":["甲"]},{"kind":"涨停雷达摘要","lines":["乙"]}],{}))
        self.assertEqual(len(cards),1)
        self.assertIn("甲\n乙",cards[0][1]["card"]["elements"][0]["text"]["content"])

    def test_watch_seats_separate_limits_and_day_scope(self):
        r=radar(10)
        t=at("10:00:00")
        for s in r.universe:
            r.quote(quote(t,s),t)
        flush(self.db,r)
        for s in list(r.universe)[:8]:
            adjust(self.db,STAMP,s,"add",set())
        self.assertIn("已在",adjust(self.db,STAMP,S,"add",set())["message"])
        with self.assertRaisesRegex(ValueError,"已满"):
            adjust(self.db,STAMP,"sh600008","add",set())
        regular={"stocks":[{"symbol":f"sz{300000+i}"} for i in range(52)]}
        self.assertEqual(len(extend_pool(self.db,regular,STAMP,set())["stocks"]),60)
        self.assertIsNone(extend_pool(self.db,None,"2026-12-07",set()))
        adjust(self.db,STAMP,S,"remove",set())
        self.assertEqual(adjust(self.db,STAMP,"sh600008","add",set())["count"],8)

    def test_paced_hot_cold_and_fallback(self):
        names=list(radar(750).universe)
        for primary,minimum in [(True,3),(False,15)]:
            ring=ScanRing(names)
            hits={}
            for tick in range(602):
                now=100+tick/10
                batch=ring.batch(now,set(names[:20]),primary)
                self.assertLessEqual(len(batch),80)
                for s in batch:
                    hits.setdefault(s,[]).append(now)
            self.assertEqual(len(hits),750)
            for s in names[:20]:
                self.assertTrue(all(t2-t1>=minimum-.001 for t1,t2 in zip(hits[s],hits[s][1:])))
                self.assertGreaterEqual(len(hits[s]),3 if not primary else 17)
        for hms,expected in [("09:25:04","idle"),("09:25:05","auction"),("09:29:55","trade"),("12:00:00","idle"),("15:00:00","close")]:
            self.assertEqual(phase(dt.datetime.fromtimestamp(at(hms),SHANGHAI)),expected)

    def test_temporary_first_sweep_suppressed_reseal_retained(self):
        for temp in (False,True):
            tape=Tape([{"symbol":S,"radarTemporary":temp}],{})
            t=at("10:00:00"); amount=1e8
            emitted=[]
            for offset,p in [(0,10.85),(3,11),(6,10.92),(9,11)]:
                pt=Snapshot(S,t+offset,p,amount+offset*2e6,(amount+offset*2e6)/10.5,11,"通达信",10)
                emitted.extend(e["kind"] for e in tape.ingest(pt)[1])
            self.assertEqual("扫板冲板" in emitted,not temp)
            self.assertIn("分歧转一致",emitted)
