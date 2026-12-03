"""Load and merge missing individual stock details."""

import json
import subprocess
import sys

from market_ladder.review.details import CHART_ADJUSTMENT


def stock_detail_job(root, symbol, day):
    command = [sys.executable, "-m", "market_ladder", "stock-detail", symbol, day]
    try:
        run = subprocess.run(command, cwd=root, timeout=38, check=True,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        return json.loads(run.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def merge_catalyst_detail(archived, fetched, candidate=None):
    result = {**fetched, **{field: value for field, value in archived.items()
                           if value is not None and (value or not fetched.get(field))}}
    if fetched.get("adjustment") == CHART_ADJUSTMENT and archived.get("adjustment") != CHART_ADJUSTMENT:
        for field in ("day", "week", "year", "movingAverages", "dailySource", "adjustment"):
            result[field] = fetched[field]
    if candidate is None:
        return result
    notices = list(result.get("announcements") or [])
    urls = {notice.get("url") for notice in notices}
    for event in candidate.get("events", ()):
        if event["source"] == "cninfo" and event["url"] not in urls:
            notices.append({"kind": "notice", "title": event["title"], "date": event["published"],
                            "source": "巨潮资讯", "url": event["url"], "major": True})
            urls.add(event["url"])
    if notices or "announcements" in result:
        result["announcements"] = notices
    return result
