import datetime as dt
import json
import unittest
from unittest.mock import patch, Mock

from market_ladder.feeds.qualification_sources import ObservationFeeds, fetch_observations
from market_ladder.paths import CONFIG_DIR


class QualificationSourceTests(unittest.TestCase):
    def setUp(self):
        self.rules = json.loads((CONFIG_DIR / "qualification.json").read_text())
        self.rules["sources"]["industry"]["minimumRows"] = 1
        self.now = dt.datetime.fromisoformat("2026-12-10T17:00:00+08:00")
        self.day = self.now.date()
        self.feed = ObservationFeeds(self.rules, self.day, self.now)
        self.stamp = int(self.now.replace(hour=15).timestamp())

    def test_close_time_comes_from_source_including_date_and_second(self):
        self.assertIsNotNone(self.feed.source_stamp(self.stamp))
        for stamp in (self.stamp - 1, self.stamp - 86400, self.stamp + 86400, "invalid", None, True):
            self.assertIsNone(self.feed.source_stamp(stamp))
        with patch.object(ObservationFeeds, "get", side_effect=AssertionError) as request:
            for early in (self.now.replace(hour=14, minute=59), self.now + dt.timedelta(days=1)):
                result = fetch_observations(self.day, ["sh600000"], self.rules, now=early)
                self.assertFalse(result["families"])
                self.assertTrue(result["issues"])
            request.assert_not_called()

    def test_family_ranking_requires_complete_unique_postclose_source(self):
        a = dict(f12="BK001", f14="原材料", f62=-10, f3=-101, f124=self.stamp)
        b = dict(f12="BK002", f14="设备", f62=0, f3=71, f124=self.stamp)
        parsed, _ = self.feed.parse_industries(2, [a, b], web=True)
        self.assertEqual(parsed["raw:设备"], {"net": 0.0, "changePct": 0.71, "rank": 1})
        self.assertEqual(parsed["raw:原材料"]["rank"], 2)
        for rows in ([a], [a, a], [b, dict(a, f124=self.stamp - 1)], [b, dict(a, f62="-")]):
            with self.assertRaises(ValueError):
                self.feed.parse_industries(2, rows, web=True)

    def test_members_never_mix_providers_or_fill_missing_flows(self):
        rows = [dict(f12="600000", f13=1, f62=0, f6=200, f124=self.stamp),
                dict(f12="300308", f13=0, f62=500, f6=100, f124=self.stamp - 1),
                dict(f12="600002", f13=1, f62=700, f6=0, f124=self.stamp),
                dict(f12="600003", f13=1, f62="-", f6=200, f124=self.stamp)]
        syms = ["sh600000", "sz300308", "sh600002", "sh600003"]
        self.rules["sources"]["members"]["minimumCoverageBeforeFallback"] = 0.25
        with patch.object(self.feed, "get", return_value={"data": {"diff": rows, "total": len(rows)}}), \
                patch.object(self.feed, "sina_member") as backup:
            values, _, source, issues = self.feed.members(syms)
            self.assertEqual(values, {"sh600000": 0})
            self.assertEqual(source, "EASTMONEY")
            self.assertTrue(issues)
            backup.assert_not_called()

    def test_sina_fallback_verifies_provider_day_and_keeps_yuan(self):
        payload = {"opendate": str(self.day), "trade": "12.2", "turnover": "1.2", "netamount": "-12345.67"}

        def read(url, params, ref, **kwargs):
            if not kwargs.get("newest_daily"):
                raise ValueError("unavailable")
            return payload if params["daima"] == "sh600000" else dict(payload, opendate="2026-12-09")

        with patch.object(self.feed, "get", side_effect=read):
            values, stamps, src, issues = self.feed.members(["sh600000", "sz300308"])
        self.assertEqual((values, stamps, src), ({"sh600000": -12345.67}, [str(self.day)], "SINA"))
        self.assertTrue(issues)

    def test_sina_newest_daily_short_reads_the_response(self):
        response = Mock()
        def parts(chunk_size):
            yield b'[{"opendat'
            yield b'e":"2026-12-10","netamount":"0.0"},{"opendate":'
            raise AssertionError("older daily records must not be downloaded")
        response.iter_content = parts
        self.assertEqual(self.feed.newest_sina_day(response)["netamount"], "0.0")

    def test_industry_fallback_rejects_partial_page_and_fetches_entire_ranking(self):
        cfg = self.rules["sources"]["industry"]
        a = {"f12": "BK100", "f14": "钢铁", "f62": 10, "f3": 1.25, "f124": self.stamp}
        b = {"f12": "BK101", "f14": "电子", "f62": 20, "f3": 0.12, "f124": self.stamp}
        def serve(url, params, _ref):
            if url == cfg["webUrl"]:
                return {"data": {"total": 2, "diff": [a]}}
            rows = [a] if params["pn"] == 1 else [b]
            return {"data": {"total": 2, "diff": rows}}
        with patch.object(self.feed, "get", side_effect=serve):
            values, _, src, _ = self.feed.industries()
        self.assertEqual(src, "EASTMONEY")
        self.assertEqual(values["raw:电子"], {"net": 20, "changePct": 0.12, "rank": 1})

    def test_growth_index_stale_or_before_close_stays_missing(self):
        def quote(sym, price, stamp):
            fields = [''] * 51
            fields[2], fields[3], fields[30] = sym[2:], str(price), stamp
            return ('v_' + sym + '="' + '~'.join(fields) + '";').encode()
        raw = b'\n'.join([quote("sz399006", 4000, '20261210150000'), quote("sh000688", 1000, '20261210145959')])
        with patch.object(self.feed, "get", return_value=raw):
            values, _, src, issues = self.feed.indices(["sz399006", "sh000688"])
        self.assertEqual(values, {"sz399006": 4000.0})
        self.assertTrue(src)
        self.assertTrue(issues)


    def test_degraded_primary_selects_one_better_backup_dataset(self):
        syms = ["sh600000", "sz300308", "sh600002"]
        with patch.object(self.feed, "em_members", return_value=({"sh600000": 85}, [str(self.day)])), \
                patch.object(self.feed, "sina_member", side_effect=lambda sym: None if sym == "sh600000" else 71):
            values, _, src, _ = self.feed.members(syms)
        self.assertEqual(values, {"sz300308": 71, "sh600002": 71})
        self.assertEqual(src, "SINA")
