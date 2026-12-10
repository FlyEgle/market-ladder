import copy
import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from market_ladder.core.db import open_database
from market_ladder.review.reason_config import load_config
from market_ladder.review.reasons import board_type, build, import_notes, overlay_watch


class ReviewReasons(unittest.TestCase):
    def setUp(self):
        self.db=self.enterContext(closing(open_database(Path(self.enterContext(TemporaryDirectory()))/"market.sqlite3")))
        self.cfg=load_config()
        self.cfg.update(lookback_trading_days=2, max_summary_chars=3, reason_separators=["|"])
        self.dates=["2024-02-07","2024-02-08","2024-02-19","2024-02-20"]
        self.a,self.b,self.c,self.d=("sh600001","sz000002","sz000003","sz000004")
        self.days={}
        for day,symbols in zip(self.dates,([self.c],[self.a,self.b],[self.a,self.c,self.d],[self.d])):
            stocks=[{"symbol":s,"code":s[2:],"name":"名"+s[2:],"onePrice":s==self.c,"upper":11.0,"close":11.0,
                     "streak":2 if s==self.a else 1,"amount":500.0,"sealAmount":300.0 if s==self.a else None}
                    for s in symbols]
            snapshot={"date":day,"stocks":stocks,"membership":[{"kind":"concept","name":"硬件","symbols":[self.a,self.b]}],
                      "marketQuotes":{s:{"open":11.0 if s!=self.b else 10.9,"low":11.0 if s==self.c else 10.8} for s in symbols}}
            self.days[day]=snapshot
            self.db.execute("INSERT INTO session VALUES(?,?)",(day,json.dumps(snapshot)))
        self.day=self.dates[-2]
        def official(day,symbol,raw,tags,src="hithink"):
            self.db.execute("INSERT INTO limit_reason_day VALUES(?,?,?,?,?,?,?,?,?)",
                            (day,symbol,src,raw,json.dumps(tags),"真实摘要内容","[]",None,day+"T15:03"))
        official(self.day,self.a,"AI|互联|AI",[])
        official(self.day,self.c,None,["旧标签"])
        official(self.day,self.c,"私有来源标签",["私有来源标签"],"other")
        official(self.day,self.d,"AI",["AI"])
        official(self.dates[1],self.b,"过去题材",["过去题材"])
        official(self.dates[3],self.a,"未来事件",["未来事件"])
        self.db.execute("INSERT INTO limit_reason_meta VALUES(?,?,?,?,?,?,?,?)",
            (self.day,"hithink","partial",3,2,json.dumps({"seal_rate":0.8,"poolDetails":{"private":"x"}}),"[]","time"))
        self.db.commit()

    def view(self, day=None, service=True, exclude=()):
        session=self.days[day or self.day]
        return build(self.db,session,set(exclude),self.cfg,service=service,archive=session)

    def test_local_ohlc_including_uncertain_inconsistent_and_one_price(self):
        labels=self.cfg["board_type_labels"]
        for stock,quote,expected in [
                ({"onePrice":True},{}, "one_price"),
                ({"upper":"11","onePrice":True},{"open":"10.8","low":"10.7"},"unknown"),
                ({"upper":"11","onePrice":False},{"open":"11","low":"10.98"},"t_board"),
                ({"upper":"11"},{"open":"11","low":"11.00"},"one_price"),
                ({"upper":"11"},{"open":"10.95"},"turnover"),
                ({"upper":"11","onePrice":False},{"open":"11"},"unknown"),
                ({"onePrice":False},{}, "unknown")]:
            with self.subTest(stock=stock,quote=quote):
                self.assertEqual(board_type(stock,quote,labels),labels[expected])

    def test_dynamic_lookback_dedup_nulls_missing_days_quotes_and_asof_members(self):
        result=self.view()
        self.assertEqual(result["total"],3)
        self.assertEqual(result["covered"],2)
        self.assertEqual(result["missing"],1)
        self.assertEqual(result["bySymbol"][self.a]["tags"],["AI","互联"])
        self.assertEqual(result["bySymbol"][self.a]["summary"],"真实摘")
        self.assertEqual(result["bySymbol"][self.c]["tags"],[])
        self.assertEqual(result["bySymbol"][self.c]["reasonStatus"],"missing")
        self.assertNotIn("poolDetails",result["stats"])
        group=result["groups"][0]
        self.assertEqual((group["name"],group["count"],group["leader"]["symbol"],group["effective"]),("AI",2,self.a,2))
        self.assertEqual(group["sealAmount"],300.0)
        self.assertEqual(group["sealAmountSamples"],1)
        self.assertEqual(result["days"],[self.day,self.dates[1]])
        self.assertEqual({result["history"][i]["symbol"] for i in result["conceptHistory"]["concept:硬件"]},{self.a,self.b})
        self.assertNotIn("未来事件",str(result))
        self.cfg["lookback_trading_days"]=1
        result=self.view(exclude={self.a[2:]})
        self.assertEqual(result["days"],[self.day])
        self.assertNotIn("concept:硬件",result["conceptHistory"])
        self.assertNotIn(self.a,str(result))

    def test_manual_tsv_json_idempotence_atomic_validation_and_offline_exclusion(self):
        day=self.day
        body={"day":day,"text":"代码\t来源\t原因\n000003\t外部研判\t仅自己可见"}
        import_notes(self.db,body,self.cfg)
        first=self.view()
        import_notes(self.db,body,self.cfg)
        self.assertEqual(self.view()["manualNotes"],first["manualNotes"])
        self.assertEqual(first["bySymbol"][self.c]["reasonStatus"],"missing")
        self.assertEqual(first["bySymbol"][self.c]["manualNotes"][0]["sourceLabel"],"外部研判")
        with self.assertRaises(ValueError):
            import_notes(self.db,{"day":day,"rows":[{"code":"000003","summary":"替换"}, {"code":"ABC","reason":"非法"}]},self.cfg)
        self.assertEqual(self.view()["manualNotes"],first["manualNotes"])
        import_notes(self.db,{"day":day,"text":json.dumps({"rows":[{"theme":"题材私注","stage":"观察"}]})},self.cfg)
        offline=self.view(service=False)
        for private in ("题材私注","私有来源标签","仅自己可见","manualNotes"):
            self.assertNotIn(private,str(offline))
        with self.assertRaises(ValueError):
            import_notes(self.db,body,{**self.cfg,"allow_manual_import":False})
        self.assertEqual(import_notes(self.db,{"day":day,"action":"clear"},self.cfg)["count"],2)
        self.assertEqual(self.view()["manualNotes"],[])

    def test_watch_keeps_role_order_and_distinguishes_missing_from_no_recent_limit(self):
        view=self.view()
        pool={"stocks":[{"symbol":s,"primaryRole":"手动自选"} for s in (self.b,self.c,"sh600010")]}
        session={"observation":copy.deepcopy(pool),"clusterRotation":{"clusters":[
            {"key":"curated:test","members":[{"symbol":"sh600010"}]}]}}
        stage={"name":"业务节点","label":"主线强化","basis":"承接确认","tone":"strong","symbols":[self.b],"tags":[]}
        board={"headline":stage,"stages":[stage]}
        grades={"cards":[{"key":"curated:test","name":"篮子","level":"人工等级指纹","evidenceLevel":"WATCH",
                         "levels":[{"label":"WATCH"}]}]}
        watch=overlay_watch(session,view,board,grades)
        self.assertEqual([s["symbol"] for s in watch["stocks"]],[s["symbol"] for s in pool["stocks"]])
        self.assertEqual([s["reasonOverlay"]["status"] for s in watch["stocks"]],["ok","missing","no_recent_limit"])
        self.assertEqual(watch["stocks"][0]["reasonOverlay"]["recentLimitDay"],self.dates[1])
        self.assertEqual(watch["stocks"][0]["themeStage"]["label"],stage["label"])
        self.assertEqual(watch["stocks"][-1]["themeStage"]["label"],"WATCH")
        self.assertNotIn("人工等级指纹",str(watch))
        self.assertTrue(all(s["primaryRole"]=="手动自选" for s in watch["stocks"]))
