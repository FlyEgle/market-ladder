"""Build the public views of archived sessions."""

from market_ladder.feeds.market import decimal, market_board, risky_name
from market_ladder.review.pulse import pct_change
from market_ladder.review.sectors import rank_groups


def public_seat_board(session, excluded_codes):
    market = session.get("marketQuotes") or session.get("observationQuotes", {})
    blocked = {symbol for symbol, evidence in session.get("risk", {}).items() if evidence["excluded"]}
    rows = []
    for code, entry in session.get("lhb", {}).items():
        symbol = ("sh" if code.startswith("6") else "sz") + code
        quote = market.get(symbol, {})
        name = quote.get("name") or entry.get("name") or code
        if not market_board(symbol) or code in excluded_codes or symbol in blocked or risky_name(name):
            continue
        report = (entry.get("reports") or [{}])[0]
        rows.append({"symbol": symbol, "code": code, "name": name, "market": market_board(symbol),
                     "close": float(value) if (value := decimal(quote.get("close"))) is not None else report.get("close"),
                     "change": pct_change(quote) if quote else report.get("change"),
                     "net": report.get("net"), "lhb": entry})
    return sorted(rows, key=lambda row: (row["net"] is None, -(row["net"] or 0), row["code"]))


def public_session(session, excluded_codes):
    stocks = [dict(row, groups=[]) for row in session["stocks"] if row["code"] not in excluded_codes]
    blocked = {symbol for symbol,evidence in session.get("risk", {}).items() if evidence["excluded"]}
    membership = [dict(group, symbols=[symbol for symbol in group["symbols"] if symbol[2:] not in excluded_codes and symbol not in blocked])
                  for group in session["membership"]]
    public = {key: item for key, item in session.items() if key not in ("membership", "observationQuotes", "marketQuotes", "lhb", "risk")}
    public["stocks"] = stocks
    public["seatBoard"] = public_seat_board(session, excluded_codes)
    public["groups"] = rank_groups(membership, stocks, {symbol: row for symbol,row in session.get("observationQuotes", {}).items() if symbol not in blocked})
    if session.get("schemaVersion", 1) < 2:
        public["issues"] = [*session["issues"], {"label": "旧版归档曾排除亏损股和科创板，覆盖待补", "count": None}]
    public["coverage"] = dict(session["coverage"], exclusionListSize=len(excluded_codes),
                              excludedArchivedHits=len(session["stocks"]) - len(stocks))
    return public
