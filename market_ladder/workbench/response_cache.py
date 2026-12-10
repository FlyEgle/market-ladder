"""Bounded HTTP representations and transactionally versioned renderer inputs."""
import gzip
import hashlib
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock

from market_ladder.workbench.renderer import SCRIPTS, STYLES
from market_ladder.review.reason_config import load_config
from market_ladder.paths import CONFIG_DIR

# Revisions cover the entire row, including same-size payload replacements.
# INSERT OR REPLACE also fires the INSERT trigger even with recursive_triggers off.
_DAY = {"session": "day", "detail": "day", "observation_pool": "source_day",
        "watch_adjustment": "target_day", "archive_quote_extras": "day",
        "market_daily_quotes": "day", "limit_radar_day": "day",
        "limit_radar_seat": "day", "intraday_limit_event": "day", "intraday_floor": "day",
        "limit_reason_day": "day", "limit_reason_meta": "day", "manual_theme_notes": "day"}
_GLOBAL = ("market_attention", "sprite_sessions", "lhb_seat", "lhb_seat_alias", "lhb_seat_record")


def install_versions(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS workbench_revision(
            scope TEXT, day TEXT, revision INTEGER NOT NULL, PRIMARY KEY(scope, day)) WITHOUT ROWID""")
        for table in (*_DAY, *_GLOBAL):
            column = _DAY.get(table)
            for operation, ref in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
                def bump(day):
                    return (f"INSERT INTO workbench_revision VALUES('{table}',{day},1) "
                            "ON CONFLICT(scope,day) DO UPDATE SET revision=revision+1;")
                day = f"{ref}.{column}" if column else "''"
                condition = ""
                trigger = f"wb_rev_{table}_{operation}"
                if table == "market_daily_quotes":
                    # Only compacted archives hydrate normalized quotes. Current
                    # sessions render exclusively from their archived payload.
                    condition = f" WHEN EXISTS(SELECT 1 FROM archive_quote_extras WHERE day={day})"
                    db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
                    trigger += "_compact"
                db.execute(f"CREATE TRIGGER IF NOT EXISTS {trigger} AFTER {operation} "
                           f"ON {table}{condition} BEGIN {bump(day)} END")
            if column:
                db.execute(f"CREATE TRIGGER IF NOT EXISTS wb_rev_{table}_move AFTER UPDATE OF {column} "
                           f"ON {table} WHEN NEW.{column} != OLD.{column} BEGIN {bump('OLD.'+column)} END")


def signature(path):
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except FileNotFoundError:
        return None


def revisions(db, day, scopes):
    marks = ",".join("?" for _ in scopes)
    return tuple(db.execute(f"SELECT scope,revision FROM workbench_revision WHERE day=? "
                            f"AND scope IN ({marks}) ORDER BY scope", (day, *scopes)))


def session_version(db, day, excluded, custom, web):
    home = day is None
    days = tuple(d for d, in db.execute("SELECT day FROM session ORDER BY day DESC")) if home else ()
    if home:
        day = days[0] if days else ""
    archive = db.execute("""SELECT json_extract(payload,'$.captured'), json_extract(payload,'$.publishComplete'),
                            json_extract(payload,'$.provisional') FROM session INDEXED BY session_archive_state
                            WHERE day=?""", (day,)).fetchone()
    target = db.execute("SELECT target_day,length(CAST(payload AS BLOB)) FROM observation_pool WHERE source_day=?",
                        (day,)).fetchone()
    details = db.execute("SELECT COUNT(*), MAX(rowid) FROM detail WHERE day=?", (day,)).fetchone()
    global_scopes = _GLOBAL if home else ("market_attention", "sprite_sessions", "lhb_seat_alias")
    assets = ()
    if home:
        files = [web/"templates"/n for n in ("index.html", "sprite_panel.html", "qualification_nav.html", "qualification_view.html", "reason_settings.html", "reason_import.html")]
        files += [web/"scripts"/n for n in (*SCRIPTS, "hydrate-session.js")]
        files += [web/"styles"/n for n in STYLES]
        assets = tuple(signature(path) for path in files)
    lookback = load_config()["lookback_trading_days"]
    # A correction to a prior session can change both its reason history and today's prior rotation state.
    window = tuple(d for d, in db.execute("SELECT day FROM session WHERE day<=? ORDER BY day DESC LIMIT ?",
                                           (day, max(lookback, 2))))
    history = tuple((d, revisions(db, d, ("session", "limit_reason_day", "limit_reason_meta", "manual_theme_notes",
                                          "archive_quote_extras", "market_daily_quotes"))) for d in window)
    board = revisions(db, day, ("limit_radar_day", "intraday_limit_event", "intraday_floor"))
    inputs = tuple(signature(CONFIG_DIR / f) for f in ("review_reasons.json", "qualification.json", "curated_baskets.json"))
    inputs += (signature(custom.parent / "qualification" / "observations.json"),)
    return (days, day, history, board, inputs, archive, details, revisions(db, day, ("session", "detail", "observation_pool", "market_daily_quotes",
                                           "archive_quote_extras")), target,
            revisions(db, target[0], ("watch_adjustment",)) if target else (),
            revisions(db, "", global_scopes), signature(excluded), signature(custom), assets)


class RadarMetadata:
    """Parse a radar payload at most once per committed revision, across readers."""
    def __init__(self):
        self.lock = Lock()
        self.rows = OrderedDict()

    def get(self, db, day, revision):
        key = (day, revision)
        with self.lock:
            if key not in self.rows:
                self.rows[key] = radar_header(db, day)
                if len(self.rows) > 64:
                    self.rows.popitem(last=False)
            self.rows.move_to_end(key)
            return self.rows[key]


def radar_header(db, day):
    return db.execute("""SELECT json_extract(payload,'$.updated'), length(CAST(payload AS BLOB)),
                         json_extract(payload,'$.groupQuoteArchive') FROM limit_radar_day WHERE day=?""",
                      (day,)).fetchone()


def radar_version(db, day, timeline, seats_open, memo=None):
    # Recent events are part of the non-timeline response as well.
    changes = revisions(db, day, ("limit_radar_day", "limit_radar_seat", "intraday_limit_event"))
    header = memo.get(db, day, dict(changes).get("limit_radar_day")) if memo else radar_header(db,day)
    events = db.execute("SELECT COUNT(*),MAX(rowid) FROM intraday_limit_event WHERE day=?",
                        (day,)).fetchone() if timeline else None
    return day, timeline, seats_open, changes, header, events


@dataclass(frozen=True)
class Packet:
    body: bytes
    mime: str
    etag: str

    @classmethod
    def make(cls, body, mime):
        return cls(body, mime, '"' + hashlib.sha256(body).hexdigest() + '"')


class ResponseCache:
    def __init__(self, limit=48, budget=32 << 20):
        self.lock = Lock()
        self.items = OrderedDict()
        self.epoch = self.size = 0
        self.limit, self.budget = limit, budget
        self.gates = [Lock() for _ in range(16)]

    def mutated(self):
        with self.lock:
            self.epoch += 1

    def get(self, key):
        with self.lock:
            packet = self.items.get(key)
            if packet is not None:
                self.items.move_to_end(key)
            return packet

    def put(self, key, packet):
        with self.lock:
            old = self.items.pop(key, None)
            if old:
                self.size -= len(old.body)
            self.items[key] = packet
            self.size += len(packet.body)
            while self.size > self.budget or len(self.items) > self.limit:
                self.size -= len(self.items.popitem(last=False)[1].body)

    def compressed(self, packet):
        key = ("gzip", packet.etag)
        cached = self.get(key)
        if cached is None:
            cached = Packet.make(gzip.compress(packet.body, compresslevel=1, mtime=0), packet.mime)
            self.put(key, cached)
        return cached


def accepts_gzip(header):
    for entry in header.lower().split(","):
        name, *options = entry.strip().split(";")
        if name.strip() == "gzip":
            try:
                return all(float(v.split("=", 1)[1]) > 0 for v in options if v.strip().startswith("q="))
            except ValueError:
                return False
    return False
