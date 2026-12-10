"""Private, atomic preferences for the local workbench."""

import re
import json
import os
import tempfile

from market_ladder.core.locks import database_lock


def read_settings(db_path):
    path = db_path.parent / "feishu.local.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("本地配置应为 JSON 对象")
    return data


def save_settings(db_path, changes):
    directory = db_path.parent
    directory.mkdir(parents=True, exist_ok=True)
    with database_lock(db_path, "settings", blocking=True):
        data = {**read_settings(db_path), **changes}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as out:
            try:
                json.dump(data, out, ensure_ascii=False, indent=2)
                out.flush()
                os.replace(out.name, directory / "feishu.local.json")
            finally:
                if os.path.exists(out.name):
                    os.unlink(out.name)
    return data


def read_excluded_codes(path):
    codes = set()
    for lineno, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        code = line.partition("#")[0].strip()
        if not code:
            continue
        if not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError(f"{path.name} 第 {lineno} 行应为六位证券代码：{code!r}")
        codes.add(code)
    return frozenset(codes)


def security_code(value):
    from market_ladder.feeds.market import market_board
    if isinstance(value, str) and re.fullmatch(r"[0-9]{6}", value):
        if market_board(("sh" if value.startswith("6") else "sz") + value):
            return value
    raise ValueError("请输入沪深主板、创业板或科创板的六位股票代码")


def replace_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as file:
        try:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
            os.replace(file.name, path)
        finally:
            if os.path.exists(file.name):
                os.unlink(file.name)


def excluded_stocks(db, db_path, path, change=None):
    if change is not None:
        code = security_code(change.get("code"))
        action = change.get("action")
        if action not in ("add", "remove"):
            raise ValueError("请选择添加或移出")
        with database_lock(db_path, "settings", blocking=True):
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
            if action == "add" and code not in read_excluded_codes(path):
                end = "" if not lines or lines[-1].endswith("\n") else "\n"
                replace_text(path, "".join(lines) + end + code + "\n")
            elif action == "remove":
                kept = []
                for line in lines:
                    head, sep, tail = line.partition("#")
                    if head.lstrip("\ufeff").strip() != code:
                        kept.append(line)
                    elif sep:
                        kept.append(sep + tail)
                replace_text(path, "".join(kept))
    codes = sorted(read_excluded_codes(path))
    row = db.execute("SELECT json_extract(payload,'$.marketQuotes') FROM session ORDER BY day DESC LIMIT 1").fetchone()
    quotes = json.loads(row[0]) if row and row[0] else {}
    return {"stocks":[{"code":c,"name":quotes.get(("sh" if c.startswith("6") else "sz")+c,{}).get("name")} for c in codes]}


def cluster_rule(body):
    name = body.get("name")
    if not isinstance(name,str) or not 1<=len(name.strip())<=80:
        raise ValueError("产业簇名称须为 1–80 个字符")
    words, codes = body.get("keywords"), body.get("symbols")
    if not isinstance(words,list) or not all(isinstance(w,str) and 0<len(w.strip())<=80 for w in words):
        raise ValueError("关键词须为非空字符串数组")
    if not isinstance(codes,list):
        raise ValueError("核心代码须为六位代码数组")
    return {"name":name.strip(),"keywords":list(dict.fromkeys(w.strip() for w in words)),
            "symbols":list(dict.fromkeys(security_code(c) for c in codes))}


def custom_clusters(db, db_path, excluded, body=None):
    from market_ladder.review.curated import eligible_group_size
    from market_ladder.review.rotation import cluster_symbols, groups_for
    from market_ladder.review.rotation_history import eligible_universe
    path = db_path.with_name("custom_clusters.local.json")
    def load():
        if not path.exists():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        rules = data.get("clusters") if isinstance(data,dict) else None
        if not isinstance(rules,list) or not all(isinstance(r,dict) and isinstance(r.get("symbols",[]),list) for r in rules):
            raise ValueError("本地产业簇配置格式无效")
        # The rotation reader also accepts exchange-prefixed codes in older local files.
        return [cluster_rule({**r,"symbols":[str(s).lower().removeprefix("sh").removeprefix("sz")
                                              for s in r.get("symbols",[])],"keywords":r.get("keywords",[])}) for r in rules]
    preview = None
    if body is None:
        rules = load()
    else:
        action = body.get("action")
        if action not in ("save","delete","preview"):
            raise ValueError("请选择保存、预览或删除")
        rule = cluster_rule({**body,"keywords":[],"symbols":[]} if action=="delete" else body)
        if action=="preview":
            rules, preview = [], rule
        else:
            with database_lock(db_path, "settings", blocking=True):
                rules = load()
                original = body.get("originalName",rule["name"]) if action=="save" else rule["name"]
                if original!=rule["name"] and any(r["name"]==rule["name"] for r in rules):
                    raise ValueError("该产业簇名称已存在")
                rules = [r for r in rules if r["name"] != original]
                if action=="save":
                    rules.append(rule)
                replace_text(path,json.dumps({"clusters":rules},ensure_ascii=False,indent=2)+"\n")
    row = db.execute("""SELECT day,json_extract(payload,'$.membership'),json_extract(payload,'$.marketQuotes'),
        json_extract(payload,'$.risk') FROM session ORDER BY day DESC LIMIT 1""").fetchone()
    archive = {"membership":json.loads(row[1] or "[]"),"marketQuotes":json.loads(row[2] or "{}"),
               "risk":json.loads(row[3] or "{}")} if row else {}
    allowed = eligible_universe(archive,excluded)
    standard = groups_for(archive, curated={}).values()
    def describe(rule):
        matches = cluster_symbols(archive,standard,rule["keywords"],rule["symbols"])
        return {**rule,"matched":len(matches.intersection(allowed)),"eligibleSize":eligible_group_size(len(matches))}
    return {"day":row[0] if row else None,"clusters":[describe(r) for r in rules],
            "preview":describe(preview) if preview else None}
