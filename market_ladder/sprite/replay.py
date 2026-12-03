"""Historical minute and snapshot replay."""

import datetime as dt
import json
import logging

from market_ladder.core.models import IndexQuote, Snapshot
from market_ladder.core.time_utils import SHANGHAI, bar_segment
from market_ladder.sprite.engine import Tape, baseline, signal, slow_signal
from market_ladder.sprite.resonance import IndexTape, SectorTape
from market_ladder.sprite.store import LIVE_SLOTS, dates_before, history, read_auction, references

LOG = logging.getLogger("sprite")


def replay(db, args, pool):
    dates = dates_before(db, args.day.isoformat())
    report = {"targetDate": args.day.isoformat(), "poolSourceDate": pool["sourceDate"], "poolSize": len(pool["stocks"])}
    for width, count in ((1, 30), (5, 60)):
        required = LIVE_SLOTS if width == 1 else {slot for slot in LIVE_SLOTS if slot % 5 == 0}
        evaluation = dates[-count:]
        previous = dates[-(count + 20):]
        hits, stock_days, sources = [], set(), set()
        for stock in pool["stocks"]:
            symbol = stock["symbol"]
            if not previous:
                continue
            logs = history(db, symbol, width, previous[0], previous[-1])
            for day in evaluation:
                if not required <= logs.get(day, {}).keys():
                    continue
                per_min, per_window = baseline(logs, [date for date in previous if date < day], width=width)
                if not per_min:
                    continue
                stock_days.add((symbol, day))
                total_cash = total_shares = 0
                recent = []
                last_signal = {}
                date = dt.date.fromisoformat(day)
                for slot, bar in logs[day].items():
                    sources.add(bar.source)
                    total_cash += bar.amount
                    total_shares += bar.shares or 0
                    recent = (recent + [bar])[-5:]
                    if not bar_segment(slot) or not total_shares or slot <= 575:
                        continue
                    stamp = dt.datetime.combine(date, dt.time(slot // 60, slot % 60), SHANGHAI).timestamp()
                    # Use an observed close for the minute replay. Only the
                    # archived tick stream has true 60-second peak/anchor data.
                    point = Snapshot(symbol, stamp, bar.close, total_cash, total_shares, float("inf"), bar.source)
                    candidate = None
                    if width == 1:
                        candidate = slow_signal(point, recent, per_min, per_window)
                    elif ((expected := per_min.get(slot, 0)) > 0 and bar.amount >= max(10_000_000, 2 * expected)
                          and bar.close / bar.open - 1 >= .015 and bar.close >= (bar.low + bar.high) / 2
                          and bar.close >= point.vwap):
                        candidate = signal("5分钟回放近似", point, bar.amount, expected, bar.close / bar.open - 1)
                    if candidate and stamp - last_signal.get(candidate["kind"], 0) >= 300:
                        hits.append(candidate)
                        last_signal[candidate["kind"]] = stamp
        report[f"{width}m"] = {"requestedDays": count, "sampleDays": len({day for _, day in stock_days}),
                               "stockDays": len(stock_days), "coveredStocks": len({symbol for symbol, _ in stock_days}),
                               "events": hits, "sources": sorted(sources)}

    ref, _ = references(db, [row["symbol"] for row in pool["stocks"]], args.day.isoformat())
    tape = Tape(pool["stocks"], ref)
    ticks = db.execute("""SELECT symbol,stamp,price,amount,shares,upper,source FROM sprite_ticks
                         WHERE day=? ORDER BY stamp,symbol""", (args.day.isoformat(),))
    index_tape = IndexTape()
    sector_tape = SectorTape(pool["sectors"])
    index_rows = db.execute("SELECT stamp,price,amount,reference,source FROM sprite_index WHERE day=? ORDER BY stamp",
                            (args.day.isoformat(),)).fetchall()
    index_ticks = iter(index_rows)
    index_row = next(index_ticks, None)
    count = 0
    hits = []
    for row in ticks:
        if row[0] not in tape.stocks:
            continue
        while index_row is not None and index_row[0] <= row[1]:
            index_tape.ingest(IndexQuote(*index_row))
            index_row = next(index_ticks, None)
        count += 1
        _, events = tape.ingest(Snapshot(*row))
        for event in events:
            current_index = index_tape.state
            if current_index.get("resonant") and event["time"] - current_index["time"] <= 12:
                event["indexResonance"] = True
            hits.append(event)
            hits.extend(sector_tape.ingest(event))
    report["snapshot"] = {"ticks": count, "indexTicks":len(index_rows), "events": hits,
                          "withMinuteBaseline": sum(bool(item[0]) for item in ref.values())}
    report["auction"] = read_auction(db, args.day.isoformat())
    report["limitations"] = ["历史回放使用当前观察池成分，存在选样偏差",
                             "样本覆盖率以行情完整的个股交易日统计",
                             "1 分钟回放验证慢轨，腾讯分时的区间高低价由相邻采样近似",
                             "5 分钟回放用固定 5 分钟 K 线，无法验证至少 3 根 1 分钟线达标",
                             "60 秒快轨以真实高频快照回放，历史没有快照的日期无法复原"]
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    LOG.info("回放 1 分钟覆盖 %s 天，5 分钟覆盖 %s 天（%s 个股日，%s 命中），快照 %s 条",
             report["1m"]["sampleDays"], report["5m"]["sampleDays"], report["5m"]["stockDays"],
             len(report["5m"]["events"]), count)
