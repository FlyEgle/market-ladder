"""Read calendar and qualification data in an isolated BaoStock process."""

import datetime as dt
import json
import sys
from contextlib import redirect_stdout, suppress

from market_ladder.catalyst.funnel import historical_inputs
from market_ladder.catalyst.pipeline import SCAN_ERRORS, calendar
from market_ladder.feeds.market import bao_connection, day_history, market_board


def main():
    payload = json.load(sys.stdin)
    now = dt.date.fromisoformat(payload["date"])
    archive = dt.date.fromisoformat(payload["archive"])
    histories, dates = {}, []
    with redirect_stdout(sys.stderr):
        bs = None
        try:
            bs = bao_connection()
            dates = calendar(bs, now)
            sessions = [day for day in dates if day <= archive.isoformat()][-65:]
            if len(sessions) >= 20:
                first = dt.date.fromisoformat(sessions[0])
                for symbol in payload["symbols"][:8]:
                    if market_board(symbol):
                        with suppress(*SCAN_ERRORS):
                            history = historical_inputs(day_history(bs,symbol,first,archive),sessions,symbol)
                            if history:
                                histories[symbol] = history
        except SCAN_ERRORS:
            pass
        finally:
            if bs:
                with suppress(*SCAN_ERRORS, AttributeError):
                    bs.logout()
    print(json.dumps({"dates":dates,"history":histories}, ensure_ascii=False))


if __name__ == "__main__":
    main()
