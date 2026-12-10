import datetime as dt
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from market_ladder.core.db import open_database
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.sprite.feishu import card
from market_ladder.workbench import refresh, server


class LocalEndpoints(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path=root/"market.sqlite3"
        self.excluded=root/"excluded.txt"
        self.excluded.write_text("# 原备注\n600001  # 保留说明\n")
        self.enterContext(patch.object(server,"EXCLUDED_STOCKS",self.excluded))
        self.db=open_database(self.path)
        self.addCleanup(self.db.close)
        self.secret="fixture-private-value"
        self.address="https://open.feishu.cn/open-apis/bot/v2/hook/sample-test"
        for name in ("feishu.local.json","feishu.sprite-group.local.json"):
            (root/name).write_text(json.dumps({"webhook":self.address,"secret":self.secret,"enabled":True}))
        self.enterContext(patch.dict("os.environ",{"FEISHU_WEBHOOK":self.address,"FEISHU_SECRET":self.secret}))
        with (patch.object(server,"Thread"),patch.object(server,"ThreadingHTTPServer") as transport,
              patch.object(server,"ifind_keychain",return_value=None),patch.object(server,"deepseek_keychain",return_value=None)):
            self.view=[{"phase":"等待","priority":"腾讯","latency":34,"fresh":1,"rows":[{}]}]
            instance=server.make_server(0,self.view,self.path)
        for executor in (instance.chart_executor,instance.details_executor,instance.demand_executor):
            self.addCleanup(executor.shutdown)
        self.handler=transport.call_args.args[1]

    def http(self,path,body=None):
        req=self.handler.__new__(self.handler)
        req.path,req.allowed=path,lambda:True
        req.headers=Message()
        req.headers["Host"]="127.0.0.1:1"
        req.headers["Origin"]="http://127.0.0.1:1"
        req.headers["Content-Type"]="application/json"
        req.out=lambda payload,status=200,**kwargs:(status,payload)
        if body is None:
            return req.do_GET()
        raw=json.dumps(body).encode()
        req.headers["Content-Length"]=str(len(raw))
        req.rfile=io.BytesIO(raw)
        return req.do_POST()

    def test_intraday_endpoints_for_new_holdings_watch_and_radar_without_today_archive(self):
        today, prior = "2026-12-09", "2026-12-08"
        held, monitored, radar = "sh600000", "sz000001", "sh688787"
        self.view[0].update(day=today, rows=[{"symbol": monitored, "quote": {"upper": 23}}])
        archived = {"adjustment": "2", "day": [[prior]], "week": [[prior]], "year": [[prior]],
                    "movingAverages": {"day": {}}, "announcements": [], "news": [],
                    "intraday": [["0931", 10, 10, 123]]}
        with self.db:
            self.db.execute("INSERT INTO session VALUES (?,?)", (prior, json.dumps({"date":prior})))
            self.db.executemany("INSERT INTO detail VALUES (?,?,?)",
                                [(prior,s,json.dumps(archived)) for s in (held,monitored,radar)])
            self.db.execute("INSERT INTO holdings(symbol,code,name,created_at) VALUES(?,?,?,?)",
                            (held, held[2:], "持仓样本", prior))
        remote = {"minute":[["0931",20.1,20,348], ["1448",20.4,20.3,988]], "upper":22, "reference":20}
        clock = dt.datetime.fromisoformat(today+"T14:48:12").replace(tzinfo=SHANGHAI)
        def upstream(symbol, day):
            self.assertEqual(day, today)
            return {} if symbol == radar else remote
        with (patch.object(server.dt, "datetime", wraps=dt.datetime) as wall,
              patch("market_ladder.workbench.series.request_chart", side_effect=upstream) as fetch):
            wall.now.return_value = clock
            for symbol in (held, monitored):
                url = "?day="+today+"&symbol="+symbol
                status, result = self.http("/series"+url)
                self.assertEqual((status,result["minute"][-1]), (200,[888,20.4,20.3,988]))
                status, detail = self.http("/stock-detail"+url+"&context=watch")
                self.assertEqual((status,detail["intradayDay"],detail["intraday"],detail["chartDay"]),
                                 (200,today,remote["minute"],prior))
                self.assertTrue(detail["intradayRefresh"])
                self.assertEqual(detail["intradayUpper"], 23 if symbol==monitored else 22)
                self.assertEqual(self.http("/stock-detail"+url+"&minutes=1")[1]["intraday"],remote["minute"])
            url = "?symbol="+radar+"&context=radar&day="
            _, missing = self.http("/stock-detail"+url+today)
            self.assertEqual((missing["intradayDay"],missing["intraday"],missing["stock"].get("upper")),
                             (today,[],None))
            fetch.side_effect = lambda *_: remote
            wall.now.return_value = clock.replace(hour=15,minute=8)
            _, recovered = self.http("/stock-detail"+url+today)
            self.assertEqual((recovered["intraday"],recovered["intradaySource"],recovered["intradayRefresh"]),
                             (remote["minute"],"盘中实时分时",False))
            _, historical = self.http("/stock-detail"+url+prior)
            self.assertEqual((historical["intradayDay"],historical["intraday"],historical["intradayLive"]),
                             (prior,archived["intraday"],False))
            for invalid in ("sh600001","foo"):
                self.assertEqual(self.http("/series?day="+today+"&symbol="+invalid)[0],404)

    def test_full_and_minute_refresh_share_live_candles_and_leave_only_closed_detail_on_disk(self):
        today, prior, symbol = "2026-12-10", "2026-12-09", "sz002642"
        bar = [prior,12,13,11,12.74,300]
        hist = {"adjustment":"2", "day":[bar], "week":[bar], "year":[bar],
                "movingAverages":{"day":{}}, "intraday":[["1500",12.74,12.5,300]], "announcements":[], "news":[]}
        raw = json.dumps(hist)
        with self.db:
            self.db.execute("INSERT INTO detail VALUES(?,?,?)",(prior,symbol,raw))
            self.db.execute("INSERT INTO session VALUES(?,?)",(prior,json.dumps({"date":prior})))
        remote = {"reference":12.74,"minute":[["0930",13,13,50],["1130",14.01,13.8,200]]}
        with (patch.object(server.dt,"datetime",wraps=dt.datetime) as wall,
              patch("market_ladder.workbench.series.request_chart",return_value=remote) as pull):
            wall.now.return_value = dt.datetime.fromisoformat(today+"T12:30:00").replace(tzinfo=SHANGHAI)
            url = "/stock-detail?day="+today+"&symbol="+symbol
            status, full = self.http(url)
            status2, patch_data = self.http(url+"&minutes=1&klines=1")
            self.assertEqual((status,status2),(200,200))
            for k in ("chartDay","day","week","year","klineLive","movingAverages"):
                self.assertEqual(full[k],patch_data[k])
            self.assertTrue(full["klineLive"])
            self.assertEqual(full["week"][-1],[today,12,14.01,11,14.01,550])
            self.assertEqual(self.db.execute("SELECT day,payload FROM detail").fetchall(),[(prior,raw)])
            pull.assert_called_once()

    def test_health_delivery_summary_redaction_and_maintenance_window(self):
        day="2026-12-07"
        address=self.address
        hook=hashlib.sha256(address.encode()).hexdigest()
        with sqlite3.connect(self.path.with_name("feishu-group.sqlite3")) as ledger:
            ledger.execute("CREATE TABLE group_receipts (recipient,day,id,state)")
            ledger.execute("INSERT INTO group_receipts VALUES(?,?,?,?)",(hook,day,"id-61","sent"))
        raw=json.dumps(card("短线精灵 "+address,["测试 "+self.secret+" sk-sentinel\n第二行私有内容"]))
        radar = {"sources":{"books":"通达信"}, "quoteEngine":{"active":"eltdx","node":"example:7709","retryIn":0}}
        self.db.execute("INSERT INTO limit_radar_day VALUES(?,?)", (day,json.dumps(radar)))
        self.db.executemany("INSERT INTO sprite_cards VALUES(?,?,?,?,?)",[(day,f"id-{i}",i,raw,"preview") for i in range(62)])
        self.db.commit()
        with patch.object(server.dt,"datetime",wraps=dt.datetime) as clock:
            clock.now.return_value=dt.datetime(2026,12,7,14,59,tzinfo=SHANGHAI)
            status,health=self.http("/system-health")
            self.assertEqual((status,health["sprite"]["covered"],health["storage"]["tables"]["detail"]["rows"]), (200,1,0))
            self.assertEqual((health["radar"]["engine"],health["radar"]["node"]), ("eltdx","example:7709"))
            self.assertEqual(health["feishu"]["group"],{"configured":True,"counts":{"sent":1}})
            status,report=self.http("/feishu-cards")
            self.assertEqual((status,len(report["cards"]),report["cards"][0]["groupState"]), (200,60,"sent"))
            self.assertEqual(report["counts"],{"preview":62})
            content=json.dumps([health,report],ensure_ascii=False)
            for word in (self.secret,address,"webhook","secret","token","sk-sentinel","第二行私有内容",hook):
                self.assertNotIn(word,content.lower())
            self.assertEqual(self.http("/maintain",{})[0],409)
            self.assertEqual(self.db.execute("SELECT count(*) FROM maintenance_run").fetchone()[0],0)
            clock.now.return_value=dt.datetime(2026,12,7,15,0,tzinfo=SHANGHAI)
            self.assertEqual(self.http("/maintain",{})[0],200)
            self.assertIn("skipped",self.http("/maintain",{})[1]["counts"])
        self.assertEqual(self.http("/feishu-cards?day=2026-12-33")[0],400)
        self.assertEqual(self.http("/strategy-replay?days=-1")[0],400)
        self.assertEqual(self.http("/strategy-replay?days=2")[1]["signals"],[])

    def test_failed_log_searches_both_destinations_before_limit(self):
        day = "2026-12-07"
        key = hashlib.sha256(self.address.encode()).hexdigest()
        raw = json.dumps(card("示例", ["卡片"]))
        with sqlite3.connect(self.path.with_name("feishu-group.sqlite3")) as ledger:
            ledger.execute("CREATE TABLE group_receipts(recipient,day,id,state)")
            ledger.execute("INSERT INTO group_receipts VALUES(?,?,?,?)", (key,day,"1","rejected"))
        with self.db:
            self.db.executemany("INSERT INTO sprite_cards VALUES(?,?,?,?,?)",
                [(day,str(i),i,raw,"unconfirmed" if i == 0 else "sent") for i in range(65)])
            self.db.execute("""INSERT INTO feishu_card_attempt(day,id,route,recipient,attempt,started,reason,
                 http_status,business_code) VALUES(?,?,?,?,?,?,?,?,?)""",(day,"1","group",key,1,10,"keyword",200,19024))
        status, result = self.http("/feishu-cards?day="+day+"&state=failed")
        self.assertEqual((status,[r["id"] for r in result["cards"]]), (200,["1","0"]))
        self.assertEqual(result["cards"][0]["groupReceipt"]["code"],19024)
        self.assertIsNone(result["cards"][1]["primaryReceipt"])
        self.assertNotIn(key,json.dumps(result))
        self.assertEqual(self.http("/feishu-cards?state=bogus")[0],400)

    def test_holdings_crud_cap_and_offline_name_lookup(self):
        symbols=[f"sh600{i:03d}" for i in range(13)]
        self.db.execute("INSERT INTO session VALUES(?,?)",("2026-12-01",json.dumps({
            "marketQuotes":{s:{"name":"归档标的"+s[-2:]} for s in symbols}})))
        self.db.commit()
        def save(code, **fields):
            return self.http("/holdings",dict(action="save",code=code,**fields))
        with patch("market_ladder.watch.holdings.fetch_quotes",side_effect=AssertionError("意外联网")):
            for symbol in symbols[:12]:
                self.assertEqual(save(symbol[2:])[0],200)
            for code in ("430001","68801",123456):
                self.assertEqual(save(code)[0],400)
            for v in (-1,0,True,float("nan"),float("inf"),""):
                self.assertEqual(save("600000",cost=v)[0],400)
            created=self.http("/holdings")[1]["stocks"][0]["createdAt"]
            self.assertEqual(save("600012")[0],400)
            status,result=save("600000",cost=10.5,stop_loss=11,note="确认")
            stock=next(s for s in result["stocks"] if s["code"]=="600000")
            self.assertEqual((status,stock["name"],stock["createdAt"],stock["cost"],stock["stopLoss"]),
                             (200,"归档标的00",created,10.5,11))
            self.assertEqual(self.http("/holdings",{"action":"remove","code":"600000"})[0],200)
            self.assertEqual(save("600012")[0],200)
            self.assertEqual(len(self.http("/holdings")[1]["stocks"]),12)

    def test_extensions_are_lazy_and_offline_styles_remain_embedded(self):
        from market_ladder.workbench.renderer import render_page
        page = self.http("/")[1]
        for marker in ('id="ops-symbols"', 'id="ops-maintain"', 'id="ops-log-rows"'):
            self.assertNotIn(marker, page)
        self.assertIn("/assets/panels.css",page)
        for asset in ("extensions.js","extensions.css","panels.css"):
            self.assertEqual(self.http("/assets/"+asset)[0],200)
        offline = render_page(self.db,set())
        self.assertIn(".page-heading",offline)
        self.assertNotIn('href="/assets/panels.css"',offline)

    def test_edit_preferences_preserve_comments_and_preview_identical_rules(self):
        syms=["sh60000"+str(i) for i in range(6)]
        quotes={s:{"name":"样本"+s} for s in syms}
        session={"marketQuotes":quotes,"membership":[{"kind":"industry","name":"设备","symbols":syms}]}
        self.db.execute("INSERT INTO session VALUES('2026-12-07',?)",(json.dumps(session),))
        self.db.commit()
        p="/excluded-stocks"
        self.assertEqual(self.http(p)[1]["stocks"][0]["name"],"样本sh600001")
        for code in ("900001","123","60000x",600000):
            self.assertEqual(self.http(p,{"action":"add","code":code})[0],400)
        self.http(p,{"action":"remove","code":"600001"})
        for _ in range(2):
            self.assertEqual(self.http(p,{"action":"add","code":"600005"})[0],200)
        self.assertEqual(self.excluded.read_text(),"# 原备注\n# 保留说明\n600005\n")
        path="/custom-clusters"
        rule={"name":"机床","keywords":["设备"],"symbols":["600002"]}
        self.assertEqual(self.http(path,dict(rule,action="preview"))[1]["preview"]["matched"],5)
        file=self.path.with_name("custom_clusters.local.json")
        self.assertFalse(file.exists())
        self.assertEqual(self.http(path,dict(rule,action="save"))[0],200)
        self.assertEqual(json.loads(file.read_text()),{"clusters":[rule]})
        for bad in ({"name":" "},{"symbols":["920002"]},{"keywords":"设备"}):
            self.assertEqual(self.http(path,{**rule,**bad,"action":"save"})[0],400)
        self.assertEqual(self.http(path)[1]["clusters"][0]["matched"],5)
        self.http(path,{**rule,"name":"机械","originalName":"机床","action":"save"})
        self.assertEqual([r["name"] for r in self.http(path)[1]["clusters"]],["机械"])
        self.http(path,{"name":"机械","action":"delete"})
        self.assertEqual(json.loads(file.read_text()),{"clusters":[]})

    def test_previous_close_repair_and_date_qualified_verification(self):
        provider = self.path.parent / "provider"
        provider.mkdir()
        (provider/"tencent-close-2026-12-04.json").write_text(json.dumps({"sh600000":{"stamp":"20261204150000","close":10}}))
        self.db.executemany("INSERT INTO sprite_sessions VALUES(?)",[("2026-12-04",),("2026-12-08",)])
        self.db.commit()
        for day in (6,8):
            now=dt.datetime(2026,12,day,8,50,tzinfo=SHANGHAI)
            controller=refresh.ArchiveRefresh(self.path,Event(),Mock(),automatic=False)
            with patch.object(refresh,"Thread") as thread:
                state,status=controller.start(now=now)
                self.assertEqual((status,state["day"]), (202,"2026-12-04"))
                args=thread.call_args.kwargs["args"]
                with patch.object(refresh,"probe",return_value=(True,"")), patch.object(refresh,"run_logged") as child:
                    controller.run(*args)
                command=child.call_args.args[0]
                self.assertEqual(command[command.index("--day")+1],"2026-12-04")
                self.assertIn("--verify-close",command)
                self.assertIn("--skip-push",command)
                self.assertTrue(controller.status(now)["historical"])
        self.db.execute("""INSERT INTO session VALUES('2026-12-04','{"publishComplete":true,"provisional":true}')""")
        self.db.commit()
        controller=refresh.ArchiveRefresh(self.path,Event(),Mock(),automatic=False)
        with patch.object(refresh,"Thread"):
            self.assertEqual(controller.start(now=now)[1],202)
        self.db.execute("UPDATE session SET payload=?", (json.dumps({"publishComplete": True, "provisional": False,
                        "lhb": {code: {"seatChecked": True, "name": "上榜股票"} for code in ("600001", "300001")}}),))
        self.db.commit()
        controller=refresh.ArchiveRefresh(self.path,Event(),Mock(),automatic=False)
        self.assertIn("上一交易日（2026-12-04）已完成终版归档",controller.start(now=now)[0]["error"])

    def test_refresh_status_exposes_today_while_old_unrepairable_sessions_are_ignored(self):
        today = "2026-12-09"
        with self.db:
            self.db.executemany("INSERT INTO session VALUES(?,?)", [
                ("2026-12-01", '{"publishComplete":null,"provisional":null}'),
                ("2026-12-04", '{"provisional":true}'),
                (today, '{"publishComplete":true,"provisional":true,"captured":"2026-12-09T15:01:56+08:00"}')])
        now = dt.datetime(2026,12,9,16,0,tzinfo=SHANGHAI)
        with patch.object(refresh.dt, "datetime", wraps=dt.datetime) as clock, patch.object(refresh, "Thread") as thread:
            clock.now.return_value = now
            self.assertEqual(self.http("/refresh",{})[1]["day"],today)
            self.assertEqual(thread.call_args.kwargs["args"][1],today)
            status, payload = self.http("/refresh-status")
            self.assertEqual((status,payload["day"],payload["archivedAt"][:10]),(200,today,today))
            self.assertNotIn("historical",payload)
