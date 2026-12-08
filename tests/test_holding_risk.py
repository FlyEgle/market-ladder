import datetime as dt
import json
import sqlite3
import unittest
from unittest.mock import Mock, patch

from market_ladder.core.db import initialize
from decimal import Decimal
from market_ladder.feeds.live import tencent_point
from market_ladder.core.models import Snapshot
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.sprite.alerts import AlertWorker
from market_ladder.sprite.engine import Tape
from market_ladder.sprite.group_delivery import deliver_one
from market_ladder.sprite.resonance import SectorTape
from market_ladder.sprite.runner import load_pool
from market_ladder.sprite.store import queue_alerts
from market_ladder.review.rotation_history import store_closes


class HoldingRisk(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.day="2026-12-07"
        self.symbol="sh600004"

    def test_price_fields_store_with_optional_observation_snapshot(self):
        store_closes(self.db,self.day,{self.symbol:dict(close=11,previous=10,amount=9,upper=11)},
                     {self.symbol:dict(open=10.5,low=10)})
        self.assertEqual(self.db.execute("SELECT open,low,upper FROM market_daily_quotes").fetchone(),(10.5,10,11))

    def test_held_risk_name_uses_reported_limit_without_relaxing_regular_pool(self):
        q=dict(previous=Decimal("10"), upper=Decimal("10.50"), name="ST样本",stamp="20261207094000",
               amount=100000, lots=100, close=10,low=10,high=10)
        self.assertIsNone(tencent_point(self.symbol,q))
        self.assertEqual(tencent_point(self.symbol,q,risk_position=True).upper,10.5)

    def test_full_watch_pool_and_overlapping_position_across_dates(self):
        technical=[dict(symbol=f"sh600{i:03d}",code=f"600{i:03d}",name="技术股",tags=[]) for i in range(40)]
        self.db.execute("INSERT INTO observation_pool VALUES(?,?,?)",
                        ("2026-12-04",self.day,json.dumps({"stocks":technical,"sectors":[],"issues":[]})))
        for i in range(40,52):
            stock=dict(symbol=f"sh600{i:03d}",code=f"600{i:03d}",name="自选股",primaryRole="手动自选",tags=[])
            self.db.execute("INSERT INTO watch_adjustment VALUES(?,?,'add',?)",(self.day,stock["symbol"],json.dumps(stock)))
        for i in [4,60]:
            self.db.execute("INSERT INTO holdings VALUES(?,?,?,?,?,?,?)",
                            (f"sh600{i:03d}",f"600{i:03d}","持仓",10,8,"",self.day))
        stocks=load_pool(self.db,dt.date.fromisoformat(self.day))["stocks"]
        self.assertEqual(len(stocks),53)
        self.assertEqual(sum(s.get("holding") is True for s in stocks),2)
        self.assertEqual(sum(bool(s.get("holdingOnly")) for s in stocks),1)
        self.assertEqual(len(load_pool(self.db,dt.date(2026,12,8))["stocks"]),2)
        self.assertEqual(len(load_pool(self.db,dt.date(2026,12,7),with_holdings=False)["stocks"]),52)

    def test_opening_risk_no_baseline_cooldown_and_priority_group_delivery(self):
        t=dt.datetime(2026,12,7,9,30,12,tzinfo=SHANGHAI).timestamp()
        stock=dict(symbol=self.symbol,code=self.symbol[2:],name="样本",holding=True,stopLoss=10.8,holdingOnly=True)
        tape=Tape([stock],{})
        def quote(seconds,px,avg):
            return Snapshot(self.symbol,t+seconds,px,avg*1e6,1e6,11,"测试",10,11)
        tape.ingest(quote(0,11,10.8))
        _,events=tape.ingest(quote(3,10.7,10.8))
        self.assertEqual({e["kind"] for e in events},{"持仓破止损","持仓破均价","持仓炸板风险"})
        self.assertFalse(tape.ingest(quote(6,10.6,10.8))[1])
        self.assertTrue(tape.ingest(quote(303,10.6,10.8))[1])
        self.assertEqual(SectorTape([]).ingest(events[0]),[])
        queue_alerts(self.db,self.day,events,stamp=t+3)
        self.assertEqual(self.db.execute("SELECT priority FROM sprite_alert_jobs").fetchone(),(1,))
        worker=AlertWorker.__new__(AlertWorker)
        worker.day=self.day
        worker.stocks={self.symbol:stock}
        worker.channel=lambda:(None,"")
        worker.stage_cards(self.db,t+3.4)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM sprite_cards").fetchone(),(0,))
        worker.stage_cards(self.db,t+3.5)
        raw,=self.db.execute("SELECT payload FROM sprite_cards").fetchone()
        self.assertIn("⚠️ 持仓风控",json.loads(raw)["card"]["header"]["title"]["content"])
        self.db.execute("CREATE TABLE group_receipts(recipient,day,id,state,attempts,due,PRIMARY KEY(recipient,day,id))")
        with patch.object(AlertWorker,"post",return_value=("sent",0)) as post:
            settings=dict(webhook="https://open.feishu.cn/open-apis/bot/v2/hook/sample",secret="fixture",enabled_after=t)
            for _ in range(2):deliver_one(self.db,settings,Mock(),t+4)
            self.assertEqual(post.call_count,1)
