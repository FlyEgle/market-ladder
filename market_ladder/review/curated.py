"""Versioned, read-only industry research membership shipped with the workbench."""
import datetime as dt
import json
import logging

from market_ladder.feeds.market import market_board
from market_ladder.paths import CONFIG_DIR


CATALOG = CONFIG_DIR / "curated_baskets.json"
# Shared defaults preserve the original rotation universe, liquidity and coverage gates.
ROTATION_POLICY = {
    "minGroup": 6, "maxGroup": 250, "minCore": 5, "maxCore": 8,
    "minMeanAmount": 50_000_000, "minHistory": 20, "minCoverage": .8,
    "marketVolumeFloor": .5, "topFraction": .15, "minBreadth": .5,
    "minRelativeVolume": 1.2, "minVolumeRatio": 1.1, "maxTopShare": .55,
    "confirmationWindow": 3, "requiredHits": 2, "exitMisses": 2,
}


def eligible_group_size(size):
    return ROTATION_POLICY["minGroup"] <= size <= ROTATION_POLICY["maxGroup"]


def load_baskets(*, day=None, path=None, strict=False):
    """Load declared members only when the registry version was effective by day."""
    try:
        config = json.loads((path or CATALOG).read_text(encoding="utf-8"))
        roles = set(config["aggregation_roles"])
        result = {}
        for key, row in config["baskets"].items():
            version = dt.date.fromisoformat(row["members_version"]).isoformat()
            if day and version > str(day):
                continue
            members = {}
            for item in row["members"]:
                symbol = item["symbol"]
                if market_board(symbol) and symbol[2:] == item["code"]:
                    member = {k:item[k] for k in ("symbol","code","name","role","node")}
                    member["roleLabel"] = config.get("role_labels", {}).get(member["role"], member["role"])
                    member["nodeLabel"] = config.get("node_labels", {}).get(member["node"], member["node"])
                    members.setdefault(symbol, member)
            result[key] = dict(display_name=row["display_name"], members_version=version,
                               members=list(members.values()), aggregation_roles=roles)
        return result
    except (OSError, KeyError, TypeError, ValueError) as error:
        if strict:
            raise
        logging.getLogger("dashboard").warning("精选产业篮子配置无法读取 (%s)", type(error).__name__)
        return {}
