import datetime as dt
import subprocess
import sys
import json
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock, patch

from market_ladder.catalyst import selection
from market_ladder.catalyst import manual, parsers, pipeline as c, results, session, store
from market_ladder.catalyst import event_research as research
from market_ladder.catalyst import funnel as f
from market_ladder.catalyst import scheduler as schedule
from market_ladder.feeds import disclosures as sources
from market_ladder.feeds import ifind
from market_ladder.feeds import event_research as event_feeds
from market_ladder.core.db import connect_sqlite, initialize
from market_ladder.core.locks import database_lock
from market_ladder.paths import ROOT
from market_ladder.feeds.market import SHANGHAI, quote_records
from market_ladder.watch.adjustments import read_pool
from market_ladder.workbench.details import merge_catalyst_detail

DAY = dt.date(2026, 12, 3)
PRIOR = DAY - dt.timedelta(days=1)
TARGET = DAY.isoformat()
SYMBOL = "sh600000"


def at(hour, minute, second=0, *, day=DAY):
    return dt.datetime.combine(day, dt.time(hour, minute, second), SHANGHAI)


def event(uid="1", symbol=SYMBOL, *, published=None, seen=None, source="cninfo", precision="time"):
    return {
        "source": source, "id": uid, "title": "关于签署重大合同的公告",
        "published": published or at(20, 0, day=PRIOR).isoformat(),
        "seen": seen or at(8, 50).isoformat(), "precision": precision,
        "url": "https://static.cninfo.com.cn/notice.pdf", "stocks": {symbol: "示例股票"},
        "proof": {"kind": "重大合同或中标", "note": "金额明确"},
    }


def stock(symbol=SYMBOL, uid="1", **extras):
    return {"symbol": symbol, "name": "示例股票", "power": 3, "typical": 180_000_000,
            "runup": 3, "runupRisk": False, "events": [event(uid, symbol)], **extras}


def quote(**extras):
    return {"stamp": "20261203092510", "name": "示例股票", "close": D("10.40"),
            "open": D("10.40"), "previous": D(10), "amount": D(18_000_000), "upper": D(11),
            "bid": D("10.40"), "bidLots": D(5000), "ask": D("10.41"), "askLots": D(2000), **extras}


class StartupTests(unittest.TestCase):
    def test_shadow_option_forbids_pinned_dates_but_accepts_unpinned_runtime(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as folder:
            # The valid argument set reaches SQLite and fails here because the DB parent is missing.
            # It requires no loopback socket, public request or real archive.
            command = [sys.executable, "-m", "market_ladder", "serve", "--catalyst-shadow", "--port", "8767",
                       "--db", str(Path(folder)/"missing"/"test.sqlite3")]
            valid = subprocess.run(command, capture_output=True, text=True, timeout=3)
            pinned = subprocess.run([*command,"--day",TARGET], capture_output=True, text=True, timeout=3)
        self.assertIn("unable to open database file",valid.stderr)
        self.assertIn("--catalyst-shadow 需要",pinned.stderr)


class SourceTests(unittest.TestCase):
    def test_yahoo_daily_bar_open_label_does_not_qualify_before_us_close(self):
        dates=[at(22,30,day=DAY-dt.timedelta(days=n)).timestamp() for n in (2,1,0)]
        data={"chart":{"result":[{"timestamp":dates,"indicators":{"quote":[{"close":[100,102,150]}]}}]}}
        previous,latest,close,move=event_feeds.closed_returns(data,at(23,30))
        self.assertEqual((previous,latest,close.date(),close.hour),(DAY-dt.timedelta(days=2),PRIOR,DAY,5))
        self.assertAlmostEqual(move,2.)

    def test_overseas_sector_falls_back_when_primary_returns_only_yesterdays_archive(self):
        prior = DAY-dt.timedelta(days=2)
        delayed = ([{"date": day.strftime("%m/%d/%Y"), "close": price}
                    for day,price in ((prior, "99"),(PRIOR,"100"))])
        opens = [at(22,30,day=day).timestamp() for day in (PRIOR,DAY)]
        nasdaq = {"data":{"tradesTable":{"rows":delayed}}}
        backup = {"chart":{"result":[{"timestamp":opens,"indicators":{"quote":[{"close":[100,103]}]}}]}}
        def reply(url, **_options):
            return backup if "yahoo.com" in url else nasdaq
        feed=Mock()
        feed.read.return_value=b""
        feed.get_json.side_effect=reply
        with patch.object(event_feeds,"Feed") as source:
            source.return_value.__enter__.return_value=feed
            report=event_feeds.overnight_sectors(at(8,50,day=DAY+dt.timedelta(days=1)))
        self.assertEqual((report["state"],report["count"]),("ok",4))
        self.assertTrue(all(row["session"]==DAY.isoformat() and row["provider"]=="Yahoo" and not row["stale"]
                            for row in report["rows"]))

    def test_tencent_uses_one_batch_and_ignores_backup_cooldowns(self):
        fields = [""] * 34
        fields[30] = "2026-12-03 16:00:01"
        lines = []
        for symbol, move in (("SPY", 1), ("SMH", 1.5), ("XLK", 2), ("XLE", -3), ("XLB", 0)):
            fields[3], fields[4] = str(100 + move), "100"
            lines.append('v_us' + symbol + '="' + "~".join(fields) + '";')
        now = at(8, 50, day=DAY + dt.timedelta(days=1))
        with patch.object(event_feeds, "Feed") as source:
            feed = source.return_value.__enter__.return_value
            feed.read.return_value = "\n".join(lines).encode("gb18030")
            report = event_feeds.overnight_sectors(now, {"Yahoo": (now + dt.timedelta(minutes=15)).isoformat()})
        feed.read.assert_called_once_with(event_feeds.QQUOTE + "usSPY,usSMH,usXLK,usXLE,usXLB")
        self.assertEqual((report["state"], report["count"]), ("ok", 4))
        self.assertTrue(all(row["provider"] == "腾讯" and row["session"] == TARGET for row in report["rows"]))
        self.assertAlmostEqual(next(row["relative"] for row in report["rows"] if row["symbol"] == "XLE"), -4)
        only_intraday = feed.read.return_value.replace(b"16:00:01", b"15:59:59")
        self.assertFalse(event_feeds.tencent_returns(only_intraday, now, ("SPY", "SMH")))

    def test_us_return_uses_last_completed_holiday_session(self):
        eastern = event_feeds.US_TZ
        self.assertEqual(event_feeds.latest_closed_us(dt.datetime(2026, 11, 26, 17, tzinfo=eastern)),
                         dt.date(2026, 11, 25))
        self.assertEqual(event_feeds.latest_closed_us(dt.datetime(2026, 11, 27, 13, 1, tzinfo=eastern)),
                         dt.date(2026, 11, 27))
        self.assertEqual(event_feeds.latest_closed_us(dt.datetime(2026, 4, 3, 17, tzinfo=eastern)),
                         dt.date(2026, 4, 2))

    def test_regulator_budget_and_consecutive_failure_cooldown(self):
        with patch.object(event_feeds, "Feed") as source:
            source.return_value.__enter__.return_value.read.side_effect = sources.SourceError("ReadTimeout")
            error = event_feeds.regulator_events(PRIOR)
        source.assert_called_once_with(event_feeds.SASAC, interval=.6, deadline=4)
        self.assertEqual(error["state"], "error")
        midnight = at(0, 0)
        c.apply_sasac_cooldown(error, {}, midnight)
        self.assertNotIn("retryAt", error)
        repeated = {"state": "error"}
        c.apply_sasac_cooldown(repeated, error, midnight)
        self.assertEqual(dt.datetime.fromisoformat(repeated["retryAt"]), midnight + dt.timedelta(days=1))

    def test_ifind_parses_sse_and_keeps_credentials_off_command_line(self):
        frame = b'event: message\ndata: {"id":1,\ndata: "result":{"ok":true}}\n\n'
        curl = Mock(stdout=frame+b'\n200', stderr=b'HTTP/2 200\r\ncontent-type: text/event-stream\r\nmcp-session-id: test-session\r\n')
        headers = {"Authorization":"test-only-key"}
        with patch.object(ifind.subprocess,"run",return_value=curl) as run:
            self.assertEqual(ifind.rpc(headers,"initialize",request_id=1),{"ok":True})
        self.assertEqual(headers["Mcp-Session-Id"],"test-session")
        self.assertNotIn("test-only-key"," ".join(run.call_args.args[0]))
        self.assertIn(b"test-only-key",run.call_args.kwargs["input"])

    def test_ifind_financial_news_keeps_sources_and_never_uses_seen_as_published(self):
        records = [{"资讯标题":"<b>化工新闻</b>","URL":"https://example.com/story","信息来源":"财闻"},
                   {"资讯标题":"化工新闻","URL":"https://example.com/story"},
                   {"资讯标题":"另一个线索","URL":"javascript:alert(1)"},{"备注":"热度算法说明"}]
        payload = {"code":1,"data":{"result":records}}
        result = ifind.parse_news({"content":[{"type":"text","text":json.dumps(payload)}]},at(21,30))
        self.assertEqual(result,[{"title":"化工新闻","url":"https://example.com/story","source":"财闻","seen":at(21,30).isoformat()},
                                 {"title":"另一个线索","url":"","source":"","seen":at(21,30).isoformat()}])

    def test_ifind_uses_only_the_read_only_news_call_and_stops_on_restriction(self):
        key = "test-only-credential-value"
        result = {"structuredContent":{"code":1,"data":{"result":[{"资讯标题":"样本头条"}]}}}
        with patch.object(ifind,"rpc",side_effect=[{"protocolVersion":"2025-03-26"},{},result]) as rpc, \
                patch.object(ifind.time,"sleep"), patch.object(ifind,"clock",return_value=at(21,30)):
            self.assertEqual(ifind.fetch_news(key)["count"],1)
        self.assertEqual([call.args[1] for call in rpc.call_args_list],["initialize","notifications/initialized","tools/call"])
        self.assertEqual(rpc.call_args.args[2],{"name":"search_trending_news","arguments":{"time_scope":"24小时","size":10}})
        with patch.object(ifind,"rpc",side_effect=sources.Restricted("暂不可用")) as rpc:
            failure=ifind.fetch_news(key)
        self.assertIn("retryAt",failure)
        self.assertNotIn(key,str(failure))
        rpc.assert_called_once()

    def test_cn_midnight_preserves_date_and_direct_exchange_code(self):
        row = {"secCode": "688543", "secName": "示例股票", "announcementTitle": "签订<b>重大合同</b>",
               "announcementId": "42", "announcementTime": int(at(0, 0).timestamp()*1000),
               "adjunctUrl": "finalpage/notice.pdf"}
        item = sources.cn_event(row, at(21, 30, day=PRIOR))
        self.assertEqual((item["precision"], item["published"]), ("date", TARGET))
        self.assertEqual(item["stocks"], {"sh688543": "示例股票"})
        self.assertTrue(c.in_window(item, at(15, 0, day=PRIOR), at(9, 20)))
        self.assertFalse(c.in_window({**item, "published": PRIOR.isoformat()}, at(15, 0, day=PRIOR), at(9, 20)))
        self.assertIsNone(sources.cn_event({**row, "adjunctUrl": "//example.com/x.pdf"}, at(8, 0)))

    def test_cls_keeps_official_red_b_and_never_extracts_stock_names_from_text(self):
        row = {"id": 5, "ctime": int(at(8, 20).timestamp()), "title": "示例股票，盘前发布",
               "content": "另一股票", "level": "B",
               "stock_list": [{"StockID": "sz000158", "name": "示例股票"}, {"StockID":"hk00005"},
                              {"StockID": "sh688023", "name": "科创股"}]}
        item = sources.cls_event(row, at(9, 0), red=True)
        self.assertEqual(item["stocks"], {"sz000158": "示例股票", "sh688023": "科创股"})
        self.assertEqual(sources.cls_event({**row,"stock_list":[]}, at(9, 0), red=True)["stocks"], {})
        self.assertIsNone(sources.cls_event({**row,"level":"C"}, at(9, 0), red=False))

    def test_cache_downgrade_is_signed_and_a_macro_story_can_omit_stock_list(self):
        typed = {"id": 1, "title": "宏观快讯", "ctime": int(at(8, 20).timestamp()), "level": "A"}
        invalid = {"id": 2, "ctime": None}
        feed = Mock()
        feed.get_json.return_value = {"errno": 0, "data": {"roll_data": [typed, invalid]}}
        params = {"name": "telegraph"}
        rows = sources.cls_page(feed, params, red=False)
        self.assertEqual(feed.get_json.call_args.kwargs["params"], sources.cls_signed(params))
        self.assertEqual(rows, [typed])
        self.assertEqual(sources.cls_event(rows[0], at(9, 0), red=False)["stocks"], {})

    def test_cls_pagination_overlaps_id_without_moving_floor_or_duplicating(self):
        newest = int(at(9, 10).timestamp())
        def row(uid, minutes):
            return {"id": uid, "ctime": newest-minutes*60, "title": "公布", "level": "B", "stock_list": []}
        with patch.object(sources, "clock", return_value=at(9,10)), patch.object(sources, "cls_page",
                side_effect=[[row(1,0),row(2,2)], [row(2,2),row(3,5),row(4,11)]]) as fetch:
            items, result = sources.cls_electric(at(9,0))
        self.assertEqual((result["state"], result["pages"]), ("ok", 2))
        self.assertEqual([row["id"] for row in items], ["1","2","3"])
        self.assertLess(fetch.call_args_list[1].args[1]["last_time"], newest)

    def test_cls_rate_limit_stops_and_schema_failure_uses_visible_partial_fallback(self):
        with patch.object(sources, "cls_page", side_effect=sources.Restricted("HTTP 429")) as fetch:
            items, result = sources.cls_electric(at(8,0))
            self.assertEqual((items,result["state"],fetch.call_count), ([], "error", 1))
        parsed = {"id": 11, "ctime": int(at(8,35).timestamp()), "title":"公告", "level":"B", "stock_list":[]}
        with patch.object(sources, "clock", return_value=at(9,0)), patch.object(sources, "cls_page",
                side_effect=[sources.SourceError("签名变化"), [parsed]]):
            items, result = sources.cls_electric(at(8,0))
        self.assertEqual((len(items), result["state"], items[0]["red"]), (1, "partial", False))

    def test_cn_requests_stop_on_429_and_mark_pages_truncated(self):
        stub = Mock()
        stub.get_json.side_effect = [{"announcements": [], "hasMore":True}, sources.Restricted("HTTP 403")]
        with patch.object(sources.Feed, "__enter__", return_value=stub):
            _, result = sources.cninfo(PRIOR, DAY, keywords=("业绩预告","重组","中标"))
        self.assertEqual(stub.get_json.call_count, 2)
        self.assertEqual(result["state"], "partial")
        self.assertIn("业绩预告未回补完", result["errors"])

    def test_overseas_recomputes_from_previous_and_marks_delay(self):
        data = (b'v_fuCL="delay~WTI~CL~90~80~~~~~~~~~~~~~~~~~~~~~~~~~~2026-12-02 19:00:00~9~100";'
                b'v_hf_XAU="140,999,0,0,0,0,09:00:00,100,0,0,0,0,2026-12-03,GOLD";')
        rows = {item["code"]:item for item in sources.overseas_rows(data, at(9, 5))}
        self.assertEqual(rows["hf_XAU"]["change"], 40)
        self.assertEqual(rows["fuCL"]["change"], 12.5)
        self.assertTrue(rows["fuCL"]["delayed"])


class EligibilityTests(unittest.TestCase):
    def test_order_currency_table_revenue_share_and_engineering(self):
        kind = parsers.announcement_kind("关于子公司签署日常经营重大合同的公告")
        original = "订单总金额（金额不包含未来续约费用并以交付进度及对账结果为准）为1.45亿美元，折合人民币约9.72亿元。履约期限至2027年12月31日。占公司最近一个会计年度经审计营业收入的23.1%。"
        proof, reason = parsers.verify(kind,"日常经营重大合同",original,explain=True)
        self.assertIsNone(reason)
        self.assertEqual((proof["yuan"],proof["revenueRatio"],proof["longCycle"]),(972_000_000,23.1,False))
        self.assertTrue(f.order_strength(proof,{"floatCap":30_000_000_000})["elastic"])
        values = {
            "采购金额2,000万美元":136_000_000,
            "预计订单金额2,000万欧元":146_000_000,
            "含税总金额1.2亿港元":102_000_000,
            "采购金额（万元） 32,500":325_000_000,
            "采购金额（单位：万元） 32,500":325_000_000,
        }
        for text, amount in values.items():
            with self.subTest(text=text):
                self.assertEqual(parsers.verify(kind,"采购重大合同",text)["yuan"],amount)
        proof = parsers.verify(kind,"日常市政环保合同","中标金额为1.2亿元，履约期限为三年。")
        proof = f.order_strength(proof,{"floatCap":1_000_000_000},{"typical":60_000_000})
        self.assertEqual((proof["floatCapRatio"],proof["longCycle"],proof["elastic"]),(12.,True,True))
        self.assertEqual(f.decision({"events":[{"source":"cninfo","proof":proof}]})["state"],"doubt")
        self.assertAlmostEqual(f.order_strength(proof,{},{"typical":60_000_000})["liquidityMultiple"],.1333333)

    def test_formal_majority_transaction_profit_sale_and_regulatory_warning(self):
        title = "关于筹划重大资产重组暨关联交易的提示性公告"
        body = "公司拟以支付现金的方式购买胜创光电51%的股权。交易尚需履行审批程序。"
        proof, reason = parsers.verify(parsers.announcement_kind(title),title,body,explain=True)
        self.assertIsNone(reason)
        self.assertEqual((proof["kind"],proof["stage"]),("并购或控制权取得","审批待交割"))
        self.assertIsNone(parsers.verify(parsers.CONTROL_TAKE,title,body.replace("51%","20%")))
        title = "关于转让控股子公司部分股权的公告"
        body = "本次交易预计将增加公司2026年度归属于上市公司股东的净利润约33.0亿元。"
        proof = parsers.verify(parsers.announcement_kind(title),title,body)
        self.assertEqual(proof["yuan"],3_300_000_000)
        self.assertIsNone(parsers.verify(parsers.ASSET_SALE,title,"转让价款33亿元。目标公司上期净利润1亿元。"))
        self.assertEqual(research.review_notice("关于收到上交所就购买股权资产发出的问询函的公告")["kind"],"监管问询")
        self.assertTrue(parsers.negative_notice("股权转让与16亿元赔偿风险",DAY))
        self.assertEqual(parsers.risk_kind("公司不存在退市风险"),None)

    def test_producer_purity_and_board_with_no_limits(self):
        symbols = ("sh603986","sh688110","sz000034","sh600489","sh600547","sh600916")
        names = ("兆易创新","东芯股份","神州数码","中金黄金","山东黄金","中国黄金")
        captions = {"存储芯片":symbols[:3],"黄金概念":symbols[3:],
                    "C39计算机、通信和其他电子设备制造业":symbols[:2],
                    "F51批发业":(symbols[2],symbols[5]),"B09有色金属矿采选业":symbols[3:5]}
        quotes = {symbol:{"name":name,"previous":"10","close":close,"amount":amount}
                  for symbol,name,close,amount in zip(symbols,names,("10.2","10.3","10.8","10.4","10.2","10"),
                                                     (200e6,150e6,5000e6,230e6,200e6,600e6))}
        session = {"marketQuotes":quotes,"stocks":[],"membership":[
            {"kind":"concept" if name in ("存储芯片","黄金概念") else "industry",
             "full":True,"name":name,"symbols":members} for name,members in captions.items()]}
        for theme, expected in (("存储芯片",symbols[:2]),("黄金",symbols[3:5])):
            result = f.theme_targets({"topics":[theme],"stocks":{}},session,{symbols[2],symbols[5]},set(),set())
            self.assertEqual(set(result[0][3]),set(expected))
        self.assertEqual(f.theme_strength("黄金概念",session),{"count":0,"ratio":0.,"median":2.})
        self.assertEqual(f.headline_topics("美股闪迪、美光科技及SK海力士盘中大涨"),["存储芯片"])
        self.assertEqual(f.headline_topics("存储芯片价格有望大涨"),[])

    def test_storage_anchors_keep_their_purity_and_exempt_broad_industry_labels(self):
        shannon, demingli, giga, peer, loosely_related = "sz300475", "sz001309", "sh603986", "sh688009", "sz000034"
        symbols = (shannon, demingli, giga, peer, loosely_related)
        records = [{"kind":"concept","name":"存储芯片","symbols":symbols,"full":True},
                   {"kind":"industry","name":"批发业","symbols":[shannon, loosely_related]},
                   {"kind":"industry","name":"电子","symbols":[peer]}]
        records.extend({"kind":"concept","name":f"宽基标签{i}","symbols":[shannon, demingli, giga]} for i in range(28))
        session = {"membership":records,"marketQuotes":{
            symbol:{"name":"主体"+symbol, "amount":600e6} for symbol in symbols}}
        group = f.theme_targets({"topics":["存储芯片"],"stocks":{}}, session, set(), set(), set())[0]
        ranked = list(group[3])
        self.assertEqual(set(ranked[:3]), {shannon, demingli, giga})
        self.assertEqual(ranked[3], peer)
        self.assertNotIn(loosely_related, ranked)

    def test_growth_stocks_count_10_percent_price_moves_without_limit_ups(self):
        days = [(DAY-dt.timedelta(days=n)).isoformat() for n in range(65,0,-1)]
        bars = {date:{"close":"10","preclose":"10","high":"10","tradestatus":"1","amount":"62000000","isST":"0"}
                for date in days}
        for date in days[6:8]:
            bars[date].update(close="11.0",high="11.2")
        symbol="sh688096"
        history=f.historical_inputs(bars,days,symbol)
        self.assertEqual((history["bigDays60"],history["limitUps60"]),(2,0))
        self.assertEqual(f.core_quality(history,symbol),"弹性前排")
        self.assertIsNone(f.core_quality(history,"sh600096"))

    def test_framework_and_contract_without_explicit_amount_do_not_qualify(self):
        for title, subtitle in (("签订重大合同暨战略框架协议", "框架意向协议无约束金额"),
                                ("关于被确定为第一中标候选人的公告", "仅为预中标或候选人")):
            proof, reason = parsers.verify(parsers.announcement_kind(title), title, "金额100亿元。", explain=True)
            self.assertIsNone(proof)
            self.assertIn(subtitle, reason)
        kind = parsers.announcement_kind("关于签订重大合同的公告")
        self.assertIsNone(parsers.verify(kind, "重大合同", "合同金额涉及商业秘密不予披露。其他资产收入120亿元。"))
        result = parsers.verify(kind, "重大合同", "合同金额：人民币585,600,000元（含税）。")
        self.assertEqual(result["yuan"], 585_600_000)
        self.assertIsNone(parsers.verify(kind, "中标公告", "中标金额：900万元。"))
        self.assertEqual(parsers.verify(kind, "中标公告", "中标金额：1.1亿元。")["yuan"], 110_000_000)

    def test_forecast_compares_current_floor_with_previous_ceiling_and_shared_units(self):
        kind = parsers.announcement_kind("2026 年业绩预告修正公告")
        fail = "前次预计归母净利润8,000至10,000万元。修正后预计归母净利润11,900至16,000万元。"
        good = "原预计归属于上市公司股东的净利润8,000万元至10,000万元。本次预计归母净利润12,000至13,000万元。"
        self.assertIsNone(parsers.verify(kind, "业绩预告", fail))
        self.assertIsNone(parsers.verify(kind, "业绩预告", "本次预计归母净利润13亿元，同比增长300%。"))
        self.assertIsNone(parsers.verify(kind, "业绩预告", good.replace("12,000至13,000","不超过13,000")))
        self.assertIn("20.0%", parsers.verify(kind, "业绩预告", good)["note"])

    def test_first_earnings_requires_positive_both_metrics_and_conservative_floor(self):
        title = "2026 年度业绩预告"
        body = ("归属于上市公司股东的净利润：盈利 3,000 到 4,000 万元，"
                "比上年同期增长 50% 至 72%。扣除非经常性损益后的净利润：盈利 800 万元。")
        proof = parsers.verify("业绩超预期", title, body)
        self.assertEqual((proof["profitFloor"], proof["adjustedProfitFloor"], proof["yoyFloor"]),
                         (30_000_000, 8_000_000, 50))
        for edited in (body.replace("3,000 到", "2,999 到"), body.replace("50% 至", "49% 至"),
                       body.replace("盈利 800 万元", "亏损 800 万元"), body.split("。扣除")[0],
                       body.replace("盈利 3,000 到 4,000", "不超过 4,000"),
                       body.replace("比上年同期增长", "去年同比下降")):
            with self.subTest(edited=edited):
                self.assertIsNone(parsers.verify("业绩超预期", title, edited))
        self.assertIsNone(parsers.verify("业绩超预期", title+"修正公告", body))

    def test_first_brief_table_and_turnaround_have_separate_checks(self):
        report = """单位：人民币元
项目 本报告期 上年同期 增减变动幅度（％）
归属于上市公司股东的净利润 30,000,000 18,000,000 66.67
归属于上市公司股东的扣除非经常性损益的净利润 7,000,000 5,000,000 40.00
"""
        self.assertEqual(parsers.verify("业绩超预期","业绩快报",report)["yoyFloor"],66.67)
        self.assertIsNone(parsers.verify("业绩超预期","业绩快报",report.replace("66.67","166.67")))
        turnaround = ("预计实现扭亏为盈。归母净利润：5,000—5,500万元，上年同期亏损6,000万元。"
                      "扣非归母净利润：1,000万元。")
        self.assertTrue(parsers.verify("业绩超预期","业绩预告",turnaround)["turnaround"])
        self.assertIsNone(parsers.verify("业绩超预期","业绩预告",turnaround.replace("5,000","4,999",1)))

    def test_first_forecast_pdf_with_wrapped_labels_and_units_in_table_header(self):
        preview = """2025 年度业绩预告
单位：万元
项 目 本报告期 上年同期
归属于上市公司
股东的净利润
40,000 ～ 50,000
23,420.75比上年同
期增长
70.79% ～ 113.49%
扣除非经常性损
益后的净利润
35,000 ～ 45,000
49,232.41比上年同
期下降
28.91% ～ 8.60%
二、与会计师事务所沟通情况
归属于上市公司股东的净利润受到影响，涉及成本约 5,000 万元。
"""
        proof = parsers.verify("业绩超预期", "年度业绩预告", preview)
        self.assertEqual((proof["profitFloor"],proof["adjustedProfitFloor"],proof["yoyFloor"]),
                         (400_000_000,350_000_000,70.79))
        self.assertIsNone(parsers.verify("业绩超预期", "年度业绩预告", preview.replace("35,000 ～ 45,000","-45,000 ～ -35,000")))

    def test_capital_events_need_completion_and_minimum_size(self):
        self.assertIsNone(parsers.announcement_kind("控股股东增持股份公告"))
        kind = parsers.announcement_kind("实际控制人增持股份公告")
        self.assertIsNone(parsers.verify(kind, "股东增持公告", "拟增持金额5000万元。"))
        self.assertIsNotNone(parsers.verify(kind, "股东增持公告", "控股股东已实施，实际增持金额5000万元。"))
        repurchase = parsers.announcement_kind("关于回购股份并注销的公告")
        self.assertIsNone(parsers.verify(repurchase, "回购注销", "实施完成，回购金额9000万元。"))
        merger = parsers.announcement_kind("关于控股股东控制权变更的公告")
        self.assertIsNone(parsers.verify(merger, "控制权变更","已达成框架意向，尚需完成过户。"))
        self.assertIsNotNone(parsers.verify(merger, "控制权变更","过户登记已办理完成，实际控制人正式变更。"))

    def test_history_uses_recent_valid_samples_preclose_and_suspensions(self):
        dates = [str(number) for number in range(20)]
        typical = {date:{"tradestatus":"1","isST":"0","amount":"180000000","close":"10","preclose":"10"} for date in dates}
        typical.update({"15":{"tradestatus":"0"}, "18":{**typical["18"],"close":"11"},
                        "19":{**typical["19"],"close":"10.6"}})
        inputs = f.historical_inputs(typical, dates)
        self.assertEqual((inputs["amountSamples"],inputs["typical"]), (19,180_000_000))
        self.assertAlmostEqual(inputs["runup"], 16.6)
        self.assertIsNone(f.historical_inputs({**typical,"19":{**typical["19"],"isST":"1"}}, dates))
        self.assertIsNone(f.historical_inputs({key:typical[key] for key in dates[9:]}, dates))
        self.assertIsNone(f.historical_inputs({key:item for key,item in typical.items() if key!="15"}, dates)["runup"])

    def test_mapping_uses_exact_archived_topics_and_keeps_only_structural_cores(self):
        strong, peripheral = "sz000158", "sh600001"
        session = {"observationQuotes": {SYMBOL:{"name":"A","amount":200_000_000},
                                          strong:{"name":"B","amount":5_000_000_000},
                                          peripheral:{"name":"边缘票","amount":40_000_000}},
                   "membership":[{"name":"液冷概念","symbols":[SYMBOL,strong,peripheral],"full":True},
                                 {"name":"液冷服务器","symbols":[strong,peripheral],"full":True}]}
        item = {"topics":["液冷"],"stocks":{SYMBOL:"A"}}
        group = f.theme_targets(item,session,{SYMBOL},set(),set())[0]
        self.assertEqual(group[2],"液冷概念")
        self.assertEqual(group[3],{SYMBOL:("A",True),strong:("B",False)})
        self.assertEqual(f.theme_targets(item,session,set(),{SYMBOL},set()),[])
        self.assertEqual(f.theme_targets({**item,"topics":["不存在"]},session,{SYMBOL},set(),set()),[])

    def test_theme_synonyms_match_both_sides_of_parentheses_without_fuzzy_text(self):
        symbols = [SYMBOL,"sh600001"]
        members = {symbol:{"name":symbol,"amount":200_000_000} for symbol in symbols}
        archived = {"observationQuotes":members,"membership":[
            {"name":"光模块（ＣＰＯ）","symbols":symbols,"full":True},
            {"name":"东数西算(算力)","symbols":symbols,"full":True}]}
        for alias, board in (("cpo","光模块（ＣＰＯ）"),("光模块","光模块（ＣＰＯ）"),("共封装光学","光模块（ＣＰＯ）"),
                             ("算力","东数西算(算力)"),("人工智能算力","东数西算(算力)")):
            self.assertEqual(f.theme_targets({"topics":[alias],"stocks":{}},archived,set(),set(),set())[0][2],board)
        self.assertEqual(f.theme_targets({"topics":["算力传言"],"stocks":{}},archived,set(),set(),set()),[])

    def test_limit60_uses_exact_exchange_ceilings_and_excludes_st_ipo_and_intraday_touches(self):
        dates = [(DAY-dt.timedelta(days=count)).isoformat() for count in range(65,0,-1)]
        bars = {key:{"tradestatus":"1","isST":"0","amount":"170000000","preclose":"10","close":"10","high":"10"}
                for key in dates}
        def prices(i, final, high, **extra):
            bars[dates[i]].update(close=final, high=high, **extra)
        prices(1,"12","12")   # IPO padding
        prices(5,"12","12")
        prices(6,"12","12",isST="1")
        prices(7,"11.99","12")
        prices(8,"12","12.01")   # possible no-limits session or anomalous quote
        prices(9,"11","12",tradestatus="0")
        prices(10,"12","12")
        result = f.historical_inputs(bars, dates, "sh688543")
        self.assertEqual((result["limitUps60"],result["limitSamples"],result["typical"]),(2,57,170_000_000))
        self.assertEqual(f.historical_inputs(bars, dates, SYMBOL)["limitUps60"],0)
        self.assertIsNone(f.core_quality({"typical":49_000_000,"limitUps60":15}))
        self.assertEqual(f.core_quality({"typical":80_000_000,"limitUps60":1}),"涨停前排")
        self.assertEqual(f.core_quality({"typical":150_000_000,"limitUps60":0}),"容量中军")

    def test_fresh_positive_commodity_mapping_never_expands_broad_market_indexes(self):
        start, stop = at(15,0,day=PRIOR), at(9,20)
        general = {"name":"测试报价","change":3.,"stamp":at(8,50).isoformat()}
        inputs = [{**general,"code":"fuCL","delayed":True}, {**general,"code":"hf_XAU","stale":True},
                  {**general,"code":"usIXIC"}, {**general,"code":"hf_CAD","change":-4},
                  {**general,"code":"hf_XAU","stamp":at(14,59,day=PRIOR).isoformat()}]
        events = f.overseas_events(inputs,start,stop,at(9,5))
        self.assertEqual(len(events),1)
        self.assertIn("石油和天然气开采业",events[0]["topics"])
        self.assertNotIn("炼油",events[0]["topics"])
        self.assertIn("延时",events[0]["proof"]["note"])
        self.assertEqual(f.overseas_events(inputs,start,stop,stop),[])

    def test_decision_transitions_and_auction_plan_keep_doubt_after_passing(self):
        observe = stock(core="容量中军")
        doubt = stock(runupRisk=True,core="容量中军")
        media = {**observe,"events":[event(source="cls")]}
        self.assertEqual(f.decision(observe)["state"],"observe")
        self.assertEqual(f.decision(media)["state"],"doubt")
        self.assertEqual(f.decision(doubt,auction={"status":"passed"})["state"],"doubt")
        self.assertEqual(f.decision(observe,auction={"status":"watch","label":"竞价未达标"})["state"],"doubt")
        sealed = f.decision(observe,auction={"status":"sealed"})
        self.assertEqual((sealed["state"],sealed["mode"]),("observe","风向标观察"))
        self.assertEqual(f.decision(observe,auction={"status":"no-match","label":"无成交"})["state"],"abandon")
        self.assertEqual(f.decision(observe,risk=True,auction={"status":"passed"})["state"],"abandon")
        self.assertEqual((f.auction_plan(SYMBOL,180_000_000)["gapMax"],f.auction_plan(SYMBOL,180_000_000)["effectiveCash"]),(7,15_000_000))
        self.assertEqual((f.auction_plan("sh688543",300_000_000)["gapMax"],f.auction_plan("sh688543",300_000_000)["effectiveCash"]),(12,24_000_000))


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "market.sqlite3"
        self.db = connect_sqlite(self.path)
        self.addCleanup(self.db.close)
        initialize(self.db)
        landscape = patch.object(c, "start_us_landscape")
        landscape.start().return_value.report.return_value = {"state": "error", "count": 0}
        self.addCleanup(landscape.stop)
        for name, value in (("regulator_events",{"state":"ok","rows":[]}),("overnight_sectors",{"state":"ok","rows":[]}),
                            ("research_notices",[])):
            started = patch.object(c,name,return_value=value)
            started.start()
            self.addCleanup(started.stop)

    def prepare(self, rows, *, phase="0915", stamp=None, status="ok"):
        with self.db:
            store.write_scan(self.db, TARGET, phase, "system", {"state":status,"rows":rows}, stamp or at(9,18))

    def test_regulator_and_two_company_filings_group_and_denied_ticker_stays_risk(self):
        original = "中国特种化工集团有限公司（以下简称中国特化集团）的工商登记手续已完成，" \
                   "相关股份管理职责托管予中国特化集团负责，后续划转尚需履行法定程序"
        group = "中国特种化工集团有限公司"
        notice = research.review_notice("关于公司实际控制人拟发生变更的进展公告", original)
        self.assertEqual((notice["status"],notice["subject"]),("pending",group))
        direct = (( "sz002226","江南化工"),("sz002246","北化股份"))
        denied_symbol = "sh603030"
        stock_data = {"date": PRIOR.isoformat(), "marketQuotes": {symbol:{"name":name} for symbol,name in
                      (*direct, (denied_symbol,"全筑股份"))}}
        before=at(8,55)
        with self.db:
            store.store_event(self.db,{**event("party"),"source":"sasac","url":"https://www.sasac.gov.cn/event",
                "title":"关于组建"+group+"的公告","stocks":{},"review":{"kind":"央企组建","status":"verified","subject":group}})
            for symbol,name in direct:
                item={**event(symbol,symbol),"title":"关于公司实际控制人拟发生变更的进展公告",
                      "stocks":{symbol:name},"review":notice}
                item.pop("proof")
                store.store_event(self.db,item)
            risk={**event("denial",denied_symbol),"title":"关于股票停牌核查的公告","stocks":{denied_symbol:"全筑股份"},
                  "review":research.review_notice("关于股票停牌核查的公告","子公司不涉及光刻机业务，截至目前尚未开展业务")}
            risk.pop("proof")
            store.store_event(self.db,risk)
            store.write_scan(self.db,TARGET,"0850","ifind",{"state":"ok","rows":[
                {"title":"全筑股份：核查工作完成，明日复牌","url":"https://example.com/news","seen":at(8,54).isoformat()},
                {"title":"江南化工：拟重大重组","url":"https://example.com/future","seen":at(9,22).isoformat()}]},before)
        cards=research.research_cards(self.db,TARGET,at(15,0,day=PRIOR),before,at(9,20),stock_data,set())
        self.assertEqual(len(cards),2)
        self.assertEqual({row["symbol"] for row in cards[0]["targets"]},{symbol for symbol,_ in direct})
        self.assertEqual(len(cards[0]["evidence"]),3)
        self.assertEqual(cards[1]["status"],"risk")
        self.assertEqual(cards[1]["denyTopics"],["光刻机"])
        self.assertEqual(len(cards[1]["evidence"]),2)
        self.assertFalse(any(item.get("published") for item in cards[1]["evidence"] if item["source"]=="ifind"))

    def test_overnight_mapping_requires_both_relative_move_and_issuer_release(self):
        us={"rows":[{"symbol":"SMH","stale":False,"relative":2.2,"change":1.1,"previous":"2026-12-01",
                     "closeAt":at(5,0).isoformat()}],"releases":[]}
        self.assertFalse(list(research.us_events(us,at(9,20))))
        us["releases"]=[{**event("ir"),"source":"us-ir","published":at(1,0).isoformat(),
                         "seen":at(8,45).isoformat(),"topics":["光模块"],"stocks":{}}]
        release,=research.us_events(us,at(9,20))
        self.assertEqual(release["proof"]["kind"],"隔夜公告与板块共振")
        self.assertEqual(release["topics"],["光模块"])
        us["rows"][0]["stale"]=True
        self.assertFalse(list(research.us_events(us,at(9,20))))

    def test_first_seen_is_not_replaced_by_later_source_batch(self):
        original = event()
        second = {**original, "seen":at(9,35).isoformat(),"title":"更正"}
        with self.db:
            store.store_event(self.db, original)
            store.store_event(self.db, second)
        stored = store.cached_event(self.db, original)
        self.assertEqual(stored["seen"], original["seen"])
        self.assertEqual(stored["title"], "更正")

    def test_lock_is_bounded_idempotent_ignores_late_events_and_preserves_original_pool(self):
        originals = [{"symbol":f"sh{600000+i}","code":str(600000+i),"tags":[]} for i in range(40)]
        with self.db:
            self.db.execute("INSERT INTO observation_pool VALUES (?,?,?)",
                            (PRIOR.isoformat(),TARGET,json.dumps({"stocks":originals,"sectors":[],"issues":[]})))
            manual = {"symbol":"sh600095","code":"600095","tags":[{"role":"手动自选"}]}
            self.db.execute("INSERT INTO watch_adjustment VALUES (?,?,?,?)",(TARGET,"sh600095","add",json.dumps(manual)))
        rows = [stock(), stock("sh600095"), stock("sh600061",events=[{**event(symbol="sh600061"),"seen":at(9,20).isoformat()}])]
        rows += [stock(f"sh{600070+i}",str(10+i)) for i in range(8)]
        self.prepare(rows)
        before = read_pool(self.db,set(),target=TARGET)
        with closing(connect_sqlite(self.path)) as second:
            self.assertIsNone(session.lock_pool(second, DAY, at(9,19,59), set()))
            self.assertEqual(session.lock_pool(second, DAY, at(9,20), set())["state"],"locked")
            self.assertEqual(session.lock_pool(second, DAY, at(9,21), set())["state"],"locked")
        result = results.report(self.db,TARGET,set())
        self.assertEqual(len(result["rows"]),6)
        self.assertEqual(result["metrics"]["new"],4)
        self.assertNotIn("sh600061",{item["symbol"] for item in result["rows"]})
        self.assertEqual(before,read_pool(self.db,set(),target=TARGET))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM sprite_alert_jobs").fetchone()[0], 0)

    def test_late_lock_recovers_only_earlier_draft_and_records_auction_gap(self):
        early = stock()
        unseen = stock("sh600093",events=[{**event(symbol="sh600093"),"seen":at(9,20).isoformat()}])
        embargoed = stock("sh600094",events=[{**event(symbol="sh600094"),"published":at(9,21).isoformat()}])
        self.prepare([early,unseen,embargoed],phase="evening",stamp=at(21,30,day=PRIOR))
        self.prepare([stock("sh600092")],stamp=at(9,20))
        with self.db:
            store.write_scan(self.db,TARGET,"lock","system",{"state":"missed","originalCount":40},at(9,27))
        locked = session.lock_pool(self.db,DAY,at(10,30),set())
        self.assertEqual(locked["state"],"locked")
        self.assertTrue(locked["recovered"])
        self.assertEqual(session.lock_pool(self.db,DAY,at(22,0),set()),locked)
        self.assertEqual([item["symbol"] for item in store.candidates(self.db,TARGET)],[SYMBOL])
        report = results.report(self.db,TARGET,set())
        self.assertEqual(report["auctionState"],"missed")
        self.assertEqual(report["metrics"]["missing"],1)
        self.assertIsNone(report["metrics"]["new"])

    def test_detail_lookup_and_merges_new_chart_with_archived_announcements(self):
        self.assertIsNone(results.detail_candidate(self.db,TARGET,SYMBOL))
        self.prepare([stock()])
        self.assertEqual(results.detail_candidate(self.db,TARGET,SYMBOL)["symbol"],SYMBOL)
        session.lock_pool(self.db,DAY,at(9,20),set())
        row = results.detail_candidate(self.db,TARGET,SYMBOL)
        notice = {"title":"已有","url":"https://static.cninfo.com.cn/notice.pdf","date":TARGET}
        daily = [["2026-12-02",10,11,9,10.5,100000]]
        merged = merge_catalyst_detail({"announcements":[notice]}, {"day":daily,"intraday":[["0930",10,10,3]]}, row)
        self.assertEqual(merged["announcements"],[notice])
        self.assertEqual(merged["day"],daily)
        self.assertEqual(merged["intraday"][0][0],"0930")
        self.assertEqual(merge_catalyst_detail({}, {}, row)["announcements"][0]["source"],"巨潮资讯")

    def test_report_distinguishes_unscanned_successful_empty_and_partial(self):
        self.assertIsNone(results.report(self.db,TARGET,set())["collection"])
        self.prepare([],phase="0850",stamp=at(8,52))
        report = results.report(self.db,TARGET,set())
        self.assertEqual(report["collection"], {"phase":"0850","state":"ok","stamp":at(8,52).isoformat()})
        self.assertFalse(report["rows"])
        for phase, status, stamp in (("0905","partial",at(9,6)), ("0915","error",at(9,16))):
            with self.db:
                store.write_scan(self.db,TARGET,phase,"system",{"state":status},stamp)
            self.assertEqual(results.report(self.db,TARGET,set())["collection"]["state"],status)

    def test_late_lock_before_open_still_schedules_auction(self):
        self.prepare([stock()],phase="0850",stamp=at(8,52))
        self.assertEqual(session.lock_pool(self.db,DAY,at(9,27),set())["state"],"locked")
        self.assertIn(("auction","auction",12),list(schedule.scheduled(self.db,at(9,27))))
        self.assertIsNone(results.report(self.db,TARGET,set())["auctionState"])

    def test_pdf_priority_and_budget_and_old_earnings_rejection(self):
        low = [{**event(str(i+10)),"title":"中标公告","url":f"https://static.cninfo.com.cn/{i}.pdf"}
                for i in range(40)]
        forecast = {**event("1"),"title":"业绩快报","url":"https://static.cninfo.com.cn/earnings.pdf"}
        deal = {**event("2"),"title":"控制权变更公告","url":"https://static.cninfo.com.cn/control.pdf"}
        hard = {**event("3"),"title":"重大合同公告","url":"https://static.cninfo.com.cn/hard.pdf"}
        prior = {**forecast,"checked":True}
        prior.pop("proof")
        with self.db:
            store.store_event(self.db,prior)
        for item in low+[forecast,deal,hard]:
            item.pop("proof")
        with patch.object(c,"clock",return_value=at(9,5)), patch.object(c,"Feed") as cls, \
                patch.object(c,"pdf_text",return_value="示例正文") as fetch:
            c.prepare_events(self.db,low+[hard,forecast,deal],at(15,0,day=PRIOR),at(9,20))
        self.assertEqual(cls.call_args.kwargs["deadline"],40)
        calls = [call.args[1] for call in fetch.call_args_list]
        self.assertEqual(calls[:3],[deal["url"],forecast["url"],hard["url"]])
        self.assertEqual(len(calls),28)
        self.assertEqual(store.cached_event(self.db,forecast)["proofVersion"],c.PROOF_VERSION)

    def test_nontrading_day_has_no_pool_or_automation(self):
        with self.db:
            store.write_scan(self.db, TARGET,"0915","system",{"state":"closed"},at(9,15))
        self.assertIsNone(session.lock_pool(self.db,DAY,at(9,20),set()))
        self.assertNotIn(("scan","0915",150),list(schedule.scheduled(self.db,at(9,17))))
        self.assertIsNone(results.report(self.db,TARGET,set())["lock"])

    def test_auction_rejects_stale_quotes_and_uses_amount_and_auction_open(self):
        self.assertEqual(session.auction_result(stock(),quote(),DAY)["status"],"passed")
        self.assertEqual(session.auction_result(stock(),quote(amount=D(14_999_999)),DAY)["status"],"watch")
        self.assertEqual(session.auction_result(stock(typical=500_000_000),quote(),DAY)["status"],"watch")
        self.assertEqual(session.auction_result(stock(),quote(close=D(10),open=D(10),amount=D(200)),DAY)["status"],"rejected")
        self.assertEqual(session.auction_result(stock(),quote(name="ST示例"),DAY)["status"],"risk")
        self.assertEqual(session.auction_result(stock(),quote(open=D(0)),DAY)["status"],"passed")
        no_match = session.auction_result(stock(),quote(open=D(0),amount=D(0)),DAY)
        self.assertEqual(no_match["status"],"no-match")
        self.assertFalse(results.usable(stock(auction=no_match)))
        for invalid in (quote(stamp="20261203092459"),quote(stamp="20261203093000"),
                        quote(stamp="20261202092510"),quote(open=D("10.39"))):
            self.assertIsNone(session.auction_result(stock(),invalid,DAY))

    def test_market_depth_distinguishes_locked_and_unverified_limit_quotes(self):
        limit = quote(close=D(11),open=D(11),bid=D(11),bidLots=D(150000),ask=D(0),askLots=D(0))
        self.assertEqual(session.auction_result(stock(),limit,DAY)["status"],"sealed")
        self.assertEqual(session.auction_result(stock(),{**limit,"ask":None},DAY)["status"],"at-limit")
        fields = ["0"]*50
        fields[2],fields[19],fields[20],fields[30] = "600000","10.41","720","20261203092510"
        row = dict(quote_records(('v_sh600000="'+'~'.join(fields)+'";').encode()))[SYMBOL]
        self.assertEqual((row["ask"],row["askLots"]),(D("10.41"),D(720)))

    def test_star_auction_seal_counts_hundred_shares_per_bid_lot(self):
        item = stock("sh688787")
        locked = quote(previous=D(100), close=D(120), open=D(120), upper=D(120),
                       bid=D(120), ask=D(0), askLots=D(0))
        for lots, expected in ((1250, "sealed"), (1249, "at-limit")):
            with self.subTest(lots=lots):
                result = session.auction_result(item, {**locked, "bidLots": D(lots)}, DAY)
                self.assertEqual(result["status"], expected)

    def test_rate_limit_cooldown_survives_restart_and_stops_auction_retries(self):
        self.prepare([stock()])
        session.lock_pool(self.db,DAY,at(9,20),set())
        with patch.object(sources,"clock",return_value=at(9,25,20)):
            error=sources.Restricted("HTTP 429","1800")
        with patch.object(session,"clock",return_value=at(9,25,20)), patch.object(session,"auction_quotes",side_effect=error) as feed:
            session.auction(self.db,DAY)
            session.auction(self.db,DAY)
        self.assertEqual(feed.call_count,1)
        with closing(connect_sqlite(self.path)) as reader:
            self.assertEqual(store.paused_until(reader,"auction",at(9,25,40)),at(9,55,20).isoformat())
            self.assertNotIn(("auction","auction",12),list(schedule.scheduled(reader,at(9,25,40))))

    def test_auction_retry_saved_before_open_and_risk_scans_never_add_symbols(self):
        self.prepare([stock(),stock("sh600001")])
        session.lock_pool(self.db,DAY,at(9,20),set())
        with patch.object(session,"clock",side_effect=[at(9,29,57),at(9,29,57),at(9,30)]), patch.object(session,"auction_quotes",return_value={SYMBOL:quote()}):
            session.auction(self.db,DAY)
        self.assertFalse(any(item.get("auction") for item in store.candidates(self.db,TARGET)))
        with patch.object(session,"clock",return_value=at(9,25,18)), patch.object(session,"auction_quotes",
                side_effect=[{SYMBOL:quote()},{"sh600001":quote()}]) as feed:
            session.auction(self.db,DAY)
            session.auction(self.db,DAY)
        self.assertEqual(feed.call_args.args[0],["sh600001"])
        disclosure = {**event(), "title":"关于取消中标的公告"}
        other = {**event("2", "sh600009"), "title":"关于签订重大合同的公告"}
        with patch.object(session,"cninfo",return_value=([disclosure,other],{"state":"ok","count":2})):
            session.monitor_risks(self.db,DAY,"risk1000")
        rows = {item["symbol"]:item for item in store.candidates(self.db,TARGET)}
        self.assertEqual(len(rows),2)
        self.assertEqual(rows[SYMBOL]["risk"]["title"], disclosure["title"])
        self.assertEqual(rows[SYMBOL]["auction"]["status"],"passed")
        self.assertIsNone(rows["sh600001"].get("risk"))

    def test_partial_source_scan_still_yields_real_event_and_settles_next_session(self):
        next_day = DAY + dt.timedelta(days=1)
        dates = [(DAY-dt.timedelta(days=count)).isoformat() for count in range(20,0,-1)] + [TARGET,next_day.isoformat()]
        bars = {key:{"tradestatus":"1","isST":"0","amount":"200000000","preclose":"10","close":"10"} for key in dates[:-2]}
        raw = event()
        raw.pop("proof")
        cninfo = Mock(return_value=([raw],{"state":"ok","count":1}))
        bs = Mock()
        with patch.object(c,"clock",return_value=at(9,15)), patch.object(c,"bao_connection",return_value=bs), \
                patch.object(c,"calendar",return_value=dates), patch.object(c,"cninfo",cninfo), \
                patch.object(c,"cls_electric",side_effect=c.SourceError("超时")), \
                patch.object(c,"overseas",return_value={"state":"ok","rows":[],"count":5}), \
                patch.object(c,"popularity",return_value={"state":"error","count":0}), \
                patch.object(c,"pdf_text",return_value="合同金额：人民币5亿元。"), \
                patch.object(selection,"day_history",return_value=bars):
            c.scan(self.db, DAY, "0915", set())
        self.assertEqual(cninfo.call_args.args,(PRIOR,DAY))
        self.assertEqual(store.state(self.db,TARGET,"0915")["state"],"partial")
        self.assertEqual(store.state(self.db,TARGET,"0915","cls")["state"],"error")
        item = results.report(self.db,TARGET,set())["rows"][0]
        self.assertTrue(item["preview"])
        self.assertEqual(item["events"][0]["proof"]["yuan"],500_000_000)
        session.lock_pool(self.db, DAY, at(9,20), set())
        with patch.object(session,"clock",return_value=at(9,25,20)), patch.object(session,"auction_quotes",return_value={SYMBOL:quote()}):
            session.auction(self.db,DAY)
        final = {TARGET:{"tradestatus":"1","close":"10.8"}, next_day.isoformat():{"tradestatus":"1","high":"11.6","preclose":"10.8"}}
        with patch.object(results,"clock",return_value=at(17,50,day=next_day)), patch.object(results,"bao_connection",return_value=bs), \
                patch.object(results,"calendar",return_value=dates), patch.object(results,"day_history",return_value=final), \
                patch.object(results,"auction_quotes",return_value={}):
            results.settle(self.db,next_day,"settle1745")
        report = results.report(self.db,TARGET,set())
        self.assertAlmostEqual(report["metrics"]["close"],(10.8/10.4-1)*100)
        self.assertAlmostEqual(report["metrics"]["nextHigh"],(11.6/10.4-1)*100)

    def test_next_scan_lists_evening_for_tomorrow_then_premarket_supplement(self):
        tomorrow = DAY + dt.timedelta(days=1)
        self.assertEqual(schedule.next_scan(at(18,30),tomorrow),
                         {"phase":"evening","at":at(21,30).isoformat(),"day":tomorrow.isoformat()})
        self.assertEqual(schedule.next_scan(at(21,30),tomorrow),
                         {"phase":"0850","at":at(8,50,day=tomorrow).isoformat(),"day":tomorrow.isoformat()})
        self.assertEqual(schedule.next_scan(at(8,52),tomorrow)["phase"],"0905")

    def test_manual_target_uses_verified_holidays_and_exact_session_boundaries(self):
        friday = DAY + dt.timedelta(days=1)
        monday = DAY + dt.timedelta(days=4)
        dates = [TARGET, monday.isoformat()]
        self.assertEqual(session.manual_target(at(9,19,59),dates),TARGET)
        self.assertIsNone(session.manual_target(at(9,20),dates))
        self.assertIsNone(session.manual_target(at(15,14,59),dates))
        self.assertEqual(session.manual_target(at(15,15),dates),monday.isoformat())
        self.assertEqual(session.manual_target(at(10,0,day=friday),dates),monday.isoformat())
        self.assertEqual(session.manual_target(at(10,0,day=friday+dt.timedelta(days=1)),dates),monday.isoformat())
        with self.db:
            self.db.execute("INSERT INTO observation_pool VALUES (?,?,?)",(TARGET,monday.isoformat(),"{}"))
        self.assertFalse(manual.availability(self.db,at(9,20))["allowed"])
        self.assertTrue(manual.availability(self.db,at(15,15))["allowed"])
        self.assertTrue(manual.availability(self.db,at(10,0,day=friday))["allowed"])

    def test_manual_request_single_job_and_cooldown_shared_across_connections(self):
        now = at(15,15)
        with database_lock(self.path,"catalyst-scan"):
            self.assertEqual(manual.start(self.db,self.path,now)[1],409)
        with patch.object(manual,"Thread") as thread:
            first, code = manual.start(self.db,self.path,now)
            self.assertEqual(code,202)
            with closing(connect_sqlite(self.path)) as second:
                joined, code = manual.start(second,self.path,now)
                self.assertEqual(code,202)
                self.assertEqual(joined["startedAt"],first["startedAt"])
            thread.assert_called_once()
            worker = thread.call_args.kwargs
        summary = {"state":"ok","targetDay":"2026-12-04","count":1}
        child = Mock(stdout="login success\n"+store.MANUAL_RESULT+json.dumps(summary)+"\n")
        with patch.object(manual.subprocess,"run",return_value=child) as run, patch.object(manual,"clock",return_value=at(15,16)):
            worker["target"](*worker["args"])
        self.assertEqual(run.call_args.args[0][-2:],["--phase","manual"])
        self.assertEqual(manual.status(self.db,self.path,at(15,16))["targetDay"],"2026-12-04")
        self.assertEqual(manual.start(self.db,self.path,at(15,16,44))[1],429)

    def test_manual_scan_saves_future_draft_without_skipping_scheduled_evening(self):
        friday = DAY + dt.timedelta(days=1)
        dates = [(DAY-dt.timedelta(days=count)).isoformat() for count in range(20,0,-1)] + [TARGET,friday.isoformat()]
        with patch.object(c,"bao_connection"), patch.object(c,"calendar",return_value=dates), \
                patch.object(c,"clock",return_value=at(15,15)), \
                patch.object(c,"cninfo",return_value=([],{"state":"ok","count":12})) as cninfo, \
                patch.object(c,"cls_electric",return_value=([],{"state":"ok","count":3})), \
                patch.object(c,"select",return_value=([stock()],False,[],[])):
            output = c.scan(self.db,DAY,"manual",set())
        self.assertEqual(cninfo.call_args.args,(DAY,friday))
        self.assertEqual(output,{"state":"ok","targetDay":friday.isoformat(),"count":1,"pendingPdf":0})
        self.assertTrue(results.report(self.db,friday.isoformat(),set())["rows"][0]["preview"])
        self.assertIsNone(store.state(self.db,TARGET,"evening_done"))
        self.assertFalse(store.candidates(self.db,TARGET))
        self.assertIn(("scan","evening",150),list(schedule.scheduled(self.db,at(21,30))))

    def test_optional_landscape_is_recorded_only_after_domestic_draft_commit(self):
        dates = [(DAY-dt.timedelta(days=count)).isoformat() for count in range(20,0,-1)] + [TARGET]
        def after_commit(db,key,phase,scan,cutoff):
            self.assertFalse(db.in_transaction)
            self.assertEqual(store.state(db,key,phase)["rows"], [stock()])
        with patch.object(c,"bao_connection"), patch.object(c,"calendar",return_value=dates), \
                patch.object(c,"clock",return_value=at(9,19,59)), \
                patch.object(c,"cninfo",return_value=([],{"state":"ok"})), \
                patch.object(c,"cls_electric",return_value=([],{"state":"ok"})), \
                patch.object(c,"overseas",return_value={"state":"ok","rows":[]}), \
                patch.object(c,"select",return_value=([stock()],False,[],[])), \
                patch.object(c,"record_landscape",side_effect=after_commit) as optional:
            c.scan(self.db,DAY,"0915",set())
        optional.assert_called_once()

    def test_manual_intraday_and_overrun_preserve_earlier_draft(self):
        dates = [(DAY-dt.timedelta(days=count)).isoformat() for count in range(20,0,-1)] + [TARGET]
        self.prepare([stock()],phase="manual",stamp=at(8,54))
        with patch.object(c,"bao_connection"), patch.object(c,"calendar",return_value=dates), \
                patch.object(c,"clock",return_value=at(9,20)), patch.object(c,"cninfo") as cninfo:
            output = c.scan(self.db,DAY,"manual",set())
            self.assertEqual(output["state"],"blocked")
            cninfo.assert_not_called()
        with patch.object(c,"bao_connection"), patch.object(c,"calendar",return_value=dates), \
                patch.object(c,"clock",side_effect=[at(9,19,55)]*4+[at(9,20)]*4), \
                patch.object(c,"cninfo",return_value=([],{"state":"ok"})), \
                patch.object(c,"cls_electric",return_value=([],{"state":"ok"})), \
                patch.object(c,"overseas",return_value={"state":"ok","rows":[]}), \
                patch.object(c,"select",return_value=([],False,[],[])):
            output = c.scan(self.db,DAY,"manual",set())
        self.assertEqual(output["state"],"late")
        self.assertEqual(store.last_draft(self.db,DAY,before=at(9,20))["rows"],[stock()])

    def test_schedule_never_reopens_locked_pool_and_runs_limited_risk_windows(self):
        self.prepare([stock()])
        self.assertEqual(list(schedule.scheduled(self.db,at(8,50))),[("scan","0850",150)])
        session.lock_pool(self.db,DAY,at(9,20),set())
        self.assertIn(("auction","auction",12),list(schedule.scheduled(self.db,at(9,25,11))))
        self.assertEqual(list(schedule.scheduled(self.db,at(10,5))),[("risk","risk1000",50)])
        self.assertEqual(list(schedule.scheduled(self.db,at(10,15))),[])
        self.assertEqual(list(schedule.scheduled(self.db,at(20,40))),[("settle","settle2030",140)])
        self.assertEqual(list(schedule.scheduled(self.db,at(21,40))),[("settle","settle2030",140),("scan","evening",150)])

    def test_daily_funnel_caps_themes_keeps_direct_events_and_ignores_hot_rank_for_admission(self):
        dates = [(DAY-dt.timedelta(days=count)).isoformat() for count in range(65,0,-1)]
        quotes, groups, events, cache = {}, [], [], {}
        for i in range(5):
            topic = f"主题{i}"
            members = [f"sh{600010+i*10+j}" for j in range(3)]
            quotes.update({symbol:{"name":symbol,"amount":200_000_000} for symbol in members})
            groups.append({"name":topic+"概念","symbols":members,"full":True})
            for j,symbol in enumerate(members):
                cash = 40_000_000 if j==2 or i==4 and j==1 else 180_000_000
                cache[symbol] = {"typical":cash,"runup":3,"limitUps60":0,"limitSamples":60}
            events.append({**event(str(i+11),members[0],source="cls"),"topics":[topic],"red":True,
                           "proof":{"kind":"加红产业事件","theme":True,"note":"示例"}})
        hard = event("101")
        cache[SYMBOL] = {"typical":200_000_000,"runup":16,"limitUps60":1,"limitSamples":60}
        invalid = {**event("200","sh600099"),"checked":True}
        invalid.pop("proof")
        with self.db:
            self.db.execute("INSERT INTO session VALUES (?,?)",(PRIOR.isoformat(),json.dumps(
                           {"observationQuotes":quotes,"membership":groups,"stocks":[]})))
            for item in events + [hard,invalid]:
                store.store_event(self.db,item)
        hot = {"state":"ok","ranks":{SYMBOL:4,"sh600012":1},"name":"同花顺热股榜","stamp":at(9,5).isoformat()}
        def choose(hot):
            return c.select(self.db,None,dates,DAY,at(15,0,day=PRIOR),at(9,20),set(),cache,hot=hot)
        rows, _, themes, rejects = choose(hot)
        plain, *_ = choose(None)
        self.assertEqual([r["symbol"] for r in rows],[r["symbol"] for r in plain])
        self.assertEqual(len(themes),3)
        self.assertTrue(all(t["coreCount"]==2 for t in themes))
        self.assertTrue(all(row["typical"]>=50_000_000 for row in rows))
        self.assertIn("sh600099", {row["symbol"] for row in rejects})
        self.assertNotEqual(rejects[0]["symbol"],"sh600099")
        picked = next(r for r in rows if r["symbol"]==SYMBOL)
        self.assertEqual(picked["popularity"]["rank"],4)
        self.assertEqual(picked["preDecision"]["state"],"doubt")
        self.assertNotIn("sh600012",{r["symbol"] for r in rows})
        self.assertFalse(any("主题4" in theme["name"] for theme in themes))

    def test_rejection_and_candidate_are_shared_with_event_cards_and_preview_caps_at_eight(self):
        days = [(DAY-dt.timedelta(days=n)).isoformat() for n in range(65,0,-1)]
        names = {f"sh600{n:03d}":f"样本股份{n}" for n in range(50,71)}
        rejected_symbol = "sh600099"
        names[rejected_symbol] = "低流动性"
        quotes = {symbol:{"name":name,"floatCap":1e9,"amount":200e6} for symbol,name in names.items()}
        archive = {"date":PRIOR.isoformat(),"marketQuotes":quotes,"membership":[],"stocks":[]}
        base = {"typical":200e6,"runup":2,"limitUps60":1,"limitSamples":60,"bigDays60":1}
        cache = {symbol:base for symbol in names}
        cache[rejected_symbol] = {**base,"typical":42e6}
        with self.db:
            self.db.execute("INSERT INTO session VALUES (?,?)",(PRIOR.isoformat(),json.dumps(archive)))
            for i,(symbol,name) in enumerate(names.items()):
                original = {**event(str(i),symbol),"title":f"{name}重大合同公告","stocks":{symbol:name}}
                if i < 12:
                    original.pop("proof")
                    original.update(checked=True,rejectionReason=f"核验原因 {i}")
                store.store_event(self.db,original)
        observed = at(9,10)
        start, cutoff = at(15,0,day=PRIOR), at(9,20)
        items = research.collect_research_items(self.db,TARGET,start,observed,cutoff,archive,set())
        outcomes = {}
        rows, _, _, rejected = c.select(self.db,None,days,DAY,start,cutoff,set(),cache,
                                        research_items=items,outcomes=outcomes,observed_at=observed)
        self.assertEqual(len(rows),8)
        self.assertEqual(len(rejected),14)
        reason = next(row["reason"] for row in rejected if row["symbol"]==rejected_symbol)
        self.assertIn("4,200 万元",reason)
        self.assertLess([row["symbol"] for row in rejected].index(rejected_symbol),
                        [row["symbol"] for row in rejected].index("sh600050"))
        cards=research.research_cards(self.db,TARGET,start,observed,cutoff,archive,set(),items=items,outcomes=outcomes)
        with self.db:
            self.prepare(rows)
            store.write_scan(self.db,TARGET,"0915","system",{"state":"ok","rows":rows,"research":cards,"rejections":rejected},observed)
        preview=results.report(self.db,TARGET,set())
        self.assertEqual(len(preview["rows"]),8)
        card_rows = [row for card in preview["research"] for row in card["targets"]]
        self.assertEqual({row["symbol"] for row in card_rows if row["state"].startswith("已入候选池")},
                         {row["symbol"] for row in preview["rows"]})
        self.assertFalse(any(row["symbol"]==rejected_symbol for row in card_rows))
        self.assertTrue(any(row["symbol"]==rejected_symbol and row["reason"]==reason for row in preview["rejections"]))
        session.lock_pool(self.db,DAY,at(9,20),set())
        locked=results.report(self.db,TARGET,set())
        self.assertEqual(len(locked["rows"]),6)
        self.assertEqual(sum(row["state"]=="综合排序未入锁定前 6" for card in locked["research"] for row in card["targets"]),2)

    def test_iFinD_structured_timestamp_and_regulatory_link_retains_watch_guard(self):
        names = {"鼎芯科技":"sh600009","金龙鱼":"sz300999","剑桥科技":"sh603083"}
        article = {"资讯标题":"上交所向剑桥科技下发购买股权问询函","发布时间":"2026-12-02 21:51:13"}
        timeout_payload = {"structuredContent":{"code":1,"data":{"result":[article]}}}
        received = at(8,50)
        parsed=ifind.parse_news(timeout_payload,received)
        self.assertEqual((parsed[0]["published"],parsed[0]["precision"]),(at(21,51,13,day=PRIOR).isoformat(),"time"))
        with self.db:
            store.write_scan(self.db,TARGET,"0850","ifind",{"state":"ok","rows":[*parsed,
                {"title":"16亿元赔偿风险！金龙鱼去年一半利润或被吞","seen":received.isoformat()},
                {"title":"央行出手，8000亿元买断式回购操作来了","seen":received.isoformat()}]},received)
        linked=research.ifind_leads(self.db,TARGET,names)
        self.assertEqual({(tuple(e["stocks"]),e["review"]["kind"]) for e in linked},
                         {(("sh603083",),"监管问询"),(("sz300999",),"大额赔偿或诉讼")})

    def test_regulatory_news_does_not_put_a_counterparty_or_positive_duplicate_in_risk(self):
        subject, seller = "sh603083", "sh600105"
        exchange_title = "关于收到上交所对购买股权事项的问询函"
        letter = {**event("letter",subject),"stocks":{subject:"剑桥科技"},"title":exchange_title,
                  "review":research.review_notice(exchange_title)}
        medium = {**event("news",subject,source="cls"),"stocks":{subject:"剑桥科技",seller:"永鼎股份"},
                  "title":"上交所向剑桥科技下发问询函 涉收购永鼎股份所持股权"}
        positive = {**event("positive",subject,source="cls"),"stocks":{subject:"剑桥科技"},
                    "title":"剑桥科技：拟收购苏州鼎芯股权"}
        for item in (letter, medium, positive):
            item.pop("proof")
        sale = {**event("profit",seller),"stocks":{seller:"永鼎股份"},"title":"永鼎股份关于转让控股子公司股权的公告",
                "proof":{"kind":parsers.ASSET_SALE,"note":"原文披露预计利润影响"}}
        items=(letter,medium,positive,sale)
        self.assertEqual(research.risk_symbols(medium),{subject})
        cards=research.research_cards(self.db,TARGET,at(15,0,day=PRIOR),at(9,10),at(9,20),{},set(),items=items)
        risks=[card for card in cards if card["status"]=="risk"]
        self.assertEqual(len(risks),1)
        self.assertEqual({target["symbol"] for target in risks[0]["targets"]},{subject})
        self.assertEqual(len(risks[0]["evidence"]),3)
        self.assertEqual({r["symbol"] for card in cards if card["status"]!="risk" for r in card["targets"]},{seller})

    def test_cls_legal_risks_and_denials_do_not_turn_digests_into_sector_cards(self):
        gold, vendor = "sz300999", "sh600105"
        common = {"proof": None, "stocks": {}, "topics": ["存储芯片"], "red": True}
        lawsuit = {**event("oil", source="cls"), **common,
                   "title": "50亿棕榈油诈骗案二审宣判，金龙鱼去年一半利润或被吞"}
        denial = {**event("denial", source="cls"), **common,
                  "title": "永鼎股份回应：公司不涉及算力租赁业务"}
        digest = {**event("digest", source="cls"), **common, "title": "财联社12月3日早间新闻精选"}
        symbols = {"金龙鱼": gold, "永鼎股份": vendor}
        with patch.object(c, "Feed"):
            c.prepare_events(self.db, [lawsuit, denial, digest], at(15, 0, day=PRIOR), at(9, 20), issuer_catalog=symbols)
        rows = research.collect_research_items(self.db, TARGET, at(15, 0, day=PRIOR), at(9, 15), at(9, 20), {}, set())
        cards = research.research_cards(self.db, TARGET, at(15, 0, day=PRIOR), at(9, 15), at(9, 20), {}, set(),
                                        items=[*rows, digest])
        self.assertEqual({(card["status"], card["targets"][0]["symbol"]) for card in cards},
                         {("risk", gold), ("risk", vendor)})
        self.assertEqual(next(card["denyTopics"] for card in cards if card["kind"] == "题材澄清"), ["算力租赁"])
        self.assertIsNone(research.legal_risk_issuer(lawsuit["title"] + "，永鼎股份亦受损", symbols))
        self.assertIsNone(parsers.risk_kind("公司不存在任何重大诉讼、仲裁"))
        self.assertIsNotNone(research.cls_clarification("永鼎股份澄清市场传闻", ""))
        self.assertEqual(f.headline_topics(digest["title"] + "：存储芯片价格大涨"), [])

    def test_reorg_review_uses_clean_subject_or_original_title(self):
        title = "关于实际控制人变更进展的公告"
        sample = "将持有的中国北方化学研究院集团有限公司股权办理无偿划转"
        self.assertEqual(research.review_notice(title, sample)["subject"], "中国北方化学研究院集团有限公司")
        self.assertEqual(research.review_notice(title, "拟将相关国有股权无偿划转")["subject"], "")

    def test_secondary_rejected_notice_for_selected_stock_is_only_in_audit(self):
        main = {**event("main"), "title": "示例股票重大合同公告"}
        secondary = {**event("small"), "title": "示例股票小额中标公告"}
        rejected = {"symbol": SYMBOL, "event": secondary}
        outcomes = {"routes": {("cninfo", "main", SYMBOL): {"route": "candidate"},
                               ("cninfo", "small", SYMBOL): {"route": "rejection"}}}
        cards = research.research_cards(self.db, TARGET, at(15, 0, day=PRIOR), at(9, 15), at(9, 20), {}, set(),
                                        items=[main, secondary], outcomes=outcomes, rejections=[rejected])
        self.assertEqual([card["title"] for card in cards], [main["title"]])
        self.assertEqual(cards[0]["targets"][0]["evidenceStatus"], "candidate")

    def test_return_metrics_ignore_limit_and_missing_and_anchor_to_auction(self):
        a = stock(covered=False,auction={"status":"passed","price":10,"gap":2},dayClose=9.7,nextHigh=11)
        b = stock(covered=True,auction={"status":"sealed","price":11,"gap":10},dayClose=9,nextHigh=19)
        data = results.metrics([a,b,stock(covered=False)],True)
        self.assertEqual((data["new"],data["quoted"],data["sealed"],data["missing"],data["fadeN"]),(2,2,1,1,1))
        self.assertAlmostEqual(data["passRate"],.5)
        self.assertAlmostEqual(data["close"],-3)
        self.assertAlmostEqual(data["nextHigh"],10)


if __name__ == "__main__":
    unittest.main()
