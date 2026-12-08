"""Delivery evidence stays private and ambiguous dispatches never replay."""
import hashlib
import json
import sqlite3
import unittest
from unittest.mock import Mock, patch

import requests

from market_ladder.core.db import initialize
from market_ladder.sprite.alerts import AlertWorker
from market_ladder.sprite.feishu import card
from market_ladder.sprite.group_delivery import send_card
from market_ladder.sprite.receipts import post_card


class CardReceipts(unittest.TestCase):
    day = "2026-12-07"
    url = "https://open.feishu.cn/open-apis/bot/v2/hook/local-example"
    now = 123456.0

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.db.execute("ATTACH ':memory:' AS receipts")
        self.db.execute("""CREATE TABLE receipts.group_receipts(recipient,day,id,state,attempts,due,
                            PRIMARY KEY(recipient,day,id))""")
        self.worker = AlertWorker.__new__(AlertWorker)
        self.worker.day = self.day
        self.worker.channel = lambda: (self.url, "test")
        self.key = hashlib.sha256(self.url.encode()).hexdigest()

    def stage(self):
        self.db.execute("INSERT INTO sprite_cards VALUES(?,?,?,?,?)",
                        (self.day,"stock",self.now,json.dumps(card("样本",["内容"])),"pending"))
        self.db.execute("INSERT INTO sprite_card_delivery(day,id,recipient,due) VALUES(?,?,?,?)",
                        (self.day,"stock",self.key,self.now))
        self.db.commit()

    @staticmethod
    def response(status, data):
        response = Mock(status_code=status, headers={"Retry-After":"15"})
        response.json.return_value = data
        return response

    def test_transport_distinguishes_refusal_throttle_and_unknown_without_private_text(self):
        for response, state, reason, code in [
            (self.response(403, {"code":19024, "msg":"Key Words Not Found sk-private"}), "rejected","keyword",19024),
            (self.response(200, {"code":11232}), "retry","rate",11232),
            (self.response(429, None), "retry","rate",None),
            (self.response(500, {"code":11232}), "unconfirmed","server",11232),
            (self.response(302, {"code":0}), "unconfirmed","invalid",0),
            (self.response(200, {}), "unconfirmed","invalid",None),
            (self.response(200, {"code":False}), "unconfirmed","invalid",None),
            (self.response(200, {"StatusCode":0}), "sent","sent",0),
        ]:
            with self.subTest(state=state, reason=reason):
                evidence, http = {}, Mock()
                http.post.return_value = response
                result, _ = post_card(http, {}, self.url, "test", audit=evidence)
                self.assertEqual((result,evidence["reason"],evidence.get("code"),evidence["http"]),
                                 (state,reason,code,response.status_code))
                self.assertNotIn("private", str(evidence))
        for exc, state in [(requests.ConnectTimeout(),"retry"),(requests.ReadTimeout(),"unconfirmed"),
                           (requests.ConnectionError(),"unconfirmed")]:
            http = Mock()
            http.post.side_effect = exc
            self.assertEqual(post_card(http, {}, self.url, "test")[0], state)

    def test_primary_inflight_restart_and_read_timeout_send_once(self):
        self.stage()
        http = Mock()
        def interrupted(*args, **kwargs):
            self.worker.recover(self.db)
            self.assertIsNone(self.worker.deliver_next(http,self.db,self.now+1))
            raise requests.ReadTimeout("private transport detail")
        http.post.side_effect = interrupted
        self.worker.deliver_next(http,self.db,self.now)
        self.worker.recover(self.db)
        self.assertIsNone(self.worker.deliver_next(http,self.db,self.now+30))
        self.assertEqual(http.post.call_count, 1)
        self.assertEqual(self.db.execute("SELECT state,attempts FROM sprite_cards JOIN sprite_card_delivery USING(day,id)").fetchone(),
                         ("unconfirmed",1))
        self.assertEqual(self.db.execute("SELECT attempt,reason,http_status FROM feishu_card_attempt").fetchone(),
                         (1,"read_timeout",None))

    def test_primary_only_retries_a_definite_limit_after_backoff(self):
        self.stage()
        http = Mock()
        http.post.side_effect = [self.response(429,None),self.response(200,{"code":0})]
        with patch("market_ladder.sprite.alerts.time.time",return_value=self.now):
            for delay in (0,4,15,20):
                self.worker.deliver_next(http,self.db,self.now+delay)
        self.assertEqual(http.post.call_count,2)
        self.assertEqual(self.db.execute("SELECT attempt,reason FROM feishu_card_attempt ORDER BY attempt").fetchall(),
                         [(1,"rate"),(2,"sent")])
        self.assertEqual(self.db.execute("SELECT state FROM sprite_cards").fetchone(),("sent",))

    def test_group_stale_claim_cannot_send_again_even_with_prior_retry(self):
        http = Mock()
        rejected = self.response(200,{"code":19021,"msg":"sign match fail"})
        rejected.headers["X-Tt-Logid"] = "202612071400001A2B3C4D"
        http.post.side_effect = [self.response(429,None), rejected]
        key=(self.key,self.day,"stock")
        def send(at, n):
            return send_card(self.db, {"webhook":self.url,"secret":"test"}, http, at, key, n, {})
        for offset,prior in [(0,0),(0,0),(3,1),(16,1),(18,0),(20,1)]:
            send(self.now+offset,prior)
        self.assertEqual(http.post.call_count,2)
        self.assertEqual(self.db.execute("SELECT state,attempts FROM group_receipts").fetchone(),("rejected",2))
        self.assertEqual(self.db.execute("SELECT request_id FROM feishu_card_attempt WHERE attempt=2").fetchone(),
                         (rejected.headers["X-Tt-Logid"],))
        self.assertEqual(self.db.execute("SELECT attempt,reason,business_code FROM feishu_card_attempt ORDER BY attempt").fetchall(),
                         [(1,"rate",None),(2,"signature",19021)])
