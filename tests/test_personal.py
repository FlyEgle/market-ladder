import datetime as dt
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from market_ladder.catalyst import personal, personal_store, results, session, store
from market_ladder.core.db import open_database
from market_ladder.core.time_utils import SHANGHAI, day_time
from market_ladder.feeds import deepseek
from market_ladder.watch.adjustments import read_pool

DAY = dt.date(2026, 12, 4)
PRIOR = "2026-12-03"
NEXT = "2026-12-07"
SYMBOL = "sh600489"
ID = "abc"
BAR = {"typical":200_000_000, "limitUps60":1, "limitSamples":60, "bigDays60":0, "runup":1}


def at(hour, minute):
    return dt.datetime.combine(DAY,dt.time(hour,minute),SHANGHAI)


class PersonalResearchTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.archive = {"date":PRIOR,"observationQuotes":{SYMBOL:{"name":"中金黄金","close":"12","previous":"10",
            "amount":400e6,"upper":"12.1"},"sh600547":{"name":"山东黄金","close":"15","previous":"14","amount":600e6},
            "sh600916":{"name":"中国黄金","close":"9","previous":"8","amount":8e8}},
            "stocks":[],"membership":[{"name":"黄金概念","kind":"concept","full":True,"symbols":[SYMBOL,"sh600547","sh600916"]},
            {"name":"B09有色金属矿采选业","kind":"industry","full":True,"symbols":[SYMBOL,"sh600547"]},
            {"name":"F51批发业","kind":"industry","full":True,"symbols":["sh600916"]}]}
        with self.db:
            self.db.execute("INSERT INTO session VALUES (?,?)",(PRIOR,store.dump(self.archive)))
            self.db.execute("INSERT INTO observation_pool VALUES (?,?,?)",(PRIOR,DAY.isoformat(),
                store.dump({"stocks":[],"sectors":[],"issues":[]})))

    def test_uses_official_model_endpoint_and_validates_structured_content(self):
        with patch.object(deepseek,"request",return_value={"data":[{"id":deepseek.MODEL}]}) as request:
            self.assertTrue(deepseek.probe("sk-"+"s"*20)["connected"])
            self.assertEqual(request.call_args.args[1],"/models")
        with patch.object(deepseek,"request",return_value={"choices":[{"finish_reason":"stop",
                "message":{"content":json.dumps({"summary":"样本","impact":"positive","recommendations":[]})}}]}) as request:
            self.assertEqual(deepseek.interpret("key","黄金涨价")["summary"],"样本")
            self.assertEqual(request.call_args.args[1],"/chat/completions")
            self.assertEqual(request.call_args.args[2]["messages"][1]["content"],"黄金涨价")
        with patch.object(deepseek,"request",return_value={"choices":[{"finish_reason":"stop","message":{"content":" "}}]}):
            with self.assertRaisesRegex(deepseek.DeepSeekError,"未返回完整"):
                deepseek.interpret("key","黄金涨价")

    def test_model_recommendations_keep_out_of_archive_and_no_code_stocks_in_model_order(self):
        answer = {"summary":"光通信需求", "impact":"positive","topics":["光模块"],
                  "recommendations":[{"name":"上市示例","code":"688999","reason":"模型关联，不在本地归档","relationship":"supply_chain"},
                                     {"name":"待查代码股份","code":"","verify":"核对公开公告"},
                                     {"name":"中金黄金","code":"600489","relationship":"peer"}]}
        service = personal.PersonalResearch(Path(":memory:"),lambda:set())
        service.current={"id":"job","state":"running"}
        with patch.object(personal,"interpret",return_value=answer), \
                patch.object(personal,"connect_sqlite",side_effect=AssertionError("推荐不得查本地归档")), \
                patch.object(personal,"local_history",side_effect=AssertionError("推荐不得查本地行情")):
            service.run("job","unused","原文没有点名股票")
        picked=service.current["result"]["stocks"]
        self.assertEqual([(x["name"],x["code"]) for x in picked],
                         [("上市示例","688999"),("待查代码股份",""),("中金黄金","600489")])
        self.assertEqual(picked[0]["relationship"],"supply_chain")
        self.assertEqual(picked[1]["verify"],"核对公开公告")

    def confirm(self, instant, *, impact="positive", identity=ID):
        service=personal.PersonalResearch(Path(":memory:"),lambda:set())
        service.current={"id":identity,"state":"done","expires":float("inf"),
                         "result":{"impact":impact,"topics":["黄金"],"summary":"隐私内容不应保存",
                           "stocks":[{"id":0,"name":"中金黄金","code":"600400","relationship":"direct",
                                      "impact":impact,"reason":"上游私人来源"}]}}
        with patch.object(personal,"local_history",return_value={"dates":[DAY.isoformat(),NEXT],"history":{SYMBOL:BAR}}):
            return service.confirm(self.db,identity,[{"id":0,"code":"600489"}],lambda:instant)

    def test_manual_can_save_an_unmatched_recommendation_without_promotion(self):
        with patch.object(personal,"local_history",return_value={"dates":[DAY.isoformat(),NEXT],"history":{}}):
            service=personal.PersonalResearch(Path(":memory:"),lambda:set())
            service.current={"id":ID,"state":"done","expires":float("inf"),
                             "result":personal.recommendations({"topics":[],"impact":"positive",
                               "recommendations":[{"name":"海外代码待核","code":""}]})}
            note=service.confirm(self.db,ID,[{"id":0,"code":""}],lambda:at(9,18))
        self.assertEqual((note["stocks"][0]["name"],note["stocks"][0]["archiveStatus"]),("海外代码待核","unmatched"))
        self.assertEqual(personal_store.merge_rows(self.db,DAY.isoformat(),day_time(DAY,session.CUTOFF),[],set()),[])

    def test_manual_confirmation_is_point_in_time_and_never_enters_formal_watch(self):
        note=self.confirm(at(9,19))
        self.assertEqual(note["targetDay"],DAY.isoformat())
        raw=self.db.execute("SELECT payload FROM catalyst_personal").fetchone()[0]
        self.assertNotIn("隐私内容",raw)
        self.assertNotIn("上游私人",raw)
        preview=results.report(self.db,DAY.isoformat(),set())
        self.assertEqual(preview["rows"][0]["decision"]["reason"],"手动消息待独立核验")
        session.lock_pool(self.db,DAY,at(9,20),set())
        locked=store.candidates(self.db,DAY.isoformat())
        self.assertEqual(locked[0]["symbol"],SYMBOL)
        self.assertEqual(locked[0]["events"][0]["source"],personal_store.SOURCE)
        from market_ladder.watch.adjustments import read_pool
        self.assertFalse(read_pool(self.db,set(),target=DAY.isoformat())["stocks"])
        self.assertEqual(self.confirm(at(9,21),identity="late")["targetDay"],NEXT)
        self.assertEqual(len(store.candidates(self.db,DAY.isoformat())),1)

    def test_negative_lead_stays_in_research_and_official_risk_blocks_manual_positive(self):
        self.confirm(at(9,18),impact="negative",identity="risk")
        cutoff=day_time(DAY,session.CUTOFF)
        self.assertEqual(personal_store.merge_rows(self.db,DAY.isoformat(),cutoff,[],set()),[])
        self.confirm(at(9,19))
        event={"source":"cninfo","id":"letter","published":at(9,10).isoformat(),"seen":at(9,10).isoformat(),
               "precision":"time","title":"关于收到监管工作函的公告","stocks":{SYMBOL:"中金黄金"},"risk":True}
        with self.db:
            store.store_event(self.db,event)
        self.assertEqual(personal_store.merge_rows(self.db,DAY.isoformat(),cutoff,[],set()),[])

    def model_service(self, key=ID):
        service = personal.PersonalResearch(Path(":memory:"),lambda:set())
        service.current = {"id":key,"state":"done","expires":float("inf"),"result":personal.recommendations({
            "impact":"positive","topics":["黄金"],"summary":"黄金需求增加 sk-01234567890123456789",
            "recommendations":[{"name":"中金黄金","code":"600489","impact":"positive","reason":"受益于金价上涨 sk-abcdefghijklmnopqrst",
                                "relationship":"direct"}]})}
        return service

    def test_explicit_watch_is_pinned_and_retains_reason_then_can_queue_next_day(self):
        service = self.model_service()
        selected = [{"id":0,"code":"600489"}]
        with patch.object(personal,"watch_quotes",return_value={}), patch.object(personal,"local_history",
                return_value={"dates":[DAY.isoformat(),NEXT],"history":{SYMBOL:BAR}}):
            watched = service.confirm(self.db,ID,selected,lambda:at(9,21),intent="watch")
            self.assertEqual(watched["targetDay"],None)
            self.assertTrue(watched["stocks"][0]["flow"]["watch"])
            stock = read_pool(self.db,set(),target=DAY.isoformat())["stocks"][0]
            self.assertEqual((stock["primaryRole"],stock["pinned"]),("DS研判",True))
            self.assertIn("受益于金价上涨",stock["catalystReason"])
            queued = service.confirm(self.db,ID,selected,lambda:at(9,22),intent="catalyst")
            self.assertEqual((queued["targetDay"],queued["stocks"][0]["flow"]["queue"]),(NEXT,NEXT))
            self.assertTrue(queued["stocks"][0]["flow"]["watch"])
            preview = results.report(self.db,NEXT,set())["rows"]
            self.assertEqual(preview[0]["events"][0]["title"],"黄金需求增加 [已过滤密钥]")
            self.assertIn("受益于金价上涨",preview[0]["events"][0]["proof"]["note"])
            self.assertEqual(store.candidates(self.db,DAY.isoformat()),[])
            service.action(self.db,ID,0,"unwatch",lambda:at(9,24))
            self.assertFalse(read_pool(self.db,set(),target=DAY.isoformat())["stocks"])
            self.assertEqual(results.report(self.db,NEXT,set())["rows"][0]["symbol"],SYMBOL)
        raw, = self.db.execute("SELECT payload FROM catalyst_personal WHERE id=?",(ID,)).fetchone()
        self.assertNotIn("sk-",raw)
        self.assertIn("黄金需求增加",raw)
        self.assertIn("受益于金价上涨",raw)

    def test_saved_watch_queues_next_session_before_cutoff_without_an_active_job(self):
        service = self.model_service()
        service.current["result"]["stocks"][0]["reason"] = ""
        with patch.object(personal,"watch_quotes",return_value={}), patch.object(personal,"local_history",
                  return_value={"dates":[DAY.isoformat(),NEXT],"history":{SYMBOL:BAR}}):
            service.confirm(self.db,ID,[{"id":0,"code":"600489"}],lambda:at(9,10),intent="watch")
            stock = read_pool(self.db,set(),target=DAY.isoformat())["stocks"][0]
            self.assertEqual(stock["catalystReason"],"黄金需求增加 [已过滤密钥]")
            service.current = {}
            for _ in range(2):
                saved = service.action(self.db,ID,0,"queue",lambda:at(9,11))
                self.assertEqual(saved["stocks"][0]["flow"]["queue"],NEXT)
                self.assertTrue(saved["stocks"][0]["flow"]["watch"])
            self.assertFalse(results.report(self.db,DAY.isoformat(),set())["rows"])
            rows = results.report(self.db,NEXT,set())["rows"]
            self.assertEqual([r["symbol"] for r in rows],[SYMBOL])
            self.assertEqual(rows[0]["events"][0]["proof"]["note"],stock["catalystReason"])

    def test_saved_watch_can_queue_again_without_retargeting_earlier_catalysts(self):
        service = self.model_service()
        with patch.object(personal,"watch_quotes",return_value={}), patch.object(personal,"local_history",
                  return_value={"dates":[DAY.isoformat(),NEXT],"history":{SYMBOL:BAR}}):
            for intent in ("catalyst","watch"):
                service.confirm(self.db,ID,[{"id":0,"code":"600489"}],lambda:at(9,12),intent=intent)
            saved = service.action(self.db,ID,0,"queue",lambda:at(9,21))
            self.assertEqual((saved["targetDay"],saved["stocks"][0]["flow"]["queue"]),(DAY.isoformat(),NEXT))
            self.assertEqual(len(personal_store.saved_notes(self.db)),1)
            self.assertEqual(len(personal_store.merge_rows(self.db,DAY.isoformat(),at(9,20),[],set())),1)
            self.assertEqual(len(results.report(self.db,NEXT,set())["rows"]),1)
            service.action(self.db,ID,0,"remove",lambda:at(9,22))
            self.assertEqual(len(personal_store.merge_rows(self.db,DAY.isoformat(),at(9,20),[],set())),1)
            self.assertFalse(results.report(self.db,NEXT,set())["rows"])

    def test_watch_failure_remains_visible_alongside_next_day_queue(self):
        service = self.model_service()
        selected = [{"id":0,"code":"600489"}]
        missing = "该代码缺少当日有效报价或属于已排除股票"
        with patch.object(personal,"watch_quotes",return_value={}), patch.object(personal,"local_history",
                return_value={"dates":[DAY.isoformat(),NEXT],"history":{SYMBOL:BAR}}):
            service.confirm(self.db,ID,selected,lambda:at(9,22),intent="catalyst")
            with patch.object(personal,"write_watch_adjustment",side_effect=ValueError(missing)):
                reply = service.action(self.db,ID,0,"watch",lambda:at(10,30))["stocks"][0]
                self.assertEqual(reply["flow"]["queue"],NEXT)
                self.assertFalse(reply["flow"]["watch"])
                self.assertEqual(reply["flow"]["watchError"],missing)
            note = personal.read_note(self.db,ID)
            self.assertIsNone(personal.visible_note(self.db,note,set(),NEXT)["stocks"][0]["flow"]["watchError"])
            note["stocks"][0]["watchError"] = "催化与研判的 6 个独立席位已满"
            self.assertIsNone(personal.visible_note(self.db,note,set(),DAY.isoformat())["stocks"][0]["flow"]["watchError"])
            reply = service.action(self.db,ID,0,"watch",lambda:at(10,31))["stocks"][0]
        self.assertTrue(reply["flow"]["watch"])
        self.assertEqual(reply["flow"]["queue"],NEXT)
        self.assertIsNone(reply["flow"]["watchError"])

    def test_preview_without_history_does_not_enter_actual_lock(self):
        service = self.model_service()
        with patch.object(personal,"local_history",return_value={"dates":[DAY.isoformat(),NEXT],"history":{}}):
            queued = service.confirm(self.db,ID,[{"id":0,"code":"600489"}],lambda:at(9,19),intent="catalyst")
        self.assertEqual(queued["targetDay"],DAY.isoformat())
        self.assertTrue(results.report(self.db,DAY.isoformat(),set())["rows"][0]["personalPreview"])
        self.assertFalse(personal_store.merge_rows(self.db,DAY.isoformat(),at(9,20),[],set()))
        session.lock_pool(self.db,DAY,at(9,20),set())
        self.assertEqual(store.candidates(self.db,DAY.isoformat()),[])

    def test_remove_after_cutoff_does_not_change_late_lock_but_hides_saved_lead(self):
        service = self.model_service()
        with patch.object(personal,"local_history",return_value={"dates":[DAY.isoformat(),NEXT],"history":{SYMBOL:BAR}}):
            service.confirm(self.db,ID,[{"id":0,"code":"600489"}],lambda:at(9,19),intent="catalyst")
        self.assertEqual(service.action(self.db,ID,0,"remove",lambda:at(9,25))["stocks"],[])
        with patch.object(personal,"clock",return_value=at(9,25)):
            self.assertEqual(service.status(self.db,None)["saved"],[])
        session.lock_pool(self.db,DAY,at(9,26),set())
        self.assertEqual(store.candidates(self.db,DAY.isoformat())[0]["symbol"],SYMBOL)

    def test_watch_can_start_a_verified_trading_day_without_technical_archive_pool(self):
        service = self.model_service()
        with self.db:
            self.db.execute("DELETE FROM observation_pool")
            store.write_scan(self.db,DAY.isoformat(),"calendar","system",{"state":"ok","trading":True},at(8,55))
        with patch.object(personal,"watch_quotes",return_value={}):
            watched = service.confirm(self.db,ID,[{"id":0,"code":"600489"}],lambda:at(9,0),intent="watch")
        self.assertTrue(watched["stocks"][0]["flow"]["watch"])
        self.assertEqual(read_pool(self.db,set(),target=DAY.isoformat())["sourceDate"],PRIOR)
        self.assertIsNone(self.db.execute("SELECT 1 FROM observation_pool").fetchone())
