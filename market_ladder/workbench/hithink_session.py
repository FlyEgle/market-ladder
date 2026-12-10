"""Local Fuyao credential management. Never return, log or serialize the credential."""
import os
import time
from threading import Lock

from market_ladder.core.keychain import KeychainError
from market_ladder.feeds.hithink_reasons import Fuyao, POOL, SourceError, MESSAGES

KEY_ENV = "HITHINK_FINANCE_API_KEY"


class HithinkSession:
    def __init__(self, credentials):
        self.credentials = credentials
        self._lock, self._edit = Lock(), Lock()
        self._loaded, self._stored, self._memory = False, None, None
        self._checked, self._cooldown, self._retry = None, 0, 0

    def _resolve(self):
        # The environment works on headless hosts even when the keychain is unavailable.
        env = (os.getenv(KEY_ENV) or "").strip()
        if self._memory:
            return self._memory, "keychain" if self._memory == self._stored else "session"
        if env:
            return env, "environment"
        if self.credentials and not self._loaded and self._retry <= time.monotonic():
            try:
                self._stored = self.credentials.load()
                self._loaded, self._retry = True, 0
            except KeychainError:
                self._retry = time.monotonic() + 60
        return self._stored, "keychain" if self._stored else None

    def token(self):
        with self._lock:
            return self._resolve()[0]

    def status(self):
        with self._lock:
            key, source = self._resolve()
            state = self._checked or "configured" if key else "missing_key"
            message = MESSAGES.get(state, "扶摇密钥已加载，待验证")
            if not key and self._retry:
                message = "macOS 钥匙串暂不可用，可解锁后重试"
            return {"configured": bool(key), "source": source, "canRemember": self.credentials is not None,
                    "state": state, "message": message, "remembered": source == "keychain"}

    def connect(self, key=None, remember=True):
        if type(remember) is not bool or (key is not None and
                (not isinstance(key, str) or not key or not key.isascii() or
                 not key.isprintable() or any(c.isspace() for c in key))):
            return {"error": "请输入有效的扶摇 API 密钥"}, 400
        if not self._edit.acquire(blocking=False):
            return {"error": "正在验证扶摇授权"}, 409
        try:
            candidate = key or self.token()
            if not candidate:
                return {"state": "missing_key", "error": MESSAGES["missing_key"]}, 400
            api = Fuyao(candidate)
            try:
                if time.monotonic() < self._cooldown:
                    raise SourceError("rate_limited")
                # Omit date for the provider's default day. An empty pool is a valid permission probe.
                data = api.request(POOL, {"page": 1, "size": 1})
                if not isinstance(data.get("item"), list) or not isinstance(data.get("pagination"), dict):
                    raise SourceError("unavailable")
            except SourceError as exc:
                with self._lock:
                    if candidate == self._resolve()[0]:
                        self._checked = exc.state
                    if exc.state == "rate_limited":
                        self._cooldown = max(self._cooldown, api.cooldown)
                return {"state": exc.state, "error": MESSAGES[exc.state]}, {
                    "auth_required": 401, "permission_denied": 403, "rate_limited": 429}.get(exc.state, 503)
            with self._lock:
                if remember:
                    try:
                        if self.credentials is None:
                            raise KeychainError()
                        self.credentials.save(candidate)
                    except KeychainError:
                        return {"error": "密钥已验证，但钥匙串保存失败；可选择仅用于本次运行"}, 503
                    self._stored, self._loaded = candidate, True
                self._memory, self._checked = candidate, "ok"
            return self.status(), 200
        finally:
            self._edit.release()

    def forget(self):
        with self._edit, self._lock:
            try:
                if self.credentials:
                    self.credentials.forget()
            except KeychainError:
                return {"error": "钥匙串暂不可用，请解锁后重试"}, 503
            self._stored = self._memory = self._checked = None
            self._loaded, self._retry, self._cooldown = True, 0, 0
        current = self.status()
        if current["source"] == "environment":
            current["message"] = "本机保存的密钥已清除，环境变量配置仍生效"
        return current, 200
