"""Versioned defaults for the post-close reason overlay and local review controls."""
from copy import deepcopy
import json
import math

from market_ladder.paths import CONFIG_DIR

DEFAULTS = {
    "lookback_trading_days": 5, "reason_separators": ["+", "＋", "、", "/", "；", ";"],
    "anomaly_batch_days": 3, "request_interval_seconds": 0.35, "page_size": 200,
    "max_summary_chars": 160, "max_timeline_items_offline": 80, "allow_manual_import": True,
    "board_type_labels": {"one_price": "一字", "t_board": "T字", "turnover": "换手", "unknown": "待核"},
    "board_flow_leaders": 5, "board_break_warning_pct": 40, "resonance_window_minutes": 10,
    "resonance_min_stocks": 3, "board_reason_leaders": 3, "one_price_weight": 0.5,
    "manual_import_max_bytes": 262144, "timeout_seconds": 8, "retries": 2,
    "backoff_seconds": 1, "backoff_cap_seconds": 8, "cooldown_seconds": 60, "max_cooldown_seconds": 86400,
}


def load_config(path=None):
    cfg = deepcopy(DEFAULTS)
    try:
        custom = json.loads((path or CONFIG_DIR / "review_reasons.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return cfg
    if not isinstance(custom, dict):
        return cfg
    for key, value in custom.items():
        default = cfg.get(key)
        if isinstance(default, bool):
            if type(value) is bool:
                cfg[key] = value
        elif isinstance(default, (int, float)) and type(value) in (int, float):
            if math.isfinite(value) and value >= 0 and (
                    value > 0 or key in {"retries", "request_interval_seconds", "one_price_weight"}):
                if not isinstance(default, int) or isinstance(value, int):
                    cfg[key] = value
        elif isinstance(default, list) and isinstance(value, list) and value and all(isinstance(s, str) and s for s in value):
            cfg[key] = value
        elif isinstance(default, dict) and isinstance(value, dict):
            default.update({k: v for k, v in value.items() if k in default and isinstance(v, str) and v})
    # Published protocol boundaries; user-tunable defaults live above.
    cfg["page_size"] = min(200, cfg["page_size"])
    cfg["anomaly_batch_days"] = min(3, cfg["anomaly_batch_days"])
    return cfg
