"""Exercise the local usage response, including disappearing telemetry and rollover."""
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import claude_usage
import quota_router as q

NOW = datetime.fromisoformat("2026-12-23T09:00:00-06:00").timestamp()
USAGE = """Current session: 2% used · 1h 39m of 5h · resets Dec 23 at 12:50pm (America/Chicago)
Current week (all models): 3% used · day 1 of 7 · resets Dec 29 at 7pm (America/Chicago)
Current week (Sonnet): 71% used · resets Dec 29 at 7pm (America/Chicago)
Current week (Fable): 99% used · resets Dec 29 at 7pm (America/Chicago)"""


def usage(text=USAGE, turns=0):
    return json.dumps(dict(local_command="usage", is_error=False, num_turns=turns, result=text))


class Usage(unittest.TestCase):
    def test_actual_windows(self):
        rows = claude_usage.windows(usage(), "claude-opus-5-5", NOW)
        self.assertEqual(rows, {"session": {"remaining": .98, "reset": 1798051800},
                                "week": {"remaining": .97, "reset": 1798592400}})
        self.assertEqual(claude_usage.allowance(rows, .30), (.97, 1798592400))
        rows = claude_usage.windows(usage(), "claude-sonnet-5-5", NOW)
        self.assertEqual(claude_usage.allowance(rows, .30), (.29, 1798592400))

    def test_untrusted_or_partial(self):
        with self.assertRaises(ValueError):
            claude_usage.windows(usage(turns=1), "opus", NOW)
        for used, expected in [(12, (None, None)), (70, (.30, None))]:
            text = f"Current session: {used}% used · resets unknown"
            rows = claude_usage.windows(usage(text), "opus", NOW)
            self.assertEqual(claude_usage.allowance(rows, .30), expected)

    def test_new_year(self):
        now = datetime.fromisoformat("2026-12-31T23:00:00-06:00").timestamp()
        self.assertEqual(claude_usage.reset_epoch("Jan 1 at 12am (America/Chicago)", now),
                         datetime.fromisoformat("2027-01-01T00:00:00-06:00").timestamp())

    def test_router_uses_only_local_usage_and_redacts(self):
        env = {"NIGHTSHIFT_FOCUSED": "1", "NIGHTSHIFT_EXPECT_CLAUDE_EMAIL": "a@example.org"}
        auth = dict(loggedIn=True, authMethod="claude.ai", apiProvider="firstParty",
                    subscriptionType="max", email="a@example.org")
        with tempfile.TemporaryDirectory() as tmp, patch.object(q.shutil, "which", return_value="claude"), \
             patch.object(q.subprocess, "run") as run, patch.object(q.time, "time", return_value=NOW):
            def route():
                return next(q.routes("coordinator", ["claude"], Path(tmp), env, reserve=.30))
            run.side_effect = [q.subprocess.CompletedProcess([], 0, stdout=s) for s in
                               (json.dumps(auth), usage(), json.dumps(auth | {"email":"b@example.org"}))]
            self.assertEqual(route()["windows"]["session"]["remaining"], .98)
            self.assertEqual(run.call_args.args[0][-1], "/usage")
            mismatch = route()
            self.assertEqual(mismatch["status"], "unavailable")
            self.assertNotIn("@", json.dumps(mismatch))
            self.assertEqual(run.call_count, 3)


if __name__ == "__main__":
    unittest.main()
