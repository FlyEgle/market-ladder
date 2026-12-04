import datetime as dt
import os
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

from market_ladder.catalyst.commands import scan_token
from market_ladder.catalyst.store import write_scan
from market_ladder.core import keychain
from market_ladder.core.db import open_database
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.feeds import ifind
from market_ladder.workbench.ifind_session import IFindSession


FIRST = "fixture-iFinD-" + "a" * 20
OTHER = "fixture-iFinD-" + "b" * 20
PROBE = "market_ladder.workbench.ifind_session.fetch_news"


class IFindSessionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {ifind.TOKEN_ENV: ""}))
        self.db = self.enterContext(closing(open_database(":memory:")))
        self.store = Mock()
        self.store.load.return_value = None
        self.session = IFindSession(self.store)

    def test_remember_validates_before_write_and_restores_across_processes(self):
        with patch(PROBE, return_value={"state": "ok", "rows": []}) as probe:
            result, code = self.session.connect(FIRST, True)
        probe.assert_called_once_with(FIRST)
        self.store.save.assert_called_once_with(FIRST)
        self.assertEqual(code, 200)
        self.assertTrue(result["remembered"])
        self.assertNotIn(FIRST, str(result) + str(self.session.status(self.db)))
        self.store.load.return_value = FIRST
        restarted = IFindSession(self.store)
        self.assertEqual(restarted.token(), FIRST)
        self.assertEqual(restarted.status(self.db)["state"], "configured")
        self.assertTrue(restarted.status(self.db)["remembered"])
        self.assertEqual(restarted.forget()[1], 200)
        self.store.forget.assert_called_once()
        self.assertEqual(restarted.status(self.db)["state"], "missing")

    def test_rejected_replacement_preserves_good_account_and_redacts_provider_error(self):
        self.store.load.return_value = FIRST
        for reason, expected in (("auth_required", 401), ("permission_denied", 403),
                                 ("rate_limited", 429), ("unavailable", 503)):
            with self.subTest(reason=reason), patch(PROBE, return_value={
                    "state": "error", "reason": reason, "errors": [OTHER]}):
                response, code = self.session.connect(OTHER, True)
                self.assertEqual((response["state"], code), (reason, expected))
                self.assertNotIn(OTHER, str(response))
                self.assertEqual(self.session.token(), FIRST)
                self.assertEqual(self.session.connect(None, True)[1], expected)
                self.assertTrue(self.session.status(self.db)["notice"])
                self.assertEqual(self.session.status(self.db)["state"], reason)
        self.store.save.assert_not_called()

    def test_locked_keychain_reports_unsaved_and_retry_can_save_session(self):
        self.store.load.side_effect = keychain.KeychainError()
        self.store.save.side_effect = keychain.KeychainError()
        self.assertEqual(self.session.status(self.db)["state"], "locked")
        with patch(PROBE, return_value={"state": "ok"}):
            self.assertFalse(self.session.connect(FIRST, True)[0]["remembered"])
            self.assertTrue(self.session.status(self.db)["notice"])
            self.store.save.side_effect = None
            self.assertTrue(self.session.connect(None, True)[0]["remembered"])
        self.assertFalse(self.session.status(self.db)["notice"])

    def test_latest_scan_reports_auth_failure_even_when_old_leads_are_cached(self):
        now = dt.datetime.now(SHANGHAI)
        self.store.load.return_value = FIRST
        for index, reason in enumerate(("auth_required", "unavailable", "ok")):
            result = {"state": "ok" if reason == "ok" else "error", "reason": reason, "rows": [{"title": "cached"}]}
            write_scan(self.db, now.date().isoformat(), "manual", "ifind", result, now + dt.timedelta(seconds=index))
            status = self.session.status(self.db)
            self.assertEqual((status["state"], status["notice"]), (reason, reason != "ok"))

    def test_cli_reads_only_project_credential_and_environment_remains_supported(self):
        with patch("market_ladder.catalyst.commands.ifind_keychain", return_value=self.store) as factory:
            self.store.load.return_value = FIRST
            self.assertEqual(scan_token(), FIRST)
            with patch.dict(os.environ, {ifind.TOKEN_ENV: OTHER}):
                self.assertEqual(scan_token(), OTHER)
            factory.assert_called_once()
        with patch.object(keychain.sys, "platform", "darwin"), patch.object(keychain, "MacKeychain") as mac:
            keychain.deepseek_keychain()
            keychain.ifind_keychain()
            self.assertEqual([c.kwargs["service"] for c in mac.call_args_list],
                             ["com.market-ladder.deepseek", "com.market-ladder.ifind"])

    def test_restored_credential_is_checked_once_without_bypassing_a_provider_cooldown(self):
        self.store.load.return_value = FIRST
        with patch(PROBE, return_value={"state": "error", "reason": "auth_required"}) as probe:
            self.session.verify_restored(self.db)
            probe.assert_called_once_with(FIRST)
            self.assertEqual(self.session.status(self.db)["state"], "auth_required")
        now = dt.datetime.now(SHANGHAI)
        write_scan(self.db, now.date().isoformat(), "manual", "ifind", {
            "state": "error", "reason": "rate_limited", "retryAt": (now+dt.timedelta(minutes=10)).isoformat()}, now)
        restarted = IFindSession(self.store)
        with patch(PROBE) as probe:
            restarted.verify_restored(self.db)
            probe.assert_not_called()
        self.assertEqual(restarted.status(self.db)["state"], "rate_limited")

    def test_provider_auth_errors_in_http_and_mcp_results(self):
        for code, message, reason in ((401, "", "auth_required"), (403, "", "permission_denied"),
                                       (429, "", "rate_limited"), (-32000, "token expired", "auth_required")):
            with self.subTest(code=code):
                with self.assertRaises(ifind.AccessError) as exc:
                    ifind.parse_news({"structuredContent": {"code": code, "message": message}}, dt.datetime.now(SHANGHAI))
                self.assertEqual(exc.exception.reason, reason)
