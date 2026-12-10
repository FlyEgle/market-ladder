import datetime as dt
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from market_ladder.core.db import open_database
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds import hithink_reasons as h
from market_ladder.review.reason_config import load_config
from market_ladder.workbench import reason_jobs as jobs
from market_ladder.workbench.hithink_session import HithinkSession, KEY_ENV


def stamp(day, hour=15):
    return int(dt.datetime.combine(dt.date.fromisoformat(day), dt.time(hour), SHANGHAI).timestamp()*1000)


class Reply:
    def __init__(self, data, code=0, status=200):
        self.data, self.code, self.status_code = data, code, status

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def json(self):
        return {"code":self.code, "message":"untrusted_message", "data":self.data}


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(load_config(), request_interval_seconds=0, retries=1, page_size=1)
        self.day = "2026-12-10"
        self.secret = 'fixture-only/"quoted"'

    def test_pages_since_shanghai_midnight_parse_null_reason(self):
        result = [Reply({"pagination":{"total":2,"pages":2,"page":i},"item":[row]})
                  for i,row in enumerate([{"ticker":"600001","limit_up_reason":" AI＋芯片 / AI ","limit_up_time":"09:57",
                         "continue_day_cnt":2, "open_times":0,"seal_money":782910000},
                         {"ticker":"000001","limit_up_reason":"  ","continue_day_text":"首板"}],1)]
        get = Mock(side_effect=result)
        client = h.Fuyao(self.secret,self.cfg,get=get)
        stocks, problems = client.pool(self.day)
        self.assertFalse(problems)
        self.assertEqual(stocks["sh600001"]["tags"],["AI","芯片"])
        self.assertEqual(stocks["sh600001"]["extra"]["open_times"],0)
        self.assertIsNone(stocks["sz000001"]["raw"])
        for index,call in enumerate(get.call_args_list,1):
            self.assertEqual(call.kwargs["params"],dict(page=index,size=1,date_ms=stamp(self.day,0)))
            self.assertEqual(call.kwargs["headers"],{"X-api-key":self.secret})
            self.assertFalse(call.kwargs["allow_redirects"])

    def test_business_and_http_errors_preserve_pages_and_do_not_echo_secrets(self):
        for code,http,state in [(2001,200,"auth_required"),(2003,200,"permission_denied"),
                                (4001,200,"rate_limited"),(0,429,"rate_limited"),(0,403,"permission_denied"),(0,401,"auth_required")]:
            with self.subTest(http=http,code=code):
                sleep = Mock()
                get = Mock(return_value=Reply({},code,http))
                client = h.Fuyao(self.secret,self.cfg,get=get,sleep=sleep)
                with self.assertRaises(h.SourceError) as e:
                    client.request(h.POOL,{})
                self.assertEqual(e.exception.state,state)
                self.assertNotIn("untrusted_message",str(e.exception))
                self.assertEqual(get.call_count,2 if state=="rate_limited" else 1)
                if state=="rate_limited":
                    with self.assertRaises(h.SourceError):
                        client.request(h.STATS,{})
                    self.assertEqual(get.call_count,2)
        echoed = h.Fuyao(self.secret,self.cfg,get=Mock(return_value=Reply({"items":[{"text":"prefix "+self.secret}]})))
        self.assertEqual(echoed.pool(self.day),({},["unavailable"]))
        get = Mock(side_effect=[Reply({"pagination":{"total":2,"page":1,"pages":2},"item":[{"ticker":"600001"}]}),
                                Reply({},2003)])
        stocks, issues = h.Fuyao(self.secret,self.cfg,get=get).pool(self.day)
        self.assertEqual(list(stocks),["sh600001"])
        self.assertEqual(issues,["permission_denied"])

    def test_long_retry_after_sets_cooldown_without_repeated_requests(self):
        reply = Reply({}, status=429)
        reply.headers = {"Retry-After": "180"}
        api = h.Fuyao(self.secret, self.cfg, get=Mock(return_value=reply), sleep=Mock(), clock=lambda: 1000)
        with self.assertRaises(h.SourceError):
            api.request(h.POOL, {})
        self.assertGreaterEqual(api.cooldown, 1180)
        with self.assertRaises(h.SourceError):
            api.request(h.STATS, {})
        self.assertEqual(api.get.call_count, 1)

    def test_news_priority_latest_split_days_today_fallback_date_guard(self):
        old = "2026-12-04"
        def row(day, hour, tag, desc):
            return {"create_time":stamp(day,hour),"thscode":"600001.SH","analysis_content":desc,"tag_code":tag,
                    "key_word_list":["芯片","芯片"]}
        def serve(url,params,**_):
            if url.endswith(h.NEWS):
                day=params["begin_date"]
                return Reply({"items":[row(day,10,"LIMIT_UP","早"),row(day,14,"LIMIT_UP","最新"),
                                       row(day,15,"SHARP_RISE","别的异动")]})
            return Reply({"timestamp":stamp(old),"item":[{"thscode":"000001.SZ","analysis_content":"旧稿"}]})
        get=Mock(side_effect=serve)
        client=h.Fuyao(self.secret,self.cfg,get=get)
        records,issues=client.analyses([old,self.day],self.day,{d:{"sh600001","sz000001"} for d in (old,self.day)})
        self.assertEqual(records[old]["sh600001"],{"summary":"最新","fullText":"最新","keywords":["芯片"]})
        self.assertNotIn("sz000001",records[self.day])
        self.assertEqual(issues[self.day],["unavailable"])
        self.assertEqual([c.kwargs["params"] for c in get.call_args_list if c.args[0].endswith(h.NEWS)],[
            {"begin_date":old,"end_date":old},{"begin_date":self.day,"end_date":self.day}])
        self.assertEqual(sum(c.args[0].endswith(h.TODAY) for c in get.call_args_list),1)

    def test_a_shares_news_links_match_full_article_and_shanghai_day_after_midnight(self):
        day, next_day, stock = self.day, "2026-12-11", "sh601579"
        article = "这是来源提供的完整分析。" * 25 + "\n第二段保留。"
        url = ("https://flow.10jqka.com.cn/app/anomaly_analysis/"
               f"?marketId=17&thsHqCode=601579&date={day}")
        row = {"domain": "A_SHARES", "link_url": url, "analysis_content": article,
               "create_time": stamp(day, 10), "last_anomaly_time": stamp(day, 14),
               "tag_code": "LIMIT_UP", "key_word_list": ["黄酒"]}
        get = Mock(return_value=Reply({"items": [row], "was_truncated": False}))
        api = h.Fuyao(self.secret, self.cfg, get=get)
        found, issues = api.analyses([day], next_day, {day: {stock}})
        record = found[day][stock]
        self.assertEqual(record["fullText"], article)
        self.assertEqual(record["summary"], article[:self.cfg["max_summary_chars"]])
        self.assertEqual(issues[day], [])
        self.assertEqual(get.call_count, 1)
        self.assertTrue(get.call_args.args[0].endswith(h.NEWS))

        conflicts = [
            {"domain": "FUND"}, {"domain": "HK_STOCKS"}, {"domain": "US_STOCKS"},
            {"link_url": url.replace("flow.10jqka.com.cn", "example.org")},
            {"link_url": url.replace("marketId=17", "marketId=33")},
            {"link_url": url.replace(day, next_day)},
            {"link_url": url + "&thsHqCode=000001"}, {"thscode": "000001.SZ"},
            {"create_time": stamp(next_day, 10)},
        ]
        for change in conflicts:
            with self.subTest(change=change):
                self.assertIsNone(h.analysis_record(dict(row, **change), self.cfg))
        self.assertIsNone(h.analysis_record(row, self.cfg, requested="sz000001"))

    def test_stats_date_validation_and_truncated_day_scoped_stock_requery(self):
        symbol = "sh600001"
        client = h.Fuyao(self.secret,self.cfg)
        with patch.object(client,"request",return_value={"trade_date":"2026-11-30","seal_rate":0.7}):
            with self.assertRaises(h.SourceError):
                client.stats(self.day)
        def response(_path, params):
            if "thscode" not in params:
                return {"items":[],"was_truncated":True}
            return {"items":[{"analysis_content":"该日该股", "first_publish_time":stamp(self.day),
                "create_time":stamp(self.day),"tag_code":"LIMIT_UP"}],"was_truncated":False}
        with patch.object(client,"request",side_effect=response) as ask:
            data,issues = client.analyses([self.day],self.day,{self.day:{symbol}})
        self.assertEqual(data[self.day][symbol]["summary"],"该日该股")
        self.assertFalse(issues[self.day])
        self.assertEqual(ask.call_args.args[1]["thscode"],"600001.SH")


class JobTests(unittest.TestCase):
    def test_full_article_backfills_legacy_summary_without_losing_paragraphs_or_downgrading(self):
        day, sym = "2026-12-10", "sh601579"
        cfg = load_config()
        first = "当日公开解读" * cfg["max_summary_chars"]
        body = "  " + first + "\r\n  第二段，保留缩进。\n"
        row = {"analysis_content":body,"thscode":"601579.SH","tag_code":"LIMIT_UP",
               "create_time":stamp(day), "key_word_list":["业务进展"]}
        _, _, article = h.analysis_record(row, cfg)
        brief = body.strip()[:cfg["max_summary_chars"]]
        self.assertEqual((article["fullText"], article["summary"]), (body, brief))
        with TemporaryDirectory() as temp:
            path = Path(temp) / "market.sqlite3"
            db = open_database(path)
            # Model a pre-upgrade database, including callers using the positional INSERT.
            with db:
                db.execute("DROP TABLE limit_reason_text")
                db.execute("INSERT INTO limit_reason_day VALUES(?,?,?,?,?,?,?,?,?)",
                           (day,sym,h.SOURCE,"黄酒",'["黄酒"]',brief,"[]","首板","旧采集"))
            db.close()
            db = open_database(path)
            self.addCleanup(db.close)
            self.assertEqual(db.execute("SELECT count(*) FROM limit_reason_text").fetchone()[0],0)
            for attempt in (article, {"summary":"更短简报","fullText":"更短简报","keywords":["临时"]},
                            {"summary":"仅摘要无全文"}, {}, article):
                with db:
                    jobs.persist(db, day, {sym}, {}, {sym:attempt}, {}, [], "补采")
            self.assertEqual(db.execute("SELECT body FROM limit_reason_text WHERE day=? AND symbol=? AND source=?",
                                        (day,sym,h.SOURCE)).fetchall(),[(body,)])
            brief_row = db.execute("SELECT reason_summary,keywords FROM limit_reason_day").fetchone()
            self.assertEqual((brief_row[0],json.loads(brief_row[1])), (brief, ["业务进展"]))
            # Full text must not be added to the regular archive metadata / public summary fields.
            self.assertNotIn("第二段",db.execute("SELECT stats_json FROM limit_reason_meta").fetchone()[0])
            with db:
                jobs.persist(db, day, {sym}, {}, {}, {}, ["auth_required"], "失败")
            self.assertEqual(db.execute("SELECT body FROM limit_reason_text").fetchone()[0],body)

    def test_key_reflected_after_excerpt_is_rejected_before_database_persistence(self):
        cfg = dict(load_config(), request_interval_seconds=0)
        key, sym, day = "synthetic credential", "sh601579", "2026-12-10"
        row = {"analysis_content":"说" * cfg["max_summary_chars"] + key, "thscode":"601579.SH",
               "tag_code":"LIMIT_UP","create_time":stamp(day)}
        client = h.Fuyao(key, cfg, get=Mock(return_value=Reply({"items":[row]})))
        news, problems = client.analyses([day], "2026-12-11", {day:{sym}})
        self.assertFalse(news[day])
        self.assertEqual(problems[day], ["unavailable"])
        with TemporaryDirectory() as temp:
            db = open_database(Path(temp)/"research.sqlite3")
            self.addCleanup(db.close)
            with db:
                result = jobs.persist(db, day, {sym}, {}, news[day], {}, problems[day], "采集")
            self.assertEqual(db.execute("SELECT count(*) FROM limit_reason_text").fetchone()[0],0)
            self.assertNotIn(key,json.dumps(result))

    def test_atomic_merge_preserves_verified_reason_and_stats_on_partial_or_auth_failure(self):
        with TemporaryDirectory() as temp:
            db=open_database(Path(temp)/"market.sqlite3"); self.addCleanup(db.close)
            day="2026-12-10"; sym="sh600001"; src=h.SOURCE
            with db:
                jobs.persist(db,day,{sym},{sym:{"raw":"芯片","tags":["芯片"],"continue":"2连板","extra":{"open_times":0}}},
                             {sym:{"summary":"当日解读","keywords":["芯片"]}},
                             {"trade_date":day,"seal_rate":0.75},[],"first")
                jobs.persist(db,day,{sym},{sym:{"raw":None,"tags":[],"extra":{}}},{},{},["partial"],"second")
                jobs.persist(db,day,{sym},{},{},{},["auth_required"],"third")
            self.assertEqual(db.execute("SELECT raw_reason,reason_summary FROM limit_reason_day WHERE source=?",(src,)).fetchone(),
                             ("芯片","当日解读"))
            meta=db.execute("SELECT covered,stats_json,captured_at FROM limit_reason_meta").fetchone()
            self.assertEqual(meta[0],1);self.assertEqual(json.loads(meta[1])["seal_rate"],0.75)
            self.assertNotEqual(meta[2],"third")

    def test_missing_key_backfill_only_archived_days_reports_safe_status(self):
        with TemporaryDirectory() as temp:
            path=Path(temp)/"market.sqlite3";db=open_database(path); self.addCleanup(db.close)
            with db:
                for day in ("2026-11-30","2026-12-01","2026-12-04"):
                    db.execute("INSERT INTO session VALUES(?,?)",(day,'{"stocks":[{"code":"600001"}]}'))
            session=Mock();session.token.return_value=None
            with patch("requests.get",side_effect=AssertionError):
                job=jobs.start(path,"2026-12-04",2,background=False,session=session)
            self.assertEqual(job["result"],"missing_key")
            self.assertEqual([r["day"] for r in job["days"]],["2026-12-04","2026-12-01"])
            self.assertEqual(db.execute("SELECT count(*) FROM limit_reason_meta WHERE status='missing_key'").fetchone()[0],2)
            self.assertEqual(jobs.status(path)["state"],"done")

    def test_successful_automatic_archive_is_idempotent_until_final_edition(self):
        with TemporaryDirectory() as temp:
            path=Path(temp)/"market.sqlite3";db=open_database(path);self.addCleanup(db.close)
            day="2026-12-10";session=Mock();session.token.return_value="fixture"
            with db:
                db.execute("INSERT INTO session VALUES(?,?)",(day,'{"provisional":true,"stocks":[{"code":"600001"}]}'))
            with patch.object(jobs, "collect", return_value=[{"day":day,"status":"ok","covered":1,"total":1,"warnings":[]}]) as fetch:
                jobs.start(path, day, background=False, session=session, automatic=True)
                jobs.start(path, day, background=False, session=session, automatic=True)
                self.assertEqual(fetch.call_count,1)
                with db:
                    db.execute("UPDATE session SET payload=json_set(payload,'$.provisional',0) WHERE day=?",(day,))
                jobs.start(path, day, background=False, session=session, automatic=True)
                self.assertEqual(fetch.call_count,2)

    def test_keychain_environment_validate_forget_no_secret_in_status(self):
        secret="mock fuyao credential".replace(" ","_")
        with patch.dict("os.environ",{KEY_ENV:secret}):
            session=HithinkSession(None)
            self.assertEqual(session.status()["source"],"environment")
            self.assertNotIn(secret,str(session.status()))
            self.assertTrue(session.forget()[0]["configured"])
        storage=Mock();storage.load.return_value=None
        session=HithinkSession(storage)
        with patch.dict("os.environ",{KEY_ENV:""}), patch.object(h.Fuyao,"request",return_value={"pagination":{},"item":[]}):
            body,status=session.connect(secret,remember=True)
            self.assertEqual(status,200); self.assertTrue(body["remembered"])
            storage.save.assert_called_once_with(secret)
            self.assertNotIn(secret,str(body))
            once=HithinkSession(storage);storage.load.return_value=secret
            self.assertEqual(once.token(),secret)
            self.assertNotIn(secret,str(once.status()))
            self.assertEqual(session.forget()[1],200)
            self.assertFalse(session.status()["configured"])
