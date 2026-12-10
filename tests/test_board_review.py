import datetime as dt
import json
import tempfile
from contextlib import closing
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from market_ladder.core.db import open_database
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.paths import WEB_DIR
from market_ladder.review import board_review
from market_ladder.review.reason_config import load_config
from market_ladder.workbench.renderer import render_page
from market_ladder.workbench.response_cache import install_versions, session_version


class BoardReviewTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(open_database(self.root / "review.sqlite3")))
        self.day = "2025-01-06"
        self.symbol = "sh600001"
        self.stock = dict(symbol=self.symbol, code="600001", name="测试股", firstSeal="09:32:17",
                          streak=2, onePrice=False, close=11, upper=11, amount=30000, openTimes=0)
        self.session = dict(date=self.day, stocks=[self.stock], membership=[], issues=[], coverage={},
                            schemaVersion=2)
        self.db.execute("INSERT INTO session VALUES(?,?)", (self.day, json.dumps(self.session)))
        self.db.commit()
        self.cfg = load_config()
        self.reasons = {"bySymbol": {self.symbol: {"tags": ["电网"]}}, "groups": [], "stats": {}}

    def stamp(self, clock):
        return dt.datetime.fromisoformat(self.day + "T" + clock).replace(tzinfo=SHANGHAI).timestamp()

    def event(self, symbol, clock, kind):
        self.db.execute("""INSERT INTO intraday_limit_event(day,symbol,stamp,kind,source,payload)
            VALUES(?,?,?,?,?,?)""", (self.day, symbol, self.stamp(clock), kind, "实录测试", "{}"))

    def render(self, *, online=True, excluded=(), evidence=None):
        return board_review.build(self.db, self.session, self.reasons, set(excluded), self.cfg,
                                  service=online, evidence=evidence or {})

    def test_radar_tape_floor_transitions_filters_and_confirmation_clock(self):
        members = [{"symbol": s, "time": self.stamp(t)} for s, t in [
            (self.symbol, "09:32:17"), ("sz000001", "09:32:18"), ("sz000002", "09:37:00")]]
        radar = {"ready": True, "sectors": [{"name": "电网", "members": members}],
                 "broken": [dict(symbol="sz000001", name="未回封", change=2, close=9,
                                 firstSeal="09:32:18", openTimes=1, last_seal=self.stamp("09:32:18"))],
                 "metrics": {"blowRate": .42}}
        self.db.execute("INSERT INTO limit_radar_day VALUES(?,?)", (self.day, json.dumps(radar)))
        floor = dict(symbol="sz000003", name="低位股", visible=True, state="回封跌停", failed=True,
                     rebound=2.7, unseal_time=self.stamp("10:00:00"), unseal_amount=34000000)
        self.db.execute("INSERT INTO intraday_floor VALUES(?,?,?)", (self.day, floor["symbol"], json.dumps(floor)))
        self.event(self.symbol, "09:32:17", "封板")
        self.event(self.symbol, "09:45:00", "开板")
        self.event(self.symbol, "09:48:11", "回封")
        self.event("sz000001", "09:52:22", "开板")
        self.event("sz000003", "10:00:00", "放量撬板")
        view = self.render()
        self.assertEqual(view["timelineSource"], "盘中雷达实录")
        self.assertEqual(view["coverage"], dict(radar=True, broken=1, resealed=1, floors=1))
        self.assertEqual(view["timeline"][1]["time"], "09:37:00")
        self.assertEqual(view["timeline"][1]["kind"], "板块首封共振")
        self.assertEqual(view["timeline"][1]["tags"], ["电网"])
        self.assertEqual(view["resealed"][0]["resealTime"], "09:48:11")
        self.assertEqual(view["broken"][0]["openTime"], "09:52:22")
        self.assertIsNone(view["broken"][0]["resealTime"])
        self.assertEqual(view["floors"][0]["unsealAmount"], 34000000)
        self.assertEqual(view["headline"]["label"], "分歧退潮")
        self.assertAlmostEqual(view["ladder"]["sealRate"], .58)
        self.assertIsNone(view["ladder"]["promotionRate"])
        self.cfg["max_timeline_items_offline"] = 2
        offline = self.render(online=False)
        self.assertEqual(len(offline["timeline"]), 2)
        self.assertEqual(offline["timelineTotal"], len(view["timeline"]))
        self.assertTrue(offline["timelineTruncated"])
        filtered = self.render(excluded=["000001"])
        self.assertFalse(filtered["broken"])
        self.assertNotIn("板块首封共振", str(filtered["timeline"]))

    def test_historical_fallback_and_dated_public_money_flows(self):
        evidence = {"days": {self.day: {"observationKind": "LIVE_OBSERVATION",
                    "families": {"raw:出": {"net": -20}, "raw:入": {"net": 35}, "无值": {"net": None}}},
                    "2025-01-07": {"families": {"未来流入": {"net": 1000}}}}}
        view = self.render(evidence=evidence)
        self.assertEqual(view["timeline"][0]["time"], self.stock["firstSeal"])
        self.assertIn("回算", view["timelineSource"])
        self.assertIsNone(view["coverage"]["broken"])
        self.assertEqual(view["flow"]["coverage"], 2)
        self.assertEqual(view["flow"]["inflows"][0]["name"], "入")
        self.assertEqual(view["flow"]["outflows"][0]["net"], -20)
        self.assertTrue(self.render()["flow"]["missing"])

    def test_render_offline_export_omits_local_content_and_caps_tape(self):
        note = "PRIVATE_NOTE_CANARY"
        self.db.execute("""INSERT INTO manual_theme_notes(day,symbol,source_label,reason,updated_at)
                           VALUES(?,?,?,?,?)""", (self.day, self.symbol, "手工测试", note, self.day))
        self.db.execute("INSERT INTO holdings VALUES(?,?,?,?,?,?,?)",
                        (self.symbol, "600001", "PRIVATE_HOLDING_CANARY", 8, 7, "PRIVATE_COST_CANARY", self.day))
        self.db.execute("INSERT INTO limit_reason_day VALUES(?,?,?,?,?,?,?,?,?)",
                        (self.day, self.symbol, "hithink", "公开主题", '["公开主题"]', "官方公开简析"*8, "[]", None, self.day))
        for minute in range(6):
            self.event(self.symbol, f"10:0{minute}:00", "回封")
        self.cfg.update(max_timeline_items_offline=2, max_summary_chars=6)
        with patch("market_ladder.workbench.renderer.reason_config", return_value=self.cfg):
            online = render_page(self.db, set(), service=True)
            offline = render_page(self.db, set(), service=False)
        self.assertIn(note, online)
        self.assertIn("公开主题", offline)
        self.assertIn('"timelineTruncated":true', offline)
        self.assertIn('"timelineTotal":6', offline)
        for private in (note, "PRIVATE_HOLDING_CANARY", "PRIVATE_COST_CANARY", "官方公开简析"*3,
                        'id="reason-import"', 'id="hithink-key"'):
            self.assertNotIn(private, offline, private)

    def test_home_and_current_day_validators_follow_historical_evidence(self):
        install_versions(self.db)
        prior = "2025-01-03"
        self.db.execute("INSERT INTO session VALUES(?,?)", (prior, "{}"))
        def signatures():
            return [session_version(self.db, day, self.root/"excluded", self.root/"clusters", WEB_DIR)
                    for day in (None, self.day)]
        versions = signatures()
        for sql, args in [
                ("INSERT INTO limit_reason_day VALUES(?,?,?,?,?,?,?,?,?)",
                 (prior, self.symbol, "hithink", "甲", "[]", "", "[]", None, prior)),
                ("UPDATE limit_reason_day SET raw_reason='乙'", ()),
                ("INSERT INTO limit_reason_meta VALUES(?,?,?,?,?,?,?,?)", (prior, "hithink","ok",1,1,"{}","[]",prior)),
                ("INSERT INTO manual_theme_notes(day,source_label,updated_at) VALUES(?,?,?)", (prior,"手工",prior))]:
            self.db.execute(sql, args)
            changed = signatures()
            self.assertTrue(all(a != b for a, b in zip(versions, changed)))
            versions = changed
