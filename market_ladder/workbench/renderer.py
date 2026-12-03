"""Archive JSON and single-file workbench rendering."""

import json

from market_ladder.paths import WEB_DIR
from market_ladder.review.details import detail_candidates
from market_ladder.review.lhb import KIND_LABELS, aliases_by_key, annotated_stocks, catalogue
from market_ladder.review.public import public_session
from market_ladder.watch.adjustments import read_pool

STYLES = ("base.css", "panels.css")
SCRIPTS = (
    "core.js", "overview.js", "industry-cloud.js", "stock-dialog.js", "stock-chart.js",
    "watch.js", "review.js", "catalyst.js", "workbench.js", "tape-chart.js", "start.js",
)


def read_asset(folder, name):
    return (WEB_DIR / folder / name).read_text(encoding="utf-8")


def script(source):
    return "<script>\n" + source + "\n</script>"


def render_page(db, excluded_codes, *, service=False):
    sessions = [json.loads(payload) for (payload,) in db.execute("SELECT payload FROM session ORDER BY day DESC")]
    public = [public_session(session, excluded_codes) for session in sessions]
    aliases = aliases_by_key(db)
    for session in public:
        annotated_stocks(session["seatBoard"], aliases)
        session["observation"] = read_pool(db, excluded_codes, source=session["date"])
        symbols = detail_candidates(session).keys()
        session["details"] = {symbol: json.loads(payload) for symbol, payload in db.execute(
            "SELECT symbol,payload FROM detail WHERE day=?", (session["date"],)
        ) if symbol in symbols}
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
