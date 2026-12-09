import datetime as dt
import tempfile
from dataclasses import replace
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from market_ladder.feeds import market as market_data
from market_ladder.feeds import history as minute_history, live as sprite_feeds
from market_ladder.review import details as stock_details
from market_ladder.sprite.resonance import IndexTape
from market_ladder.feeds.market import SHANGHAI
from market_ladder.sprite.engine import (MAX_GAP, SLOW, Tape, baseline, expected_cash,
                            window_cash)
from market_ladder.core.models import Bar, IndexQuote, Snapshot
from market_ladder.sprite.store import open_store, write_bars, write_event, write_index, write_tick
from market_ladder.workbench.details import merge_catalyst_detail
from market_ladder.workbench.series import series

DAY = dt.date(2026, 12, 3)
KEY = DAY.isoformat()
SYMBOL = "sh600000"


def at(hour, minute, second=0, *, day=DAY):
    return (dt.datetime.combine(day, dt.time(hour, minute), SHANGHAI) + dt.timedelta(seconds=second)).timestamp()


def point(time, amount=10_000_000, price=10., *, observed=None, source="腾讯"):
    return Snapshot(SYMBOL, time, price, amount, amount/10, 11, source, 10, None, observed)


def tape(ref=None):
    return Tape([{"symbol": SYMBOL}], ref or {})


class ObservationTests(unittest.TestCase):
    def test_stale_market_clock_is_a_valid_explicit_heartbeat(self):
        raw = point(at(10, 0))
        received = at(10, 1, 1)
        quote = sprite_feeds.sampled(raw, received-.2, received)
        self.assertEqual((quote.timestamp, quote.sample_time), (raw.timestamp, received))
        self.assertIsNone(sprite_feeds.sampled(None, received-.2, received))
        self.assertIsNone(sprite_feeds.sampled(point(at(10, 0, day=DAY-dt.timedelta(days=1))), received-.2, received))
        self.assertIsNone(sprite_feeds.sampled(raw, at(13, 0, 1), at(13, 0, 2)))

    def test_actual_feed_returns_unchanged_backup_without_faking_omitted_symbol(self):
        feed = sprite_feeds.QuotesFeed([{"symbol":SYMBOL}, {"symbol":"sh600001"}])
        self.addCleanup(feed.close)
        cash = at(10, 1)
        with patch.object(sprite_feeds.time, "time", return_value=cash), \
                patch.object(feed, "tencent", return_value={SYMBOL:point(at(10,0))}), \
                patch.object(feed, "tencent_index", return_value=None):
            quotes = feed.poll()
        self.assertEqual(len(quotes),1)
        self.assertEqual((quotes[0].symbol,quotes[0].sample_time),(SYMBOL,cash))

    def test_stale_same_row_advances_closed_bars_with_zero_amount(self):
        t = tape()
        raw = at(10, 0)
        bars = []
        for elapsed in range(0, 181, 3):
            bar, events = t.ingest(point(raw, observed=raw+elapsed))
            self.assertEqual(events, [])
            if bar:
                bars.append(bar)
        self.assertEqual([bar.slot for bar in bars],[601,602,603])
        self.assertEqual([bar.amount for bar in bars],[0,0,0])
        self.assertTrue(all(bar.open == bar.high == bar.low == bar.close == 10 and bar.shares == 0 for bar in bars))
        self.assertEqual(t.rolling(point(raw, observed=raw+180))[0],0)

    def test_5m_slow_signal_survives_two_quiet_minutes(self):
        t = tape({SYMBOL:({slot:1_500_000 for slot in range(601,606)},{605:6_000_000})})
        first = at(10,0)
        amount, price, raw = 100_000_000,10.,first
        completed = []
        events = []
        for elapsed in range(0,301,3):
            if elapsed in (60,180,300):
                amount += 5_000_000
                price += .07
                raw = first+elapsed
            bar, signals = t.ingest(point(raw,amount,price,observed=first+elapsed))
            if bar:
                completed.append(bar.amount)
            events.extend(signals)
        self.assertEqual(completed,[5_000_000,0,5_000_000,0,5_000_000])
        self.assertEqual([event["kind"] for event in events if event["kind"]==SLOW],[SLOW])

    def test_outage_reset_rejects_unmeasured_minute_and_lunch_does_not_bridge(self):
        t=tape()
        start=at(10,0)
        for seconds in range(0,66,3):
            t.ingest(point(start,observed=start+seconds))
        self.assertEqual(len(t.minutes[SYMBOL]),1)
        self.assertEqual(t.ingest(point(start+80,observed=start+80,amount=20_000_000))[0],None)
        self.assertEqual(len(t.minutes[SYMBOL]),0)
        self.assertEqual(len(t.ticks[SYMBOL]),1)
        self.assertEqual(t.rolling(point(start+80)),(None,None))
        afternoon = at(13,0)
        self.assertEqual(t.ingest(point(afternoon,amount=25_000_000))[0],None)
        for elapsed in range(3,61,3):
            bar,_=t.ingest(point(afternoon,amount=25_000_000,observed=afternoon+elapsed))
        self.assertEqual((bar.slot,bar.amount),(781,0))

    def test_switch_with_identical_counter_preserves_builder_and_rollback_resets(self):
        t=tape()
        start=at(10,0)
        for elapsed in range(0,61,3):
            source = "通达信" if elapsed<30 else "腾讯"
            bar,_=t.ingest(point(start,observed=start+elapsed,source=source))
        self.assertEqual(bar.amount,0)
        self.assertEqual(len(t.minutes[SYMBOL]),1)
        t.ingest(point(start+63,amount=9_000_000))
        self.assertEqual(len(t.minutes[SYMBOL]),0)
        self.assertEqual(len(t.ticks[SYMBOL]),1)

    def test_completion_poll_can_close_right_at_the_morning_boundary(self):
        t=tape()
        start=at(11,29)
        for elapsed in range(0,60,3):
            t.ingest(point(start,observed=start+elapsed))
        end=at(11,30)
        response=sprite_feeds.sampled(point(start),end-1,end+.5)
        self.assertEqual(response.observed_at,end+.5)
        self.assertEqual(response.sample_time,end)
        bar,_=t.ingest(response)
        self.assertEqual((bar.slot,bar.amount),(690,0))

    def test_star_handover_keeps_cash_shares_and_minute_windows_monotone(self):
        symbol = "sh688787"
        start = at(10, 0)
        original = replace(point(start, 1_000_000_000), symbol=symbol, shares=9_999_999)
        for cash_delta, share_delta in ((-1, 0), (-118, -99), (-10_000, 0), (0, -100), (300, -99), (500, 200)):
            with self.subTest(cash=cash_delta, shares=share_delta):
                t = Tape([{"symbol": symbol}], {})
                for elapsed in range(0, 118, 3):
                    t.ingest(replace(original, timestamp=start + elapsed))
                raw = replace(original, source="通达信", timestamp=start+120, price=10.01,
                              amount=original.amount+cash_delta, shares=original.shares+share_delta)
                bar, _ = t.ingest(raw)
                self.assertEqual((bar.amount, bar.shares), (max(0, cash_delta), max(0, share_delta)))
                self.assertEqual(len(t.minutes[symbol]), 2)
                self.assertEqual(t.rolling(raw)[0], max(0, cash_delta))
                t.ingest(replace(raw, timestamp=start+123))
                self.assertIsNotNone(t.anchor(t.ticks[symbol][-1], 60))
                t.ingest(replace(raw, timestamp=start+126, amount=raw.amount-1))
                self.assertEqual((len(t.ticks[symbol]), len(t.minutes[symbol])), (1, 0))

    def test_counter_tolerance_is_only_for_same_segment_timely_cross_source_frames(self):
        for start, end, source, delta, shares in (
                (at(10,0), at(10,1,3), "通达信", -50_000, 0),
                (at(10,0), at(10,1,3), "通达信", 0, -101),
                (at(10,0), at(10,1,3), "腾讯", -1, 0),
                (at(10,0), at(10,1,3), "腾讯", 0, -1),
                (at(10,0), at(10,1)+MAX_GAP+1, "通达信", -118, -1),
                (at(11,29), at(13,0), "通达信", -1, -1)):
            with self.subTest(source=source, delta=delta, shares=shares, end=end):
                t = tape()
                for elapsed in range(0, 61, 3):
                    t.ingest(point(start+elapsed, 1_000_000_000))
                t.ingest(replace(point(end, 1_000_000_000+delta, source=source), shares=100_000_000+shares))
                self.assertEqual((len(t.ticks[SYMBOL]), len(t.minutes[SYMBOL])), (1, 0))


class WindowTests(unittest.TestCase):
    def test_uneven_anchors_normalize_cash(self):
        end=at(10,10,3)
        for length in (24,30,36,54,60,66):
            last=point(end,100_000_000)
            anchor=point(end-length,100_000_000-length*100_000)
            self.assertEqual(window_cash(last,anchor,30),3_000_000)
            self.assertEqual(window_cash(last,anchor,60),6_000_000)

    def test_weighted_window_is_continuous_over_a_minute_boundary(self):
        minute={599:1_000_000,600:2_000_000,601:8_000_000}
        self.assertAlmostEqual(expected_cash(minute,at(10,0,-1),60),2_000_000-1_000_000/60)
        self.assertEqual(expected_cash(minute,at(10,0),60),2_000_000)
        self.assertAlmostEqual(expected_cash(minute,at(10,0,1),60),2_100_000)
        self.assertAlmostEqual(expected_cash(minute,at(10,0,15),30),2_500_000)
        self.assertEqual(expected_cash({690:20,781:10},at(13,0,10),60),0)
        self.assertEqual(expected_cash({601:8_000_000},at(10,0,1),60),0)

    def test_baselines_preserve_open_lunch_and_raw_5m_medians(self):
        values={574:100,575:100,576:900,577:100,578:100,
                687:5,688:5,689:10,690:90,781:900,782:8,783:4,784:2}
        dates=list(map(str,range(12)))
        bars={day:{slot:Bar(slot,10,10,10,10,amount,amount/10,"hist")
                   for slot,amount in values.items()} for day in dates}
        minute, sums=baseline(bars,dates)
        self.assertEqual([minute[slot] for slot in (575,576,577,690,781,782)],[100,900,300,90,900,230])
        self.assertEqual(sums[578],1300)
        self.assertNotIn(784,sums)
        native,_=baseline(bars,dates,width=5)
        self.assertEqual(native[577],100)

    def test_index_amount_multiple_uses_equal_duration_segments(self):
        index=IndexTape()
        end=at(10,10)
        for seconds in range(-261,1,3):
            if seconds not in (-60,-120,-180,-240):
                index.ingest(IndexQuote(end+seconds, 100+seconds/1000, (270+seconds)*10_000,100,"腾讯"))
        self.assertAlmostEqual(index.state["multiple"],1.)


class ArchiveAndChartTests(unittest.TestCase):
    def test_tencent_merges_1300_into_1301_once_and_retains_midpoint_range(self):
        http=Mock()
        response=http.get.return_value
        response.json.return_value={"data":{SYMBOL:{"data":[{"date":"20261203","data":[
            "1129 10 900 900000","1130 10 1000 1000000","1300 10.5 1100 1105000",
            "1301 10.2 1200 1207000","1302 10.2 1300 1309000"]}]}}}
        bars=dict((bar.slot,bar) for _,bar in minute_history.tencent_history(http,SYMBOL))
        self.assertNotIn(780,bars)
        self.assertEqual((bars[781].amount,bars[781].shares,bars[781].high),(207000,20000,10.5))
        self.assertEqual(bars[782].amount,102000)

    def test_progressive_minute_and_clock_fields_round_trip_through_sqlite(self):
        with tempfile.TemporaryDirectory() as folder, closing(open_store(Path(folder)/"tick.db")) as db:
            first=at(10,0)
            with db:
                for elapsed,amount in ((-3,10000000),(1,10200000),(4,10400000),(7,10900000)):
                    write_tick(db,KEY,point(first-20,amount=amount,observed=first+elapsed))
            raw=db.execute("SELECT stamp,market_stamp,received_at FROM sprite_ticks ORDER BY stamp LIMIT 1").fetchone()
            self.assertEqual(raw,(first-3,first-20,first-3))
            early=series(db,KEY,SYMBOL,[],now=first+8)["openMinute"]
            self.assertEqual((early["slot"],early["amount"]),(601,900000))
            with db:
                write_tick(db,KEY,point(first-20,amount=11300000,observed=first+10))
            self.assertEqual(series(db,KEY,SYMBOL,[],now=first+10)["openMinute"]["amount"],1300000)
            self.assertIsNone(series(db,KEY,SYMBOL,[],now=first+10+MAX_GAP+1)["openMinute"])
            with db:
                write_bars(db,SYMBOL,1,[(KEY,Bar(601,10,10,10,10,1500000,150000,"腾讯快照"))])
            self.assertIsNone(series(db,KEY,SYMBOL,[],now=first+10)["openMinute"])
            self.assertEqual(series(db,KEY,SYMBOL,[],now=first+10)["minute"][-1][-1],1500000)

    def test_latest_quote_index_and_marker_share_right_slot_with_open_bar(self):
        with closing(open_store(":memory:")) as db, db:
            start = at(10, 5)
            monitor = tape()
            previous = None
            for seconds, amount, price in ((-3, 10e6, 10), (1, 10e6, 10), (4, 12e6, 10.4), (7, 12e6, 10.4)):
                quote = point(start + seconds, amount=amount, price=price)
                monitor.ingest(quote)
                write_tick(db, KEY, quote, previous=previous)
                previous = quote
            write_index(db, KEY, IndexQuote(start + 7, 101, 1e6, 100, "腾讯"))
            write_event(db, KEY, {"symbol": SYMBOL, "kind": "扫板冲板", "time": start + 7})
            response = series(db, KEY, SYMBOL, [("1005", 10.01, 10, 100)], now=start + 8,
                              live_minute=monitor.open_minutes()[SYMBOL])
            self.assertEqual(response["minute"][0][:2], [605, 10.01])
            self.assertEqual([row[0] for row in response["ticks"]], [605, 606])
            self.assertEqual(response["ticks"][-1][:2], [606, 10.4])
            self.assertEqual(response["index"][0][0], 606)
            self.assertEqual(response["openMinute"]["slot"], 606)
            self.assertEqual(response["openMinute"]["amount"], 2e6)
            self.assertEqual(response["events"][0]["time"], start + 7)

    def test_silent_polling_keeps_zero_bars_and_latest_open_minute_despite_sparse_sqlite(self):
        with closing(open_store(":memory:")) as db, db:
            start = at(10, 0)
            monitor = tape()
            previous = None
            bars = []
            for seconds in range(0, 181, 3):
                quote = point(start + seconds)
                bar, _ = monitor.ingest(quote)
                if bar:
                    bars.append(bar)
                write_tick(db, KEY, quote, previous=previous)
                previous = quote
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sprite_ticks").fetchone()[0], 4)
            self.assertEqual([(bar.slot, bar.amount) for bar in bars], [(601, 0), (602, 0), (603, 0)])
            silent = point(start + 195)
            for seconds in (183, 186, 189, 192, 195):
                monitor.ingest(point(start + seconds))
            self.assertIsNone(series(db, KEY, SYMBOL, [], now=silent.sample_time)["openMinute"])
            live = series(db, KEY, SYMBOL, [], now=silent.sample_time, live_minute=monitor.open_minutes()[SYMBOL])
            self.assertEqual(live["openMinute"], {"slot": 604, "price": 10., "vwap": 10., "amount": 0})

    def test_tick_write_uses_each_market_field_and_boundary(self):
        with closing(open_store(":memory:")) as db, db:
            stamp = at(10, 4, 48)
            quote = point(stamp)
            self.assertTrue(write_tick(db, KEY, quote))
            for index, update in enumerate(({"price": 10.1}, {"amount": 11e6}, {"shares": 1100000},
                                            {"source": "通达信"}), start=1):
                new = replace(quote, timestamp=stamp + index*2, **update)
                self.assertTrue(write_tick(db, KEY, new, previous=quote))
                quote = new
            self.assertFalse(write_tick(db, KEY, replace(quote, timestamp=stamp+9), previous=quote))
            self.assertTrue(write_tick(db, KEY, replace(quote, timestamp=stamp+12), previous=quote))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sprite_ticks").fetchone()[0], 6)

    def test_existing_tick_archives_keep_legacy_timestamps_when_adding_observation_columns(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"legacy.db"
            fixed=at(10,0)
            with closing(sqlite3.connect(path)) as old, old:
                old.execute("""CREATE TABLE sprite_ticks (
                    day TEXT,symbol TEXT,stamp REAL,source TEXT,price REAL,amount REAL,shares REAL,upper REAL,
                    PRIMARY KEY(day,symbol,stamp,source))""")
                old.execute("INSERT INTO sprite_ticks VALUES(?,?,?,?,?,?,?,?)",
                            (KEY,SYMBOL,fixed,"腾讯",10,10_000,1000,11))
            with closing(open_store(path)) as db, db:
                write_tick(db,KEY,point(fixed,observed=fixed+3))
                saved=db.execute("SELECT stamp,market_stamp,received_at FROM sprite_ticks ORDER BY stamp").fetchall()
            self.assertEqual(saved,[(fixed,None,None),(fixed+3,fixed,fixed+3)])

    def test_live_bar_does_not_use_pre_gap_or_morning_anchor(self):
        with tempfile.TemporaryDirectory() as folder, closing(open_store(Path(folder)/"tick.db")) as db, db:
            for time,amount in ((at(11,30),10_000_000),(at(13,0,3),11_000_000),(at(13,0,6),11_100_000),
                                (at(13,1),12_000_000),(at(13,1,13),12_100_000)):
                write_tick(db,KEY,point(time,amount=amount))
            self.assertIsNone(series(db,KEY,SYMBOL,[],now=at(13,1,14))["openMinute"])


class AdjustmentTests(unittest.TestCase):
    def test_detail_uses_adjusted_quotes_in_all_periods_and_main_uses_raw(self):
        bs=Mock()
        dates=[(DAY-dt.timedelta(days=i)).isoformat() for i in range(7,0,-1)]
        bar=lambda date:{"date":date,"open":"9.8","high":"10.2","low":"9.7","close":"10",
                         "amount":"2000","tradestatus":"1"}
        daily_rows=[bar(date) for date in dates]
        bs.query_history_k_data_plus.side_effect=[daily_rows,[],[],daily_rows]
        with patch.object(stock_details,"api_rows",side_effect=lambda value:value), \
                patch.object(market_data,"api_rows",side_effect=lambda value:value):
            result=stock_details.financial_data(bs,{"symbol":SYMBOL},DAY,{})
            market_data.day_history(bs,SYMBOL,DAY-dt.timedelta(days=7),DAY)
        queries=bs.query_history_k_data_plus.call_args_list
        self.assertEqual([(q.kwargs["frequency"],q.kwargs["adjustflag"]) for q in queries],
                         [("d","2"),("w","2"),("m","2"),("d","3")])
        self.assertEqual(result["adjustment"],"2")
        self.assertEqual(result["movingAverages"]["day"]["5"][-1],10.)
        self.assertEqual(result["year"][-1][4],10.)

    def test_raw_close_is_only_appended_when_adjusted_previous_close_matches(self):
        last=(DAY-dt.timedelta(days=1)).isoformat()
        old={"date":last,"open":"10","high":"10","low":"10","close":"10","amount":"2000"}
        close={"stamp":"20261203150201","open":"10","high":"10","low":"9.9","close":"10",
               "previous":"10","amount":"3000"}
        with patch.object(stock_details,"history",side_effect=[[old],[],[],[old],[],[]]):
            aligned=stock_details.financial_data(None,{"symbol":SYMBOL},DAY,{},close)
            split=stock_details.financial_data(None,{"symbol":SYMBOL},DAY,{},{**close,"previous":"20"})
        self.assertEqual(aligned["day"][-1][0],KEY)
        self.assertEqual(split["day"][-1][0],last)

    def test_upgraded_chart_cannot_be_overwritten_by_legacy_archive(self):
        old={"day":[["old"]],"movingAverages":{"day":{}}, "intraday":[["0931"]]}
        fresh={"adjustment":"2","day":[["new"]],"week":[],"year":[],
               "movingAverages":{"day":{"5":[11]}},"dailySource":"BaoStock"}
        result=merge_catalyst_detail(old,fresh)
        self.assertEqual((result["day"],result["intraday"],result["movingAverages"]),
                         (fresh["day"],old["intraday"],fresh["movingAverages"]))


if __name__ == "__main__":
    unittest.main()
