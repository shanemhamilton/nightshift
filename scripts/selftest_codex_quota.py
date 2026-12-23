#!/usr/bin/env python3
"""Check the quota probe against a fake Codex app server."""

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import codex_quota

_SERVER = r"""
import json
import os
import sys
import time

assert sys.argv[1:] == ["app-server", "--listen", "stdio://"]
scenario = json.loads(os.environ["QUOTA_SELFTEST_SCENARIO"])

def read(method, request_id=None):
    message = json.loads(input())
    assert message["method"] == method
    assert message.get("id") == request_id
    return message

def send(value):
    print(json.dumps(value), flush=True)

read("initialize", 1)
send({"id": 1, "result": {}})
read("initialized")
assert read("account/read", 2)["params"] == {"refreshToken": False}
send({"id": 2, "result": {"account": scenario["account"]}})
if scenario["account"] != {"type": "chatgpt"}:
    assert not sys.stdin.read()
    sys.exit()
read("account/rateLimits/read", 3)
send({"method": "notification"})
if scenario.get("stall"):
    print('{"id":3,', end="", flush=True)
    time.sleep(30)
elif scenario["quota"] is None:
    send({"id": 3, "error": {"message": "sensitive-account-details"}})
else:
    send({"id": 3, "result": scenario["quota"]})
"""


def window(used, duration, reset):
    return {"usedPercent": used, "windowDurationMins": duration, "resetsAt": reset}


class QuotaProbeTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.executable = Path(tmp) / "codex"
        self.executable.write_text(f"#!{sys.executable}\n" + _SERVER, encoding="utf-8")
        self.executable.chmod(0o700)

    def probe(self, quota=None, account=None, **extras):
        env = dict(os.environ)
        env["QUOTA_SELFTEST_SCENARIO"] = json.dumps(
            {"quota": quota, "account": account, **extras}
        )
        return codex_quota.probe(str(self.executable), env)

    def test_canonical_bucket_uses_tightest_window(self):
        quota = {
            "rateLimits": {"limitId": "codex_other", "primary": window(100, 300, 200)},
            "rateLimitsByLimitId": {
                "codex": {"primary": window(22, 300, 200), "secondary": window(85, 10080, 300)},
                "codex_other": {"primary": window(100, 300, 200)},
            },
        }
        self.assertEqual(self.probe(quota, {"type": "chatgpt"}), (0.15, None))

    def test_exhausted_windows_use_latest_reset_even_with_credits(self):
        quota = {
            "rateLimits": {
                "primary": window(100, 1440, 200),
                "secondary": window(100, 10080, 500),
                "credits": {"hasCredits": True, "unlimited": True},
            },
            "rateLimitResetCredits": {"availableCount": 10},
        }
        self.assertEqual(self.probe(quota, {"type": "chatgpt"}), (0.0, 500))
        quota["rateLimits"]["secondary"]["resetsAt"] = None
        self.assertEqual(self.probe(quota, {"type": "chatgpt"}), (0.0, 200))
        quota["rateLimits"]["primary"]["resetsAt"] = None
        self.assertEqual(self.probe(quota, {"type": "chatgpt"}), (0.0, None))

    def test_focused_reserve_returns_reset_and_checks_identity(self):
        quota = {"rateLimits": {"primary": window(70, 10080, 9000)}}
        with patch.dict(os.environ, NIGHTSHIFT_FOCUSED="1"):
            self.assertEqual(self.probe(quota, {"type": "chatgpt"}), (.3, 9000))
            with patch.dict(os.environ, NIGHTSHIFT_EXPECT_CODEX_EMAIL="pin@example.org"):
                with self.assertRaisesRegex(ValueError, "identity"):
                    self.probe(quota, {"type": "chatgpt"})

    def test_included_usage_denial(self):
        quota = {
            "ordinaryUsageAllowed": False,
            "rateLimits": {"primary": window(20, 300, 200)},
        }
        self.assertEqual(self.probe(quota, {"type": "chatgpt"}), (0.0, None))

    def test_unknown_quota_with_verified_auth(self):
        for quota in (
            None,
            {"rateLimits": {"primary": window(True, 300, 200)}},
            {"rateLimits": {"limitId": "codex_other", "primary": window(100, 300, 200)}},
            {
                "rateLimits": {"primary": window(100, 300, 200)},
                "rateLimitsByLimitId": {"codex_other": {"primary": window(100, 300, 200)}},
            },
        ):
            with self.subTest(quota=quota):
                self.assertEqual(self.probe(quota, {"type": "chatgpt"}), (None, None))

    def test_non_chatgpt_account_fails_closed(self):
        for account in (None, {"type": "apiKey"}, {"type": "gcp"}):
            with self.subTest(account=account), self.assertRaisesRegex(ValueError, "ChatGPT"):
                self.probe(account=account)

    def test_pin_checked_before_quota_write(self):
        with patch.object(codex_quota.subprocess, "Popen") as proc, patch.object(codex_quota, "_responses") as responses:
            child = proc.return_value.__enter__.return_value
            child.stdin.write.side_effect = [1, 1, 1, BrokenPipeError()]
            responses.return_value = iter([dict(id=1, result={}),
                dict(id=2, result={"account":{"type":"chatgpt", "email":"different@example.org"}})])
            with self.assertRaisesRegex(ValueError, "pin"):
                codex_quota.probe("mock", {"NIGHTSHIFT_EXPECT_CODEX_EMAIL":"expected@example.org"})
            self.assertEqual(child.stdin.write.call_count, 3)

    def test_partial_response_does_not_hang(self):
        started = time.monotonic()
        with patch.object(codex_quota, "_TIMEOUT_SECONDS", 1):
            self.assertEqual(self.probe(account={"type": "chatgpt"}, stall=True), (None, None))
        self.assertLess(time.monotonic() - started, 5)


if __name__ == "__main__":
    unittest.main()
