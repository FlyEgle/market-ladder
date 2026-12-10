"""Store application credentials in the user's default macOS Keychain."""

from contextlib import contextmanager
from ctypes import CDLL, POINTER, byref, c_char_p, c_int32, c_uint32, c_void_p, string_at
import sys

NOT_FOUND = -25300
DUPLICATE = -25299


class KeychainError(RuntimeError):
    pass


class MacKeychain:
    def __init__(self, service="com.market-ladder.deepseek", account="api-key"):
        self.service = service.encode()
        self.account = account.encode()
        self.security = CDLL("/System/Library/Frameworks/Security.framework/Security")
        foundation = CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        key = c_void_p
        size = c_uint32
        self.default = self.function("SecKeychainCopyDefault", POINTER(key))
        self.find = self.function("SecKeychainFindGenericPassword", key, size, c_char_p, size, c_char_p,
                                  POINTER(size), POINTER(key), POINTER(key))
        self.add = self.function("SecKeychainAddGenericPassword", key, size, c_char_p, size, c_char_p,
                                 size, c_char_p, POINTER(key))
        self.replace = self.function("SecKeychainItemModifyAttributesAndData", key, key, size, c_char_p)
        self.delete = self.function("SecKeychainItemDelete", key)
        self.free = self.function("SecKeychainItemFreeContent", key, key)
        self.release = foundation.CFRelease
        self.release.argtypes = [key]
        self.release.restype = None

    def function(self, name, *types):
        fn = getattr(self.security, name)
        fn.argtypes = list(types)
        fn.restype = c_int32
        return fn

    @staticmethod
    def check(status):
        if status:
            raise KeychainError("macOS 钥匙串暂不可用")

    @contextmanager
    def default_keychain(self):
        keychain = c_void_p()
        self.check(self.default(byref(keychain)))
        try:
            yield keychain
        finally:
            self.release(keychain)

    def identity(self, keychain):
        return keychain, len(self.service), self.service, len(self.account), self.account

    def load(self):
        with self.default_keychain() as keychain:
            length, secret = c_uint32(), c_void_p()
            status = self.find(*self.identity(keychain), byref(length), byref(secret), None)
            if status == NOT_FOUND:
                return None
            self.check(status)
            try:
                return string_at(secret, length.value).decode("utf-8")
            except UnicodeError:
                raise KeychainError("钥匙串中的密钥格式无效") from None
            finally:
                self.free(None, secret)

    def save(self, token):
        secret = token.encode("utf-8")
        with self.default_keychain() as keychain:
            identity = self.identity(keychain)
            status = self.add(*identity, len(secret), secret, None)
            if status != DUPLICATE:
                self.check(status)
                return
            item = c_void_p()
            self.check(self.find(*identity, None, None, byref(item)))
            try:
                self.check(self.replace(item, None, len(secret), secret))
            finally:
                self.release(item)

    def forget(self):
        with self.default_keychain() as keychain:
            item = c_void_p()
            status = self.find(*self.identity(keychain), None, None, byref(item))
            if status == NOT_FOUND:
                return
            self.check(status)
            try:
                deleted = self.delete(item)
                if deleted != NOT_FOUND:
                    self.check(deleted)
            finally:
                self.release(item)


def app_keychain(service):
    if sys.platform == "darwin":
        try:
            return MacKeychain(service=service)
        except (OSError, AttributeError):
            pass
    return None


def deepseek_keychain():
    return app_keychain("com.market-ladder.deepseek")


def ifind_keychain():
    return app_keychain("com.market-ladder.ifind")


def hithink_keychain():
    return app_keychain("com.market-ladder.hithink")
