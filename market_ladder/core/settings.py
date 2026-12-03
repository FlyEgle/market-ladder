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
