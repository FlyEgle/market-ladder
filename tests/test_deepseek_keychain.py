import os
import unittest
from pathlib import Path
from unittest.mock import patch

from market_ladder.catalyst import personal
from market_ladder.core.keychain import KeychainError

FIRST = "sk-" + "1" * 24
SECOND = "sk-" + "2" * 24


class MemoryKeychain:
    def __init__(self):
        self.value = None
        self.locked = False

    def load(self):
        if self.locked:
            raise KeychainError("locked")
        return self.value

    def save(self, token):
        if self.locked:
            raise KeychainError("locked")
        self.value = token

    def forget(self):
        if self.locked:
            raise KeychainError("locked")
        self.value = None


class DeepSeekKeychainTests(unittest.TestCase):
    def setUp(self):
        self.keychain = MemoryKeychain()

    def make_service(self):
        with patch.dict(os.environ, {personal.TOKEN_ENV: ""}):
            return personal.PersonalResearch(Path(":memory:"), set, credentials=self.keychain)

    def test_validated_key_survives_restarts_and_can_be_forgotten(self):
        with patch.object(personal, "probe") as probe:
            connected = self.make_service().connect(FIRST, remember=True)
        probe.assert_called_once_with(FIRST)
        self.assertTrue(connected["remembered"])
        self.assertNotIn(FIRST, str(connected))
        restarted = self.make_service()
        restarted.load_credentials()
        self.assertEqual(restarted.token, FIRST)
        self.assertTrue(restarted.credential_status()["connected"])
        self.assertFalse(restarted.forget()["connected"])
        next_start = self.make_service()
        next_start.load_credentials()
        self.assertFalse(next_start.connected)

    def test_invalid_replacement_does_not_erase_or_save_over_the_valid_key(self):
        service = self.make_service()
        self.keychain.value = FIRST
        with patch.object(personal, "probe", side_effect=personal.DeepSeekError("denied", status=401)):
            with self.assertRaises(personal.DeepSeekError):
                service.connect(SECOND, remember=True)
        self.assertEqual(self.keychain.value, FIRST)
        self.assertEqual(service.token, FIRST)

    def test_optional_save_can_remember_an_existing_session_key(self):
        service = self.make_service()
        with patch.object(personal, "probe") as probe:
            self.assertFalse(service.connect(FIRST)["remembered"])
            self.assertIsNone(self.keychain.value)
            self.assertTrue(service.connect(remember=True)["remembered"])
        self.assertEqual(probe.call_args.args, (FIRST,))
        self.assertEqual(self.keychain.value, FIRST)

    def test_keychain_failure_keeps_the_validated_key_for_this_session(self):
        service = self.make_service()
        self.keychain.locked = True
        with patch.object(personal, "probe"):
            connected = service.connect(FIRST, remember=True)
        self.assertTrue(connected["connected"])
        self.assertFalse(connected["remembered"])
        self.assertIn("保存失败", connected["credentialNotice"])
        with self.assertRaisesRegex(personal.DeepSeekError, "暂时无法删除"):
            service.forget()
        self.assertTrue(service.connected)

    def test_session_only_replacement_preserves_previous_saved_key(self):
        self.keychain.value = FIRST
        with patch.object(personal, "probe"):
            state = self.make_service().connect(SECOND, remember=False)
        self.assertFalse(state["remembered"])
        self.assertTrue(state["hasSavedKey"])
        self.assertIn("临时密钥", state["credentialNotice"])
        self.assertEqual(self.keychain.value, FIRST)
