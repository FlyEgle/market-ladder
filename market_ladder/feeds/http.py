"""HTTP JSON and JSONP requests shared by the chart and disclosure feeds."""

import json

import requests


def http_json(url, params, referer, *, callback=None):
    with requests.Session() as http:
        response = http.get(url, params=params, timeout=(4, 7),
                            headers={"Referer": referer, "User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
        if callback:
            raw = response.text.strip().rstrip(";")
            prefix = callback + "("
            if not raw.startswith(prefix) or not raw.endswith(")"):
                raise ValueError("资讯返回格式异常")
            return json.loads(raw[len(prefix):-1])
        return response.json()
