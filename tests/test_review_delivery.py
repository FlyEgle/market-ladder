import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from market_ladder.core.db import open_database
from market_ladder.sprite import feishu


class ReviewDeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "market.sqlite3"
        self.group_file = self.path.with_name(feishu.LINKED_GROUP_CONFIG)
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.day = "2026-12-07"
        self.session = {"date": self.day, "stocks": [{}], "groups": []}
        self.pool = {"targetDate": "2026-12-08", "stocks": [{"tags": [], "code": "600000", "name": "浦发银行"}], "roles": []}
        self.primary = "https://open.feishu.cn/open-apis/bot/v2/hook/example-primary"
        self.group = "https://open.feishu.cn/open-apis/bot/v2/hook/example-linked"
        self.configure(review_digests_from=self.day)
        self.enterContext(patch.object(feishu, "configuration", return_value=(self.primary, "")))
        self.enabled = self.enterContext(patch.object(feishu, "sending_enabled", return_value=True))
        self.enterContext(patch.object(feishu.time, "sleep"))
        self.post = self.enterContext(patch("requests.Session.post"))
        self.accepted = Mock(status_code=200)
        self.accepted.json.return_value = {"code": 0}
        self.post.return_value = self.accepted

    def configure(self, **settings):
        self.group_file.write_text(json.dumps({"webhook": self.group, "secret": "fixture", **settings}))

    def publish(self, provisional=False, dry_run=None):
        feishu.publish_digests(self.db, self.path, dict(self.session, provisional=provisional), self.pool, dry_run)

    def test_editions_are_deduplicated_by_recipient_including_late_group(self):
        self.configure()
        self.publish(provisional=True)
        self.publish()
        self.configure(review_digests_from=self.day)
        self.publish()
        self.publish()
        self.publish(provisional=True)
        self.assertEqual([c.args[0] for c in self.post.call_args_list], [self.primary, self.primary, self.group])
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery").fetchone(), (3,))
        self.post.reset_mock()
        self.session["date"] = "2026-12-08"
        for provisional in (True, True, False, False):
            self.publish(provisional)
        self.assertEqual([c.args[0] for c in self.post.call_args_list], [self.primary,self.group]*2)

    def test_one_failure_does_not_block_other_recipient_or_repeat_success(self):
        rejected = Mock(status_code=200)
        rejected.json.return_value = {"code": 19024}
        self.post.side_effect = [rejected, self.accepted, self.accepted]
        with self.assertRaisesRegex(RuntimeError, "主机器人"):
            self.publish()
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery").fetchone(), (1,))
        self.publish()
        self.assertEqual([c.args[0] for c in self.post.call_args_list], [self.primary, self.group, self.primary])

    def test_disabled_preview_and_subscription_start_date(self):
        self.enabled.return_value = False
        self.publish()
        self.publish(dry_run=self.path.with_suffix(".json"))
        self.assertTrue(self.path.with_suffix(".json").exists())
        self.post.assert_not_called()
        self.enabled.return_value = True
        self.configure(review_digests_from="2026-12-08")
        self.publish()
        self.assertEqual([c.args[0] for c in self.post.call_args_list], [self.primary])

    def test_correction_compares_last_successful_final_and_tracks_reversals(self):
        import datetime as dt
        import hashlib
        from market_ladder.core.time_utils import SHANGHAI
        from market_ladder.sprite.pool_changes import deliver_change
        key = hashlib.sha256(self.group.encode()).hexdigest()
        settings = json.loads(self.group_file.read_text())
        now = dt.datetime(2026,12,8,8,tzinfo=SHANGHAI).timestamp()
        def replace(*codes):
            self.pool.update(stocks=[{"code":c,"symbol":"sh"+c,"name":"股"+c,"tags":[]} for c in codes],
                             sectors=[], sourceDate=self.day)
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO observation_pool VALUES(?,?,?)",
                                (self.day,self.pool["targetDate"],json.dumps(self.pool)))
        def send(offset=0):
            return deliver_change(self.db,key,settings,None,now+offset,set())
        replace("600000","600003")
        with patch("market_ladder.sprite.pool_changes.AlertWorker.post",
                   side_effect=[("retry",6),("sent",0),("sent",0)]) as direct:
            self.publish(provisional=True)
            send()
            self.publish()
            replace("600003","600000")
            send()
            direct.assert_not_called()
            replace("600001","600003")
            send()
            send(1)
            send(6)
            send(7)
            text = str(direct.call_args.args[1]["card"]["elements"])
            self.assertIn("新增 1 只", text)
            self.assertIn("600001", text)
            self.assertIn("移出 1 只", text)
            self.assertNotIn("600003", text)
            self.assertEqual(direct.call_count,2)
            replace("600000","600003")
            send(8)
            send(9)
            self.assertEqual(direct.call_count,3)
            self.assertEqual(self.db.execute("SELECT revision FROM review_pool_receipt WHERE recipient=?",
                                             (key,)).fetchone(),(2,))
