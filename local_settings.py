"""Private, atomic preferences for the local workbench."""

import fcntl
import json
import os
import tempfile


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
    with (directory / ".settings.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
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
