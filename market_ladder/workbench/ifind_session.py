"""Keep iFinD authorization local and report provider health without exposing credentials."""

import datetime as dt
import os
import time
from threading import Lock

from market_ladder.core.keychain import KeychainError
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds.ifind import TOKEN_ENV, fetch_news


MESSAGES = {
    "missing": "iFinD 需要授权。请使用自己的同花顺账号取得 MCP 密钥，在本机连接。",
    "configured": "已加载 iFinD 密钥，等待核验。",
    "ok": "iFinD 热点资讯授权已验证。",
    "auth_required": "iFinD 授权无效或已过期，请重新登录同花顺取得密钥。",
    "permission_denied": "iFinD 拒绝访问，请检查该账号的热点资讯权限。",
    "rate_limited": "iFinD 正在限流，请等待冷却后重试。",
    "unavailable": "暂时无法连接 iFinD，请稍后重试。",
    "locked": "无法读取 macOS 钥匙串，请解锁后重试。",
}
FAILURES = {"auth_required", "permission_denied", "rate_limited", "unavailable"}


def outcome(state, reason):
    return "ok" if state == "ok" else reason if reason in FAILURES else "unavailable"


class IFindSession:
    def __init__(self, credentials):
        self.credentials = credentials
        self._state = Lock()
        self._edit = Lock()
        self._session = None
        self._stored = None
        self._loaded = False
        self._retry = 0
        self._checked = None
        self._started = dt.datetime.now(SHANGHAI).isoformat(timespec="seconds")
        self._save_warning = ""

    def _load(self):
        if self.credentials and not self._loaded and time.monotonic() >= self._retry:
            try:
                self._stored = self.credentials.load()
                self._loaded = True
                self._retry = 0
            except KeychainError:
                self._retry = time.monotonic() + 60
        return self._session or self._stored or (os.getenv(TOKEN_ENV) or "").strip() or None

    def token(self):
        with self._state:
            return self._load()

    def verify_restored(self, db):
        """Probe once at launch, off the HTTP thread. Respect the provider's rate-limit window."""
        if not self.token():
            return
        row = db.execute("""SELECT max(json_extract(payload,'$.retryAt')) FROM catalyst_scan
                            WHERE source='ifind' AND json_extract(payload,'$.reason')='rate_limited'""").fetchone()
        now = dt.datetime.now(SHANGHAI).isoformat(timespec="seconds")
        if row and row[0] and row[0] > now:
            with self._state:
                if not self._checked:
                    self._checked = (now, "rate_limited")
            return
        self.connect(None, False)

    def status(self, db):
        row = db.execute("""SELECT stamp,state,json_extract(payload,'$.reason') FROM catalyst_scan
                            WHERE source='ifind' ORDER BY stamp DESC LIMIT 1""").fetchone()
        with self._state:
            token = self._load()
            check = self._checked
            if row and (not check or row[0] > check[0]):
                # An old successful scan does not authenticate the credentials of a new process.
                if row[0] >= self._started or row[1] == "error":
                    check = (row[0], outcome(row[1], row[2]))
            state = (check[1] if check else "configured") if token else ("locked" if self._retry else "missing")
            remembered = bool(token and token == self._stored)
            return {"state": state, "message": " ".join(filter(None, (MESSAGES[state], self._save_warning))),
                    "configured": bool(token), "remembered": remembered,
                    "canRemember": self.credentials is not None,
                    "notice": bool(self._save_warning) or state not in ("ok", "configured"),
                    "checkedAt": check[0] if token and check else None}

    def connect(self, token, remember):
        if not isinstance(remember, bool):
            return {"error": "请选择是否保存到本机"}, 400
        if token is not None and (not isinstance(token, str) or not 20 <= len(token) <= 3000
                or not token.isascii() or not token.isprintable() or any(c.isspace() for c in token)):
            return {"error": "请填写有效的 iFinD 官方 MCP 密钥"}, 400
        if not self._edit.acquire(blocking=False):
            return {"error": "正在验证 iFinD，请稍候"}, 409
        try:
            existing = self.token()
            candidate = token or existing
            if not candidate:
                return {"error": MESSAGES["missing"]}, 400
            result = fetch_news(candidate)
            state = outcome(result["state"], result.get("reason"))
            stamp = dt.datetime.now(SHANGHAI).isoformat(timespec="seconds")
            with self._state:
                if state != "ok":
                    if candidate == existing:
                        self._checked = (stamp, state)
                    return {"error": MESSAGES[state], "state": state}, {
                        "auth_required": 401, "permission_denied": 403, "rate_limited": 429}.get(state, 503)
                self._session = candidate
                self._checked = (stamp, "ok")
                self._save_warning = ""
                if remember and self._stored != candidate:
                    try:
                        if self.credentials is None:
                            raise KeychainError()
                        self.credentials.save(candidate)
                        self._stored, self._loaded, self._retry = candidate, True, 0
                    except KeychainError:
                        self._save_warning = "iFinD 已连接，本次未能保存密钥。请检查本机钥匙串后再保存。"
                saved = self._stored == candidate
                return {"configured": True, "remembered": saved,
                        "message": self._save_warning or ("已验证并保存到本机钥匙串。" if saved else "已验证，本次运行可用。")}, 200
        finally:
            self._edit.release()

    def forget(self):
        with self._edit, self._state:
            if self.credentials:
                try:
                    self.credentials.forget()
                except KeychainError:
                    return {"error": "钥匙串暂不可用，未能移除密钥。请解锁后重试。"}, 503
            self._session = self._stored = self._checked = None
            self._loaded, self._retry, self._save_warning = True, 0, ""
            message = "已清除本机保存及本次输入的 iFinD 密钥。"
            if (os.getenv(TOKEN_ENV) or "").strip():
                message += "当前仍使用环境变量中的授权。"
            return {"message": message}, 200
