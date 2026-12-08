import datetime as dt
from email.message import Message
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from contextlib import closing

from market_ladder.core.db import open_database
from market_ladder.review import attention
from market_ladder.workbench import server


class AttentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"market.sqlite3"
        self.db=open_database(self.path)
        self.addCleanup(self.db.close)
        self.day="2026-12-04"

    def test_snapshot_overrides_proxy_and_rolling_window_needs_no_network(self):
        end=dt.date.fromisoformat(self.day)
        dates=[str(end-dt.timedelta(days=n)) for n in reversed(range(251))]
        indexes={d:i+1 for i,d in enumerate(dates)}
        quotes={"sh600000":dict(close=10,previous=10,amount=30,turnover=2),
                "sz000001":dict(close=12,previous=10,amount=70,turnover=4),
                "sz000002":dict(close=12,previous=10,amount=0,turnover=0)}
        with patch.object(attention,"fetch_amounts",return_value=indexes) as fetch:
            attention.cache_amounts(self.db,None,self.day,quotes)
            result=attention.attention_view(self.db,self.day)
            self.assertEqual((result["market_amount"],result["median_turnover"]),(100,3))
            self.assertAlmostEqual(result["amount_peak_ratio"],100/250)
            self.assertAlmostEqual(result["amount_pct250"],100/250)
            self.assertAlmostEqual(result["amount_pct60"],1/60)
            self.assertEqual(result["status"],"成交额常规分位")
            quotes["sh600000"]["amount"]=300
            attention.cache_amounts(self.db,None,self.day,quotes)
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(attention.attention_view(self.db,self.day)["amount_pct250"],1)

    def test_today_requires_market_quotes_even_with_an_index_proxy(self):
        with patch.object(attention,"fetch_amounts",return_value={"2026-12-03":123,self.day:456}):
            attention.cache_amounts(self.db,None,self.day,{})
        self.assertIsNone(attention.attention_view(self.db,self.day).get("market_amount"))

    def test_top20_requires_absolute_values_and_optional_wechat_matures_by_week(self):
        rows=[dict(code=f"{600000+i}",order=i+1,rate=str(100+i)) for i in range(20)]
        self.assertEqual(attention.top_heat(rows),(2190,109.5))
        for invalid in (rows[:19],[dict(r,rate=None) for r in rows],[rows[0]]*20):
            with self.assertRaises(ValueError): attention.top_heat(invalid)
        end=dt.date.fromisoformat(self.day)
        for i in range(20):
            d=str(end-dt.timedelta(days=19-i))
            self.db.execute("""INSERT INTO market_attention(day,market_amount,amount_pct250,amount_peak_ratio,
                hot_top20_sum,hot_source,hot_captured_at,wechat_index) VALUES(?,?,?,?,?,?,?,?)""",
                            (d,500+i,.97,.98,200+i,attention.HOT_SOURCE,d+"T15:18:00+08:00",10))
        a=attention.attention_view(self.db,self.day)
        self.assertEqual(a["status"],"情绪过热")
        self.assertEqual(a["hotDays"],20)
        self.assertLess(a["wechatWeeks"],8)
        self.assertIsNone(a["wechatPct"])
        self.assertEqual(attention.attention_view(self.db,str(end-dt.timedelta(days=1)))["status"],"沉淀中")

    def test_day_board_window_legacy_and_retries(self):
        stamp = lambda t: dt.datetime.fromisoformat(self.day+"T"+t+"+08:00")
        def sample(t):
            attention.sample_close_heat(self.db,self.day,clock=lambda:stamp(t))
        with patch.object(attention.requests,"get") as fetch:
            fetch.return_value.json.return_value={"status_code":0,"data":{"stock_list":[
                dict(code=str(600000+i),rate="100",order=i+1) for i in range(20)]}}
            sample("14:59:59")
            sample("15:35:01")
            fetch.assert_not_called()
            self.assertIn("非收盘采样窗",attention.attention_view(self.db,self.day)["heatNote"])
            sample("15:00:00")
            sample("15:18:00")
            sample("22:00:00")
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(fetch.call_args.kwargs["params"]["type"],"day")
            a=attention.attention_view(self.db,self.day)
            self.assertEqual((a["hotDays"],a["hot_top20_sum"],a["hot_captured_at"]),(1,2000,stamp("15:00:00").isoformat()))
        with self.db:
            self.db.execute("UPDATE market_attention SET hot_source=?,hot_captured_at=NULL",("同花顺小时热股榜 · 绝对热度",))
        sample("23:00:00")
        a=attention.attention_view(self.db,self.day)
        self.assertEqual((a["hotDays"],a["hot_top20_sum"]),(0,None))
        self.assertIn("未计入跨日分位",a["heatNote"])
        with patch.object(attention,"fetch_heat",return_value=(4,2)):
            clock=Mock(side_effect=[stamp("15:34:59"),stamp("15:35:01")])
            attention.sample_close_heat(self.db,self.day,clock=clock)
            self.assertEqual(attention.attention_view(self.db,self.day)["hotDays"],0)
            sample("15:35:00")
            self.assertEqual(attention.attention_view(self.db,self.day)["hot_top20_sum"],4)

    def test_temperature_without_wechat_and_no_bridging_missing_trading_day(self):
        end=dt.date.fromisoformat(self.day)
        dates=[]
        d=end
        while len(dates)<21:
            if d.weekday()<5: dates.insert(0,str(d))
            d-=dt.timedelta(days=1)
        with self.db:
            self.db.executemany("INSERT INTO sprite_sessions VALUES(?)",((d,) for d in dates))
            self.db.executemany("""INSERT INTO market_attention(day,market_amount,amount_pct250,amount_peak_ratio,
                hot_top20_sum,hot_source,hot_captured_at) VALUES(?,100,.1,.30,?,?,?)""",
                ((d,100+i if i<19 else i-17,attention.HOT_SOURCE,d+"T15:15:00+08:00") for i,d in enumerate(dates)))
        view=lambda:attention.attention_view(self.db,self.day)
        self.assertEqual((view()["status"],view()["wechatConfirmation"]),("冰点试错",False))
        self.db.execute("UPDATE market_attention SET market_amount=50, hot_top20_sum=4 WHERE day=?",(dates[-2],))
        self.assertEqual(view()["status"],"冰点试错")
        self.db.execute("UPDATE market_attention SET market_amount=NULL WHERE day!=?",(self.day,))
        self.assertEqual(view()["status"],"地量磨底")
        self.db.execute("DELETE FROM market_attention WHERE day=?",(dates[-2],))
        self.db.execute("UPDATE market_attention SET market_amount=10,hot_top20_sum=1 WHERE day=?",(dates[-3],))
        self.assertEqual(view()["status"],"地量磨底")
        for i in range(8):
            day=(end-dt.timedelta(weeks=11+i)).isoformat()
            self.db.execute("INSERT INTO market_attention(day,wechat_index) VALUES(?,?)",(day,10+i))
        self.db.execute("INSERT INTO market_attention(day,hot_top20_sum,hot_source,hot_captured_at) VALUES(?,?,?,?)",
            (dates[-2],2,attention.HOT_SOURCE,dates[-2]+"T15:15:00+08:00"))
        self.assertTrue(view()["wechatConfirmation"])
        self.db.execute("UPDATE market_attention SET hot_top20_sum=NULL WHERE day=?",(self.day,))
        self.assertEqual((view()["status"],view()["heatNote"]),("成交额地量","今日热度暂缺"))
        self.assertIsNone(view()["hotPct"])

    def test_cooling_range_and_normal_temperature(self):
        end=dt.date.fromisoformat(self.day)
        for i,n in enumerate([10]*10+[100]*8+[80,50]):
            d=(end-dt.timedelta(days=19-i)).isoformat()
            self.db.execute("""INSERT INTO market_attention(day,amount_pct250,hot_top20_sum,hot_source,hot_captured_at)
                VALUES(?,.5,?,?,?)""",(d,n,attention.HOT_SOURCE,d+"T15:20:00+08:00"))
        self.assertEqual(attention.attention_view(self.db,self.day)["status"],"退潮初段")
        self.db.execute("UPDATE market_attention SET hot_top20_sum=80 WHERE day=?",(self.day,))
        self.assertEqual(attention.attention_view(self.db,self.day)["status"],"常规震荡")

    def test_latest_six_weekly_entries_clear_and_asof(self):
        end=dt.date.fromisoformat(self.day)
        days=[(end-dt.timedelta(weeks=n)).isoformat() for n in range(8)]
        earlier=(end-dt.timedelta(days=1)).isoformat()
        with self.db:
            self.db.executemany("INSERT INTO market_attention(day,market_amount,wechat_index) VALUES(?,12,?)",
                                [(d,i) for i,d in enumerate(days)]+[(earlier,55)])
        a=attention.manual_entry(self.db,{"day":days[0],"douyin_index":61,"note":"留档"})
        self.assertEqual(a["wechatWeeks"],8)
        self.assertEqual([r["day"] for r in a["recentWechat"]],days[:6])
        v=attention.manual_entry(self.db,{"day":days[0],"wechat_index":None})
        self.assertEqual((v["recentWechat"][0]["day"],v["latestWechat"],v["douyin_index"],v["note"]),(earlier,55,61,"留档"))
        self.assertIsNone(attention.manual_entry(self.db,{"day":days[0],"douyin_index":None})["douyin_index"])
        self.assertEqual(attention.attention_view(self.db,days[2])["recentWechat"][0]["day"],days[2])

    def test_manual_http_edit_round_trips_independent_fields(self):
        self.db.execute("INSERT INTO session VALUES(?,?)",(self.day,"{}"))
        self.db.commit()
        with (patch.object(server,"Thread"),patch.object(server,"ThreadingHTTPServer") as transport,
              patch.object(server,"ifind_keychain"),patch.object(server,"deepseek_keychain")):
            instance=server.make_server(0,[{}],self.path)
            handler=transport.call_args.args[1]
        for pool in (instance.chart_executor,instance.details_executor,instance.demand_executor):
            self.addCleanup(pool.shutdown)
        def request(body=None, path="/attention-manual"):
            req=handler.__new__(handler)
            req.server=Mock(server_port=8766)
            req.path=path
            req.headers=Message()
            req.headers["Host"]="127.0.0.1:8766"
            req.headers["Origin"]="http://127.0.0.1:8766"
            req.headers["Content-Type"]="application/json"
            raw=json.dumps(body).encode()
            req.rfile=io.BytesIO(raw)
            req.headers["Content-Length"]=str(len(raw))
            req.out=Mock(side_effect=lambda payload,*,status=200:(status,payload))
            return req.do_GET() if body is None else req.do_POST()
        post = request
        code,a=post({"wechat_index":13.5,"note":"周度记录"})
        self.assertEqual((code,a["day"],a["latestWechat"],a["wechatWeeks"]),(200,self.day,13.5,1))
        code,a=post({"day":self.day,"douyin_index":32})
        self.assertEqual((code,a["wechat_index"],a["douyin_index"],a["note"]),(200,13.5,32,"周度记录"))
        self.assertEqual(post({"day":self.day,"douyin_index":None})[1]["douyin_index"],None)
        self.assertEqual(post({"day":self.day,"wechat_index":-2})[0],400)
        self.assertEqual(post({"day":"2099-01-01","note":"未来"})[0],400)
        earlier="2026-11-26"
        with self.db:
            self.db.execute("INSERT INTO session VALUES(?,?)",(earlier,"{}"))
        self.assertEqual(post({"day":earlier,"wechat_index":5})[0],200)
        code,v=request(path="/attention?day="+self.day)
        self.assertEqual((code,v["day"],v["latestWechat"],v["wechatWeeks"]),(200,self.day,13.5,2))
        self.assertEqual(request(path="/attention?day="+earlier)[1]["wechatWeeks"],1)
        self.assertEqual(request(path="/attention?day=bad")[0],400)
        self.assertEqual(request(path="/attention?day=2099-01-01")[0],404)
        with closing(open_database(self.path)) as db:
            self.assertEqual(attention.attention_view(db,self.day)["latestWechat"],13.5)
