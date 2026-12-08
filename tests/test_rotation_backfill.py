import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from market_ladder.core.db import open_database
from market_ladder.review.rotation import rotation
from market_ladder.review.rotation_backfill import backfill, dated_quotes


class RotationBackfillTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.symbols = [f"sh60000{i}" for i in range(9)]
        self.quotes = {s: dict(name=s, close=11 if i<6 else 10, previous=10, amount=80e6)
                       for i, s in enumerate(self.symbols)}
        self.start = dt.date(2026, 12, 1)
        history = [(str(self.start-dt.timedelta(days=i)), s, 10, 10, 80e6, 2)
                   for i in range(1, 24) for s in self.symbols]
        with self.db:
            self.db.executemany("INSERT INTO market_daily_quotes(day,symbol,close,previous,amount,turnover) VALUES(?,?,?,?,?,?)", history)

    def session(self, offset, members):
        return dict(date=str(self.start+dt.timedelta(days=offset)), marketQuotes=self.quotes.copy(),
                    marketExpected=len(self.quotes), issues=[], risk={},
                    membership=[dict(kind="concept", name="测试", symbols=members)])

    def save(self, session):
        with self.db:
            self.db.execute("INSERT INTO session VALUES(?,?)", (session["date"],json.dumps(session)))

    def test_historical_members_and_live_signal_are_preserved_on_repeated_replay(self):
        old = self.session(0, self.symbols[:6])
        self.save(old)
        incomplete = self.session(1,self.symbols)
        incomplete["marketQuotes"] = {}
        self.save(incomplete)
        with self.db:
            self.db.executemany("INSERT INTO market_daily_quotes(day,symbol,close,previous,amount,turnover) VALUES(?,?,?,?,?,?)",
                                [(incomplete["date"], s, 10, 10, 80e6, 2) for s in self.symbols])
        new = self.session(2,self.symbols[3:])
        official = rotation(self.db, new, None)
        new["clusterRotation"] = official
        self.save(new)
        before = self.db.execute("SELECT payload FROM rotation_day WHERE day=?",(new["date"],)).fetchone()
        with patch("market_ladder.review.rotation_history.day_history", side_effect=AssertionError("unexpected fetch")):
            self.assertEqual(backfill(self.db,self.folder,connect=Mock),[old["date"],new["date"]])
        result = json.loads(self.db.execute("SELECT payload FROM session WHERE day=?",(new["date"],)).fetchone()[0])
        matrix = result["clusterRotation"]
        self.assertEqual(matrix["archivedDates"],[old["date"],new["date"]])
        self.assertEqual(matrix["clusters"][0]["state"],official["clusters"][0]["state"])
        cells = {r["day"]:r for r in matrix["clusters"][0]["history"]}
        self.assertAlmostEqual(cells[old["date"]]["excess"],0)
        self.assertAlmostEqual(cells[new["date"]]["excess"],-5)
        self.assertIsNone(cells[incomplete["date"]]["excess"])
        payload = json.loads(self.db.execute("SELECT payload FROM session WHERE day=?",(old["date"],)).fetchone()[0])
        old_matrix = payload.pop("clusterRotation")
        self.assertEqual(payload,old)
        self.assertEqual(old_matrix["origin"],"archive-replay")
        self.assertEqual(old_matrix["archivedDates"],[old["date"]])
        self.assertEqual({m["symbol"] for m in old_matrix["clusters"][0]["members"]},set(self.symbols[:6]))
        self.assertEqual(before,self.db.execute("SELECT payload FROM rotation_day WHERE day=?",(new["date"],)).fetchone())
        self.assertEqual(backfill(self.db,self.folder,connect=Mock(side_effect=AssertionError("should be offline"))),[])

    def test_missing_day_promotes_later_hit_and_carries_misses_across_retry(self):
        others = [f"sz00001{i}" for i in range(6)]
        with self.db:
            self.db.executemany("INSERT INTO market_daily_quotes(day,symbol,close,previous,amount,turnover) VALUES(?,?,?,?,?,?)", [
                (str(self.start-dt.timedelta(days=i)), s, 10, 10, 80e6, 2)
                for i in range(1,24) for s in others])
        old, new, later = [self.session(i,self.symbols[:6]) for i in range(3)]
        for session in (old,new,later):
            quotes = session["marketQuotes"]
            for symbol in others:
                quotes[symbol] = dict(name=symbol,close=10,previous=10,amount=80e6)
            for symbol in self.symbols[:6]:
                quotes[symbol] = dict(quotes[symbol],amount=160e6,
                                      close=9 if session is later else 11)
            session["marketExpected"] = len(quotes)
            if session is not old:
                session["clusterRotation"] = rotation(self.db,session,None)
            self.save(session)
        self.assertEqual(new["clusterRotation"]["clusters"][0]["state"],"潜伏异动")
        self.assertEqual(later["clusterRotation"]["clusters"][0]["state"],"观察")
        self.assertEqual(backfill(self.db,self.folder,through=old["date"],connect=Mock),
                         [s["date"] for s in (old,new,later)])
        for session, expected in [(new,(True,0)), (later,(True,1))]:
            row=json.loads(self.db.execute("SELECT payload FROM rotation_day WHERE day=?",(session["date"],)).fetchone()[0])
            stored=json.loads(self.db.execute("SELECT payload FROM session WHERE day=?",(session["date"],)).fetchone()[0])
            g=stored["clusterRotation"]["clusters"][0]
            self.assertEqual((g["confirmed"],g["misses"]),expected)
            self.assertEqual(g["state"],"承接确认")
            self.assertEqual({k:v for k,v in g.items() if k!="history"},row)
        self.assertAlmostEqual(g["excess3"],10)
        self.assertEqual(backfill(self.db,self.folder,connect=Mock),[])

    def test_supplement_requires_date_and_source_and_never_overrides_an_archived_quote(self):
        session = self.session(0,self.symbols)
        original = session["marketQuotes"].pop(self.symbols[0])
        file = self.folder / f"rotation-close-{session['date']}.json"
        extra = dict(day="2026-12-02",source="dated snapshot",quotes=self.quotes)
        file.write_text(json.dumps(extra))
        with self.assertRaises(ValueError):
            dated_quotes(session,self.folder)
        extra.update(day=session["date"],source="")
        file.write_text(json.dumps(extra))
        with self.assertRaises(ValueError):
            dated_quotes(session,self.folder)
        extra.update(source="dated snapshot",quotes={**self.quotes,self.symbols[1]:dict(original,close=99)})
        file.write_text(json.dumps(extra))
        restored=dated_quotes(session,self.folder)
        self.assertEqual(restored,self.quotes)
        self.assertNotIn(self.symbols[0],session["marketQuotes"])
