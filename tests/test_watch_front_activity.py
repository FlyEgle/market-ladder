import datetime as dt
import unittest
from unittest.mock import patch

from market_ladder.watch import selector


class FrontActivityTests(unittest.TestCase):
    def test_provisional_front_uses_only_the_allowed_dates_and_today_confirmed_amount(self):
        today = dt.date(2026, 12, 4)
        dates = [(today - dt.timedelta(days=i)).isoformat() for i in range(19, -1, -1)]
        history = {stamp: {"amount": "50000000"} for stamp in dates[:-1]}
        history["2026-12-05"] = {"amount": "99999999999"}
        row = {"symbol": "sh600100", "amount": 120_000_000}
        with patch.object(selector, "day_history", return_value=history) as fetch:
            selector.front_activity(None, row, {}, dates, provisional=True)
        self.assertEqual(fetch.call_args.args[-1], today - dt.timedelta(days=1))
        self.assertEqual(row["medianAmount20"], 50_000_000)
        self.assertEqual(row["activity"], 2.4)
        self.assertEqual(row["volumeRatio"], 2.4)

    def test_front_reuses_the_reference_and_observed_volume_ratio(self):
        row = {"symbol": "sh600100", "amount": 120_000_000, "medianAmount20": 50_000_000}
        with patch.object(selector, "day_history") as fetch:
            selector.front_activity(None, row, {"activity": "1.82"}, [])
        fetch.assert_not_called()
        self.assertEqual(row["volumeRatio"], 1.82)

    def test_archived_watch_uses_amounts_through_its_archive_day(self):
        from market_ladder.workbench.renderer import add_archived_front_activity

        today = dt.date(2026, 12, 4)
        dates = [(today - dt.timedelta(days=i)).isoformat() for i in range(19, -2, -1)]
        row = {"symbol": "sh600100", "amount": 120_000_000, "primaryRole": "前排连板"}
        bars = [[day, 0, 0, 0, 0, 50_000_000] for day in dates[:-2]]
        bars.append([dates[-1], 0, 0, 0, 0, 500_000_000])
        session = {"date": today.isoformat(), "observation": {"stocks": [row]},
                   "pulse": {"index": {"day": [[date] for date in dates]}},
                   "details": {"sh600100": {"day": bars}}}
        add_archived_front_activity(session, {})
        self.assertEqual(row["volumeRatio"], 2.4)
        self.assertEqual(row["medianAmount20"], 50_000_000)
