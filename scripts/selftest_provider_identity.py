#!/usr/bin/env python3
"""Self-tests for provider account email pin checks."""

import unittest

import provider_identity


class ProviderIdentityTest(unittest.TestCase):
    def test_absent_or_blank_pin_does_not_require_account_identity(self):
        for env in ({}, {"NIGHTSHIFT_EXPECT_CLAUDE_EMAIL": "  "}):
            with self.subTest(env=env):
                self.assertEqual(
                    provider_identity.verify("claude", None, env),
                    (True, "no expected account email configured"),
                )

    def test_claude_and_codex_email_match_is_case_insensitive(self):
        cases = (
            ("claude", "NIGHTSHIFT_EXPECT_CLAUDE_EMAIL", {"email": "Person@Example.com"}),
            ("codex", "NIGHTSHIFT_EXPECT_CODEX_EMAIL", {"email": "Person@Example.com"}),
        )
        for host, key, account in cases:
            with self.subTest(host=host):
                self.assertTrue(
                    provider_identity.verify(host, account, {key: " person@example.COM "})[0]
                )

    def test_mismatch_and_missing_identity_fail_closed(self):
        env = {"NIGHTSHIFT_EXPECT_CLAUDE_EMAIL": "expected@example.com"}
        for account in (None, {}, {"email": "other@example.com"}, {"email": " "}):
            with self.subTest(account=account):
                passed, reason = provider_identity.verify("claude", account, env)
                self.assertFalse(passed)
                self.assertIn("claude", reason)

    def test_agl_signed_in_status_is_parsed_and_pinned(self):
        account = provider_identity.agl_account(
            "Signed in as person@example.com (Google OAuth).\n"
        )
        self.assertEqual(account, {"email": "person@example.com"})
        passed, reason = provider_identity.verify(
            "agl", account, {"NIGHTSHIFT_EXPECT_AGL_EMAIL": "PERSON@example.com"}
        )
        self.assertTrue(passed, reason)

    def test_agl_parser_rejects_extra_output_and_malformed_identity(self):
        for output in (
            "",
            "Signed in as person@example.com (Google OAuth).\nextra\n",
            "Signed in as person@example.com (Google OAuth). extra\n",
            "Signed in as person @example.com (Google OAuth).\n",
            "Signed in as person@example.com (Other OAuth).\n",
            "\x1b[32mSigned in as person@example.com (Google OAuth).\x1b[0m\n",
        ):
            with self.subTest(output=output):
                self.assertIsNone(provider_identity.agl_account(output))

    def test_agl_pin_fails_closed_when_status_cannot_be_parsed(self):
        passed, reason = provider_identity.verify(
            "agl", provider_identity.agl_account("Signed out.\n"),
            {"NIGHTSHIFT_EXPECT_AGL_EMAIL": "expected@example.com"},
        )
        self.assertFalse(passed)
        self.assertIn("expected signed-in identity", reason)

    def test_unrecognized_host_pin_fails_closed(self):
        passed, reason = provider_identity.verify(
            "unknown", {"email": "expected@example.com"},
            {"NIGHTSHIFT_EXPECT_UNKNOWN_EMAIL": "expected@example.com"},
        )
        self.assertFalse(passed)
        self.assertIn("unsupported", reason)


if __name__ == "__main__":
    unittest.main()
