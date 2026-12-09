"""Local unadjusted market closes. Backfill only the missing history of selected core stocks."""
import datetime as dt
import json
import math
from collections import defaultdict
from itertools import chain, islice
from statistics import median

from market_ladder.feeds.market import day_history, market_board, risky_name


def finite(value):
    try:
        n = float(value)
    except (TypeError,ValueError,OverflowError):
        return None
    return n if math.isfinite(n) else None


COLUMNS = "day,symbol,close,previous,amount,turnover,open,low,upper"
INSERT_QUOTES = f"INSERT INTO market_daily_quotes({COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?)"
_DAILY_FIELDS = COLUMNS.split(",")[2:]
REPLACE_CHANGED = INSERT_QUOTES + " ON CONFLICT(day,symbol) DO UPDATE SET " + ", ".join(
    f"{field}=excluded.{field}" for field in _DAILY_FIELDS
) + " WHERE " + " OR ".join(f"{field} IS NOT excluded.{field}" for field in _DAILY_FIELDS)
FILL_QUOTES = INSERT_QUOTES + """ ON CONFLICT(day,symbol) DO UPDATE SET
    open=COALESCE(market_daily_quotes.open,excluded.open), low=COALESCE(market_daily_quotes.low,excluded.low),
    upper=COALESCE(market_daily_quotes.upper,excluded.upper)
    WHERE (market_daily_quotes.open IS NULL AND excluded.open IS NOT NULL)
       OR (market_daily_quotes.low IS NULL AND excluded.low IS NOT NULL)
       OR (market_daily_quotes.upper IS NULL AND excluded.upper IS NOT NULL)"""


def quote_rows(day, quotes, observations=None):
    for symbol,q in quotes.items():
        close,prev,cash,turn = (finite(q.get(k)) for k in ("close","previous","amount","turnover"))
        if market_board(symbol) and close and prev and cash and min(close,prev,cash)>0:
            other = (observations or {}).get(symbol, {})
            prices = [finite(q.get(k)) or finite(other.get(k)) for k in ("open","low","upper")]
            yield day,symbol,close,prev,cash,turn if turn is not None and turn>=0 else None, *(
                n if n is not None and n>0 else None for n in prices)


def insert_quote_batches(db, statement, values):
    # Stay below SQLite's legacy 999-variable limit (9 columns per row).
    # Bind the same rows in the same transaction, with fewer Python/SQLite calls.
    rows = iter(values)
    while batch := list(islice(rows, 100)):
        sql = statement.replace("VALUES(?,?,?,?,?,?,?,?,?)",
                                "VALUES" + ",".join(["(?,?,?,?,?,?,?,?,?)"] * len(batch)))
        db.execute(sql, tuple(chain.from_iterable(batch)))


def store_closes(db, day, quotes, observations=None):
    if not quotes:
        return
    # Preserve full-day replacement semantics while avoiding delete/reinsert of
    # thousands of identical closes on every provisional/final archive refresh.
    rows = list(quote_rows(day, quotes, observations))
    symbols = {row[1] for row in rows}
    # Acquire the same write transaction as the former DELETE before reading keys.
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    previous = db.execute("SELECT symbol FROM market_daily_quotes WHERE day=?", (day,))
    removed = [(day, symbol) for symbol, in previous if symbol not in symbols]
    db.executemany("DELETE FROM market_daily_quotes WHERE day=? AND symbol=?", removed)
    insert_quote_batches(db, REPLACE_CHANGED, rows)


def seed_local_history(db, day):
    # Existing full-market snapshots take precedence over any single-stock backfills.
    complete = set()
    sources = db.execute("""SELECT day,json_extract(payload,'$.marketQuotes'),json_extract(payload,'$.marketExpected'),json_extract(payload,'$.observationQuotes')
        FROM session WHERE day<? ORDER BY day DESC LIMIT 25""",(day,))
    for stamp,raw,expected,observed in sources:
        if not raw:
            continue
        quotes = json.loads(raw)
        if expected and len(quotes) >= .95 * expected:
            complete.add(stamp)
        stored = {r[0]:r[1:] for r in db.execute(
            "SELECT symbol,close,previous,amount,turnover,open,low,upper FROM market_daily_quotes WHERE day=?", (stamp,))}
        changes = []
        for row in quote_rows(stamp,quotes,json.loads(observed or "{}")):
            old = stored.get(row[1])
            if old:
                row = (*row[:6], *(new if new is not None else prev for new,prev in zip(row[6:],old[4:])))
            if row[2:] != old:
                changes.append(row)
        if changes:
            with db:
                insert_quote_batches(db, INSERT_QUOTES.replace("INSERT INTO","INSERT OR REPLACE INTO"), changes)
    return complete


def recent_dates(db, day):
    return [r[0] for r in reversed(db.execute(
        "SELECT DISTINCT day FROM market_daily_quotes WHERE day<=? ORDER BY day DESC LIMIT 26",(day,)).fetchall())]


def cached(db, dates):
    history = defaultdict(dict)
    if dates:
        for day,s,c,p,a in db.execute("""SELECT day,symbol,close,previous,amount FROM market_daily_quotes
                WHERE day BETWEEN ? AND ? ORDER BY day""",(dates[0],dates[-1])):
            history[s][day] = (c,p,a)
    return history


def fill_core(db, bs, day, symbols, attempted, errors):
    end = dt.date.fromisoformat(day)-dt.timedelta(days=1)
    start = end-dt.timedelta(days=45)
    changed = False
    failures = 0
    for s in sorted(symbols-attempted):
        attempted.add(s)
        try:
            rows = day_history(bs,s,start,end)
        except (OSError,RuntimeError,ValueError):
            errors.append(s)
            failures += 1
            if failures >= 3:
                break
            continue
        failures = 0
        quotes = []
        for d in sorted(rows or {})[-25:]:
            r = rows[d]
            if isinstance(r, dict) and start.isoformat() <= d <= end.isoformat() and r.get("tradestatus") == "1":
                quotes.extend(quote_rows(d, {s: {"close": r.get("close"), "previous": r.get("preclose"),
                                                "amount": r.get("amount"), "turnover": r.get("turn"), "open":r.get("open"), "low":r.get("low")}}))
        if quotes:
            with db:
                db.executemany(FILL_QUOTES,quotes)
            changed = True
    return changed


def eligible_universe(session, excluded):
    return {s:q for s,q in (session.get("marketQuotes") or {}).items()
            if market_board(s) and s[2:] not in excluded and not risky_name(q.get("name"))
            and not session.get("risk",{}).get(s,{}).get("excluded")}


def top_share(returns, extra_amounts):
    """Concentration of positive returns or incremental turnover, whichever is greater."""
    shares = []
    for values in (returns, extra_amounts):
        positive = [v for v in values if v > 0]
        if positive:
            shares.append(max(positive) / sum(positive))
    return max(shares, default=None)


def profiles(day, dates, history, universe):
    result = {}
    for s,q in universe.items():
        series = history.get(s,{})
        if day not in series:
            continue
        close,prev,cash = series[day]
        # Use dated windows, so a suspended security cannot import stale months into MA20.
        past = [series[d] for d in dates[-21:-1] if d in series]
        current = [series[d] for d in dates[-20:] if d in series]
        typical = median(r[2] for r in past) if past else None
        mean = sum(r[2] for r in current)/len(current)
        ma = None
        if len(current)==20:
            # Chain observed day returns onto today's price scale across ex-rights dates.
            scaled, total = close, 0
            for c,p,_ in reversed(current):
                total += scaled
                scaled *= p/c
            ma = total/20
        result[s] = dict(symbol=s,code=s[2:],name=q.get("name") or s,close=close,previous=prev,amount=cash,
                         change=100*(close/prev-1),meanAmount20=mean,medianAmount20=typical,historyDays=len(past),
                         volRatio=cash/typical if typical else None,ma20=ma,aboveMA20=close>=ma if ma else None)
    return result
