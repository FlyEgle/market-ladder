"""Archive JSON and single-file workbench rendering."""

import json

from market_ladder.feeds.market import decimal
from market_ladder.paths import WEB_DIR
from market_ladder.review.details import detail_candidates
from market_ladder.review.lhb import KIND_LABELS, aliases_by_key, annotated_stocks, catalogue
from market_ladder.review.public import public_session
from market_ladder.watch.adjustments import read_pool
from market_ladder.watch.selector import amount_median

STYLES = ("base.css", "panels.css")
SCRIPTS = (
    "core.js", "overview.js", "industry-cloud.js", "stock-dialog.js", "stock-chart.js",
    "watch.js", "review.js", "catalyst.js", "personal.js", "workbench.js", "tape-chart.js", "limit-radar.js", "start.js",
)


def read_asset(folder, name):
    return (WEB_DIR / folder / name).read_text(encoding="utf-8")


def script(source):
    return "<script>\n" + source + "\n</script>"


def add_archived_front_activity(session, archive):
    market = archive.get("marketQuotes") or archive.get("observationQuotes", {})
    day = session["date"]
    dates = [bar[0] for bar in (session.get("pulse") or {}).get("index", {}).get("day", ())
             if bar and bar[0] <= day][-20:]
    for row in (session["observation"] or {}).get("stocks", ()):
        if row.get("primaryRole") != "前排连板" or row.get("volumeRatio") or row.get("activity"):
            continue
        symbol = row["symbol"]
        volume = decimal(market.get(symbol, {}).get("activity"))
        bars = [bar for bar in session["details"].get(symbol, {}).get("day", ())
                if len(bar) > 5 and bar[0] <= day][-20:]
        history = {bar[0]: {"amount": bar[5]} for bar in bars}
        final = decimal(row.get("amount"))
        if final and final > 0:
            history[day] = {"amount": final}
        typical = amount_median(history, dates or sorted(history)[-20:])
        if typical and typical > 0:
            row["medianAmount20"] = float(typical)
            if not volume and final and final > 0:
                volume = final / typical
        if volume and volume > 0:
            row.update(activity=float(volume), volumeRatio=float(volume))


def render_page(db, excluded_codes, *, service=False):
    sessions = [json.loads(payload) for (payload,) in db.execute("SELECT payload FROM session ORDER BY day DESC")]
    public = [public_session(session, excluded_codes) for session in sessions]
    aliases = aliases_by_key(db)
    for session, archive in zip(public, sessions):
        annotated_stocks(session["seatBoard"], aliases)
        session["observation"] = read_pool(db, excluded_codes, source=session["date"])
        symbols = detail_candidates(session).keys()
        session["details"] = {symbol: json.loads(payload) for symbol, payload in db.execute(
            "SELECT symbol,payload FROM detail WHERE day=?", (session["date"],)
        ) if symbol in symbols}
        add_archived_front_activity(session, archive)
    payload = json.dumps(public, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    seats = json.dumps({"kinds": KIND_LABELS, "rows": catalogue(db, excluded_codes)}, ensure_ascii=False,
                       separators=(",", ":")).replace("<", "\\u003c")
    template = (WEB_DIR / "templates/index.html").read_text(encoding="utf-8")
    styles = "\n".join(read_asset("styles", name) for name in STYLES)
    scripts = "\n".join(read_asset("scripts", name) for name in SCRIPTS)
    vendor = ('<script src="/vendor/lightweight-charts.js"></script>' if service
              else script(read_asset("vendor", "lightweight-charts.js")))
    panel = read_asset("templates", "sprite_panel.html") if service else ""
    return (template.replace("<!--STYLE-->", styles).replace("<!--CHART_LIBRARY-->", vendor)
            .replace("<!--SPRITE_VIEW-->", panel).replace("<!--SCRIPTS-->", script(scripts))
            .replace("<!--DATA-->", payload).replace("<!--SEAT_DATA-->", seats)
            .replace("<!--SERVED-->", "true" if service else "false"))


def render(db, output, excluded_codes):
    temporary = output.with_suffix(".html.tmp")
    temporary.write_text(render_page(db, excluded_codes), encoding="utf-8")
    temporary.replace(output)
