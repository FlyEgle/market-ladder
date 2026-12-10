"""Archive JSON and single-file workbench rendering."""

import base64
import gzip
from market_ladder.core.fast_json import dumps_json_bytes, dumps_json_str, loads_json

from market_ladder.core.retention import decode_archive
from market_ladder.feeds.market import decimal
from market_ladder.paths import WEB_DIR
from market_ladder.review import board_review, reasons
from market_ladder.review.reason_config import load_config as reason_config
from market_ladder.review.qualification import report as qualification_report
from market_ladder.review.attention import attention_view
from market_ladder.review.details import detail_candidates
from market_ladder.review.lhb import KIND_LABELS, aliases_by_key, annotated_stocks, catalogue
from market_ladder.review.public import public_session
from market_ladder.watch.adjustments import read_pool
from market_ladder.watch.selector import amount_median

STYLES = ("base.css", "panels.css")
SCRIPTS = (
    "core.js", "board-review.js", "overview.js", "industry-cloud.js", "stock-dialog.js", "stock-chart.js",
    "directions.js", "watch.js", "review.js", "catalyst.js", "personal.js", "workbench.js", "tape-chart.js", "limit-radar.js", "start.js",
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


def render_session(db, day, excluded_codes, *, include_details=True, service=False):
    record = db.execute("SELECT payload FROM session WHERE day=?", (day,)).fetchone()
    if not record:
        return None
    archive = decode_archive(db, record[0])
    session = public_session(archive, excluded_codes)
    session["marketAttention"] = attention_view(db, day)
    annotated_stocks(session["seatBoard"], aliases_by_key(db))
    session["observation"] = read_pool(db, excluded_codes, source=day, adjusted=service)
    session["details"] = {}
    if include_details:
        wanted = detail_candidates(session)
        session["details"] = {symbol: loads_json(raw) for symbol, raw in db.execute(
            "SELECT symbol,payload FROM detail WHERE day=?", (day,)) if symbol in wanted}
    else:
        for row in (session["observation"] or {}).get("stocks", ()):
            if row.get("primaryRole") == "前排连板" and not (row.get("volumeRatio") or row.get("activity")):
                bars = db.execute("SELECT json_extract(payload,'$.day') FROM detail WHERE day=? AND symbol=?",
                                  (day, row["symbol"])).fetchone()
                if bars and bars[0]:
                    session["details"][row["symbol"]] = {"day": loads_json(bars[0])}
    cfg = reason_config()
    evidence = board_review.evidence_for(db)
    session["limitReasons"] = reasons.build(db, session, excluded_codes, cfg, service=service, archive=archive)
    session["boardReview"] = board_review.build(db, session, session["limitReasons"], excluded_codes,
                                              cfg, service=service, evidence=evidence)
    # Use technical evidence only. Personal confirmations stay in the private qualification endpoint.
    qualified = None
    if session["observation"] and evidence.get("days", {}).get(day):
        qualified = qualification_report(db, day, evidence=evidence)
    reasons.overlay_watch(session, session["limitReasons"], session["boardReview"], qualified)
    add_archived_front_activity(session, archive)
    if not include_details:
        session["details"] = {}
    return session


def render_page(db, excluded_codes, *, service=False):
    days = [r[0] for r in db.execute("SELECT day FROM session ORDER BY day DESC" + ("" if service else " LIMIT 10"))]
    public = []
    for index, day in enumerate(days):
        if service and index:
            public.append({"date": day, "_stub": True})
        else:
            public.append(render_session(db, day, excluded_codes, include_details=not service, service=service))
    if service and public:
        # The full current rotation matrix alone can exceed a megabyte. Preserve it
        # and the radar/seat reports inline while keeping historical sessions lazy.
        fields = ("limitReasons", "boardReview", "directionDiscovery", "clusterRotation", "limitRadar", "seatBoard", "capacity", "groups", "observation", "stocks")
        panels = {key: public[0][key] for key in fields if key in public[0]}
        encoded = dumps_json_bytes(panels)
        if len(encoded) > 256_000:
            for key in panels:
                del public[0][key]
            public[0]["_panelsGzip"] = base64.b64encode(gzip.compress(encoded, compresslevel=6, mtime=0)).decode("ascii")
    payload = dumps_json_str(public).replace("<", "\\u003c")
    seats = dumps_json_str({"kinds": KIND_LABELS, "rows": catalogue(db, excluded_codes)}).replace("<", "\\u003c")
    template = (WEB_DIR / "templates/index.html").read_text(encoding="utf-8")
    styles = "" if service else "\n".join(read_asset("styles", name) for name in STYLES)
    scripts = [read_asset("scripts", name) for name in SCRIPTS]
    if service:
        scripts.insert(1, read_asset("scripts", "hydrate-session.js"))
    bundle = "\n".join(scripts)
    app = '<script type="module">\n' + bundle + '\n</script>' if service else script(bundle)
    vendor = ('<script src="/vendor/lightweight-charts.js"></script>' if service
              else script(read_asset("vendor", "lightweight-charts.js")))
    panel = read_asset("templates", "sprite_panel.html") if service else ""
    return (template.replace("<!--STYLE-->", styles).replace("<!--CHART_LIBRARY-->", vendor)
            .replace("<!--PANEL_STYLE-->", '<link rel="stylesheet" href="/assets/base.css"><link rel="stylesheet" href="/assets/panels.css">' if service else "")
            .replace("<!--EXTENSIONS-->", '<div id="ops-settings"></div>' if service else "")
            .replace("<!--REASON_SETTINGS-->", read_asset("templates", "reason_settings.html") if service else "")
            .replace("<!--REASON_IMPORT-->", read_asset("templates", "reason_import.html") if service else "")
            .replace("<!--QUALIFICATION_NAV-->", read_asset("templates", "qualification_nav.html") if service else "")
            .replace("<!--QUALIFICATION_VIEW-->", read_asset("templates", "qualification_view.html") if service else "")
            .replace("<!--JUDGMENTS-->", '<details id="judgments-ledger" class="rotation-panel review-ledger"><summary>判断追踪与胜率复盘</summary><div id="judgments-content"></div></details>' if service else "")
            .replace("<!--REPLAY-->", '<details id="strategy-replay" class="rotation-panel"><summary>策略验证与信号回看</summary><div id="strategy-result" aria-live="polite"></div></details>' if service else "")
            .replace("<!--SPRITE_VIEW-->", panel).replace("<!--SCRIPTS-->", app)
            .replace("<!--DATA-->", payload).replace("<!--SEAT_DATA-->", seats)
            .replace("<!--SERVED-->", "true" if service else "false"))


def render(db, output, excluded_codes):
    temporary = output.with_suffix(".html.tmp")
    temporary.write_text(render_page(db, excluded_codes), encoding="utf-8")
    temporary.replace(output)
