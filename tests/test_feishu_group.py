import json
import sqlite3
import unittest
from unittest.mock import patch
from datetime import datetime

from market_ladder.core.db import CARD_ATTEMPT_SCHEMA
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.sprite.feishu import card
from market_ladder.sprite.group_delivery import deliver_one


class GroupDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute(CARD_ATTEMPT_SCHEMA)
        self.db.executescript("""
            CREATE TABLE sprite_cards(day,id,stamp,payload,state);
            CREATE TABLE sprite_auction(day PRIMARY KEY,payload);
            ATTACH DATABASE ':memory:' AS receipts;
            CREATE TABLE receipts.group_receipts(recipient,day,id,state,attempts,due,PRIMARY KEY(recipient,day,id));
        """)
        self.now = datetime(2026, 12, 7, 10, 30, tzinfo=SHANGHAI).timestamp()
        self.settings = dict(webhook="https://open.feishu.cn/open-apis/bot/v2/hook/example",
                             secret="test", enabled_after=self.now - 20)

    def add(self, ident, title, *, seconds=0, state="sent"):
        self.db.execute("INSERT INTO sprite_cards VALUES(?,?,?,?,?)",
                        ("2026-12-07", ident, self.now + seconds, json.dumps(card(title, ["测试"])), state))
        self.db.commit()

    @patch("market_ladder.sprite.group_delivery.AlertWorker.post", return_value=("sent", 0))
    def test_only_fresh_delivered_intraday_signals_once(self, post):
        self.add("research", "盘前催化")
        self.add("old", "盘中涨停雷达", seconds=-21)
        self.add("auction", "2026-12-07 09:25 竞价雷达")
        self.add("disabled", "盘中涨停雷达", state="preview")
        for ident, title in enumerate(["短线精灵 · 样例", "板块共振异动 · 样例", "盘中涨停雷达"]):
            self.add(str(ident), title)
        for _ in range(5):
            deliver_one(self.db, self.settings, None, self.now)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM group_receipts WHERE state='sent'").fetchone()[0], 3)

    @patch("market_ladder.sprite.group_delivery.AlertWorker.post", return_value=("sent", 0))
    def test_pending_and_sending_do_not_wait_for_primary_and_receipts_survive_primary_transitions(self, post):
        self.add("a", "短线精灵 · 点火", state="pending")
        self.add("b", "短线精灵 · 回封", state="sending")
        self.assertEqual(deliver_one(self.db, self.settings, None, self.now), 1.1)
        self.assertEqual(deliver_one(self.db, self.settings, None, self.now+2), 1.1)
        self.db.execute("UPDATE sprite_cards SET state='sent'")
        self.assertIsNone(deliver_one(self.db, self.settings, None, self.now+4))
        self.assertEqual(post.call_count, 2)

    @patch("market_ladder.sprite.group_delivery.AlertWorker.post", return_value=("sent", 0))
    def test_delivery_after_cutoff_checks_original_radar_card_time(self, post):
        for h,m,s in ((11,29,58),(14,56,58),(14,57,5)):
            self.now = datetime(2026,12,7,h,m,s,tzinfo=SHANGHAI).timestamp()
            self.add(f"limit:{h}-{m}", "盘中涨停雷达")
            deliver_one(self.db,self.settings,None,self.now+3)
        self.assertEqual(post.call_count,2)
        self.assertEqual({r[0] for r in self.db.execute("SELECT id FROM group_receipts")},
                         {"limit:11-29","limit:14-56"})

    @patch("market_ladder.sprite.group_delivery.AlertWorker.post", side_effect=[("retry", 30), ("unconfirmed", 4)])
    def test_rate_limit_and_ambiguous_delivery(self, post):
        self.add("radar", "盘中涨停雷达")
        for seconds in [0, 2, 31, 40]:
            deliver_one(self.db, self.settings, None, self.now + seconds)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.db.execute("SELECT state,attempts FROM group_receipts").fetchone(), ("unconfirmed", 2))

    @patch("market_ladder.sprite.group_delivery.AlertWorker.post", side_effect=[("retry", 6), ("sent", 0)])
    def test_auction_direct_even_without_primary_confirmation_and_only_once(self, post):
        at = datetime(2026,12,7,9,25,10,tzinfo=SHANGHAI)
        self.now = at.timestamp()
        self.settings["enabled_after"] = self.now - 1
        auction = dict(day="2026-12-07", captured=at.isoformat(), expected=1, rows=[{"label":"观察"}])
        self.db.execute("INSERT INTO sprite_auction VALUES(?,?)",(auction["day"],json.dumps(auction)))
        for seconds in (0, 2, 6, 8):
            deliver_one(self.db,self.settings,None,self.now+seconds)
        self.add("auction:2026-12-07","2026-12-07 09:25 竞价雷达")
        deliver_one(self.db,self.settings,None,self.now+10)
        self.assertEqual(post.call_count,2)
        self.assertEqual(self.db.execute("SELECT id,state,attempts FROM group_receipts").fetchone(),
                         ("auction:2026-12-07","sent",2))
        self.assertIn("09:25 竞价雷达", post.call_args.args[1]["card"]["header"]["title"]["content"])

    @patch("market_ladder.sprite.group_delivery.AlertWorker.post")
    def test_stale_auction_never_backfilled_to_new_group(self, post):
        at = datetime(2026,12,7,9,25,10,tzinfo=SHANGHAI)
        auction = dict(day="2026-12-07", captured=at.isoformat(), expected=0, rows=[])
        self.db.execute("INSERT INTO sprite_auction VALUES(?,?)",(auction["day"],json.dumps(auction)))
        self.settings["enabled_after"] = at.timestamp()+1
        deliver_one(self.db,self.settings,None,at.timestamp()+3)
        self.settings["enabled_after"] = 0
        deliver_one(self.db,self.settings,None,at.timestamp()+601)
        post.assert_not_called()
