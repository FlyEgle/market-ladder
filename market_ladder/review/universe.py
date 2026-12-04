"""Check close coverage against the supported A-share boards."""

import datetime as dt
import json
from collections import Counter
from contextlib import suppress

from market_ladder.feeds.market import api_rows, connect_tdx, market_board

BOARDS = ("沪市主板", "深市主板", "创业板", "科创板")


class UniverseIncomplete(RuntimeError):
    pass


def board_counts(symbols):
    return Counter(board for symbol in symbols if (board := market_board(symbol)))


def quote_gaps(universe, quotes, ratio):
    total, covered = board_counts(universe), board_counts(quotes)
    return [f"{board} {covered[board]}/{count}" for board, count in total.items() if covered[board] < ratio * count]


def metadata(rows):
    return {symbol: row for row in rows if row.get("type") == "1" and
            market_board(symbol := str(row.get("code", "")).replace(".", ""))}


def active(basics, day):
    stamp = day.isoformat()
    return {symbol for symbol, row in basics.items() if row.get("status") == "1" and
            row.get("ipoDate") and row["ipoDate"] <= stamp and not row.get("outDate")}


def missing_boards(symbols, reference, day):
    current = board_counts(symbols)
    required = BOARDS if day >= dt.date(2020, 1, 1) else tuple(reference) or BOARDS[:2]
    return [board for board in required if current[board] < max(1, reference[board] * .90)]


def cached_rows(path):
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) and all(isinstance(row, dict) for row in rows) else []
    except (OSError, ValueError):
        return []


def tdx_symbols(directory, preferred):
    client, _ = connect_tdx(directory, preferred, quotes_only=True)
    if client is None:
        return set()
    try:
        return {symbol for market, prefix in ((0, "sz"), (1, "sh")) for code in client.stocks(market)["code"]
                if market_board(symbol := prefix + str(code))}
    finally:
        with suppress(Exception):
            client.close()


def verified_master(bs, directory, day, reference_symbols, preferred, *, historical=False):
    directory.mkdir(parents=True, exist_ok=True)
    cache = directory / f"bao-master-{day}.json"
    cached = metadata(cached_rows(cache))
    prior = {}
    reference = board_counts(reference_symbols)
    for path in sorted(directory.glob("bao-master-*.json"), reverse=True):
        if path.name >= cache.name:
            continue
        with suppress(ValueError):
            prior_day = dt.date.fromisoformat(path.stem.removeprefix("bao-master-"))
            previous = metadata(cached_rows(path))
            if not missing_boards(active(previous, prior_day), reference, prior_day):
                prior = previous
                reference |= board_counts(active(prior, prior_day))
                break
    if not missing_boards(active(cached, day), reference, day):
        return cached, None

    downloaded = {}
    with suppress(RuntimeError, OSError, ValueError):
        downloaded = metadata(api_rows(bs.query_stock_basic()))
    current = downloaded or cached
    current_symbols = active(current, day)
    if not missing_boards(current_symbols, reference, day):
        save_master(cache, current.values())
        return current, "BaoStock 股票名单已重新核验"

    corroborated = set()
    with suppress(RuntimeError, OSError, ValueError, KeyError):
        rows = api_rows(bs.query_all_stock(day=day.isoformat()))
        corroborated = {symbol for row in rows if market_board(symbol := row["code"].replace(".", ""))}
    source = "BaoStock 当日证券清单"
    if not historical and missing_boards(current_symbols | corroborated, reference, day):
        with suppress(RuntimeError, OSError, ValueError, KeyError):
            corroborated.update(tdx_symbols(directory, preferred))
            source += " / 通达信证券清单"
    repaired = {**current, **{symbol: prior[symbol] for symbol in corroborated - current.keys() if symbol in prior}}
    unknown = sorted(corroborated - repaired.keys())
    if len(unknown) <= 25:
        for symbol in unknown:
            with suppress(RuntimeError, OSError, ValueError):
                repaired.update(metadata(api_rows(bs.query_stock_basic(code=f"{symbol[:2]}.{symbol[2:]}"))))
    repaired_symbols = active(repaired, day)
    if gaps := missing_boards(repaired_symbols, reference, day):
        raise UniverseIncomplete("证券名单覆盖不足（" + "、".join(gaps) + "），保留已有归档")
    save_master(cache, repaired.values())
    return repaired, f"股票名单从 {source} 补核 {len(repaired_symbols - current_symbols)} 只"


def save_master(path, records):
    scratch = path.with_suffix(".tmp")
    scratch.write_text(json.dumps(list(records), ensure_ascii=False), encoding="utf-8")
    scratch.replace(path)
