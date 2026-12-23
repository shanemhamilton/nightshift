"""Offline dispatcher checks. All repositories, state and provider calls are fixtures."""
import contextlib
import datetime as dt
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import night_runner as runner


def handoff(signal="done", **fields):
    row = dict(next=signal, impact=3, item="proj/T-42", evidence="verified clean queue",
               decomposition="check the ready list", ownership="no owner", checkpoint="verify T-42",
               disposition="drained", queue={k: "checked empty" for k in runner.focused.QUEUES})
    return "HANDOFF=" + json.dumps({**row, **fields})


class RunnerTest(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(home), NIGHTSHIFT_EXPECT_CODEX_EMAIL="pin"))
        self.addCleanup(os.umask, os.umask(0o077))
        self.root = home / "2026-12-23"
        self.scope = home / "scope.json"
        self.progress = self.root / "progress.json"
        self.watch = self.root / "watchdog.json"
        self.routes = self.enterContext(patch.object(runner.router, "routes"))
        self.routes.return_value = [dict(host="codex", status="ready", remaining=.8, executable="private")]
        self.dispatch = self.enterContext(patch.object(runner.router, "dispatch"))
        self.dispatch.side_effect = self.complete
        self.clock = self.enterContext(patch.object(runner, "now"))
        self.clock.return_value = dt.datetime(2026, 12, 23, 20, 30, tzinfo=runner.TZ)
        self.fleet, self.paths = [], []
        for name in ("one", "two", "three"):
            repo = home / name
            (repo / ".git").mkdir(parents=True)
            self.paths.append(str(repo))
            job = self.job(name)
            (job / "runs").mkdir(parents=True)
            config = job / "automation.toml"
            config.write_text(f'''id="{name}"
status="ACTIVE"
cwds=["{repo}"]
model="gpt-6.3-astra"
reasoning_effort="high"
prompt="Gate mode: active"
''')
            self.fleet.append(dict(project=name, job=name, path=str(repo), extra="tracker T",
                                   sha=hashlib.sha256(config.read_bytes()).hexdigest()))
        runner.publish(self.scope, {"A": self.paths[::2], "B": [self.paths[1]]})
        runner.publish(self.root / "fleet.json", self.fleet)

    def job(self, name):
        return self.root / "automations" / name

    def invoke(self, action="run"):
        with contextlib.redirect_stdout(io.StringIO()):
            return runner.main([action, "--root", str(self.root)])

    def complete(self, repo, packet, role, seconds, state, *, providers, audit):
        close = dict(outcome="no-op", units_completed=0, items=[], when=runner.now().isoformat())
        runner.publish(self.job(repo.name) / "runs" / "20261224T023000Z.json", close)
        audit.append(dict(status="ready", host="codex"))
        return "ok", handoff(), [dict(result="ok", host="codex")]

    def test_preflight_read_only_and_focused(self):
        self.assertEqual(self.invoke("check"), 0)
        self.routes.assert_not_called()
        self.assertEqual(self.invoke("preflight"), 0)
        self.assertEqual([c.args[0] for c in self.routes.call_args_list], list(runner.ROLES))
        for call in self.routes.call_args_list:
            self.assertEqual(call.kwargs["reserve"], .30)
            self.assertEqual(call.args[3]["NIGHTSHIFT_FOCUSED"], "1")
            self.assertEqual(call.args[3]["NIGHTSHIFT_EXPECT_CODEX_EMAIL"], "pin")
        self.routes.return_value = [dict(host="codex", status="reserve", remaining=.30)]
        self.assertEqual(self.invoke("preflight"), 75)
        self.dispatch.assert_not_called()
        self.assertFalse(self.progress.exists())
        self.assertFalse(runner.read(self.root / "preflight.json")["measurable_coordinator"])
        events = (self.root / "routing.jsonl").read_text()
        self.assertNotIn("private", events)
        self.assertEqual(len(events.splitlines()), 2)

    def test_attachments_are_not_deliveries(self):
        path = self.job("one") / "runs" / "20261224-proof.json"
        runner.publish(path, dict(when=(runner.now()-dt.timedelta(seconds=1)).isoformat(),
                                  items=[dict(id="fake", stage="merged", summary="invalid", evidence="proof")]))
        self.invoke()
        self.assertNotIn("invalid", (self.root / "MORNING-DIGEST.md").read_text())

    def test_pass_once_and_report(self):
        self.invoke()
        self.invoke()
        self.assertEqual([str(c.args[0]) for c in self.dispatch.call_args_list], self.paths)
        self.assertTrue(all(r["next"] == "done" for r in runner.read(self.progress).values()))
        self.assertEqual(len(runner.read(self.root / "coverage.json")), 3)
        self.assertIn("Completed (0)", (self.root / "MORNING-DIGEST.md").read_text())
        packet = self.dispatch.call_args.args[1]
        self.assertIn("tracker T", packet)
        self.assertTrue(packet.endswith(runner.focused.HANDOFF))
        self.assertEqual(self.dispatch.call_args.args[3], 2700)

    def test_prior_locks_preserved_other_jobs_run(self):
        lock = self.job("one") / ".automation.lock"
        lock.mkdir()
        workspace = runner.run_lock._workspace_lock_dir(Path.home() / ".codex/automations", self.paths[1])
        workspace.mkdir(parents=True)
        with (self.root / "dispatch.lock").open("a") as fleet_lock:
            fcntl.flock(fleet_lock, fcntl.LOCK_EX)
            self.assertEqual(self.invoke(), 75)
            self.dispatch.assert_not_called()
        self.invoke()
        self.assertEqual(self.dispatch.call_count, 1)
        self.assertEqual(self.dispatch.call_args.args[0].name, "three")
        self.assertTrue(lock.exists() and workspace.exists())
        self.assertEqual(runner.read(self.progress)[self.paths[0]]["next"], "retry")

    def test_scope_and_prompt_drift(self):
        def mutate(*args, **kwargs):
            runner.publish(self.scope, {"A": self.paths[::2]})
            return self.complete(*args, **kwargs)

        self.dispatch.side_effect = mutate
        with self.assertRaises(ValueError):
            self.invoke()
        self.assertEqual(self.dispatch.call_count, 1)
        runner.publish(self.scope, {"A": self.paths[::2], "B": [self.paths[1]]})
        (self.job("two") / "automation.toml").write_text("different")
        with self.assertRaises(ValueError):
            self.invoke()
        self.assertEqual(self.dispatch.call_count, 1)

    def test_no_uncertain_replay_or_stale_completion(self):
        runner.publish(self.job("one") / "runs" / "20261224T023000Z.json",
                       dict(outcome="no-op", units_completed=0, items=[], when=runner.now().isoformat()))
        self.dispatch.side_effect = [("ok", handoff(), []), ("timeout", "", []), OSError("secret")]
        self.invoke()
        self.invoke()
        self.assertEqual(self.dispatch.call_count, 3)
        self.assertTrue(all(r["next"] == "held" for r in runner.read(self.progress).values()))
        self.assertNotIn("secret", (self.root / "routing.jsonl").read_text())
        self.assertFalse(runner.read(self.watch)["actionable"])
        self.clock.return_value += dt.timedelta(minutes=60)
        self.invoke()
        self.assertTrue(runner.read(self.watch)["actionable"])
        self.assertEqual(self.routes.call_count, len(runner.ROLES))

    def test_capacity_rotates_and_recovers(self):
        def defer(*args, audit, **kwargs):
            audit.extend(self.routes.return_value)
            return "deferred", "", []

        self.routes.return_value = [dict(status="unavailable", reason="identity mismatch")]
        self.dispatch.side_effect = defer
        self.invoke()
        self.assertEqual(self.dispatch.call_count, 1)
        self.clock.return_value += dt.timedelta(minutes=5)
        self.invoke()
        self.assertEqual([str(c.args[0]) for c in self.dispatch.call_args_list], self.paths[:2])
        self.clock.return_value += dt.timedelta(minutes=54)
        self.invoke()
        self.assertFalse(runner.read(self.watch)["actionable"])
        self.clock.return_value += dt.timedelta(minutes=1)
        self.invoke()
        self.assertTrue(runner.read(self.watch)["actionable"])
        self.routes.return_value = [dict(status="ready", remaining=.7)]
        self.dispatch.side_effect = self.complete
        self.clock.return_value += dt.timedelta(minutes=5)
        self.invoke()
        self.assertFalse(runner.read(self.watch)["actionable"])

    def test_known_reset_suppresses_alert(self):
        reset = runner.now().timestamp() + 7200
        self.routes.return_value = [dict(status="cooldown", reset=reset), dict(status="unavailable")]

        def defer(*args, audit, **kwargs):
            audit.extend(self.routes.return_value)
            return "deferred", "", []

        self.dispatch.side_effect = defer
        self.invoke()
        self.clock.return_value += dt.timedelta(hours=1)
        self.invoke()
        self.assertFalse(runner.read(self.watch)["actionable"])
        self.assertIsNone(runner.read(self.watch)["blocked_since"])

    def test_receipt_needs_new_ledger_evidence(self):
        def finish(repo, *args, **kwargs):
            record = dict(outcome="success", units_completed=1, when=runner.now().isoformat(),
                          items=[dict(id="T-42", summary="Resolved T-42", stage="closed",
                                      evidence="verified T-42" if repo.name == "one" else "")])
            name = "proof.json" if repo.name == "three" else "20261224T023000Z.json"
            runner.publish(self.job(repo.name) / "runs" / name, record)
            return "ok", handoff(receipt="verified T-42"), []

        self.dispatch.side_effect = finish
        self.invoke()
        progress = runner.read(self.progress)
        self.assertEqual([progress[p]["next"] for p in self.paths], ["done", "held", "held"])
        self.assertEqual(progress[self.paths[0]]["progress_at"], runner.now().timestamp())
        self.assertNotIn("progress_at", progress[self.paths[1]])
        self.assertEqual(runner.read(self.root / "coverage.json")["three"]["ledgers"], [])

    def test_pending_cannot_drain_queue_or_supply_false_progress(self):
        def finish(repo, *args, **kwargs):
            record = dict(outcome="blocked-by-approval", units_completed=1, when=runner.now().isoformat(),
                          items=[dict(id="T-50", summary="Waiting", stage="pending", evidence="callback")])
            runner.publish(self.job(repo.name) / "runs" / "20261224T023000Z.json", record)
            options = {"one": {}, "two": {"disposition":"human", "receipt":"unrelated"},
                       "three":{"disposition":"human"}}
            return "ok", handoff(**options[repo.name]), []

        self.dispatch.side_effect = finish
        self.invoke()
        progress = runner.read(self.progress)
        self.assertEqual([progress[p]["next"] for p in self.paths], ["held", "held", "done"])
        self.assertFalse(any("progress_at" in row for row in progress.values()))

    def test_inflight_monitor_without_second_dispatch(self):
        class Clock:
            def wait(_, seconds):
                self.clock.return_value += dt.timedelta(seconds=seconds)
                return False
        night = runner.Night(self.root)
        night.monitor(Clock(), self.paths[0], {}, runner.now().timestamp())
        events = [json.loads(s) for s in (self.root / "routing.jsonl").read_text().splitlines()]
        self.assertEqual([e["event"] for e in events], ["diagnose", "rebalance", "replan"])
        self.assertTrue(all(e["next_job"] == "two" for e in events))
        self.dispatch.assert_not_called()

    def test_cutoff_and_scope_of_dispatch(self):
        end = runner.Night(self.root).end
        self.clock.return_value = end - dt.timedelta(minutes=7)
        self.invoke()
        self.assertEqual(self.dispatch.call_args.args[3], 360)
        self.dispatch.reset_mock()
        self.progress.unlink()
        for instant in (end - dt.timedelta(minutes=6), end, end + dt.timedelta(hours=24)):
            self.clock.return_value = instant
            self.invoke()
        self.dispatch.assert_not_called()

    def test_checkpoint_recovered_and_no_spin(self):
        self.dispatch.side_effect = [("ok", handoff("urgent"), []),
                                     ("ok", handoff("ticket"), []), ("interrupted", "", [])]
        self.invoke()
        self.assertEqual(self.dispatch.call_count, 3)
        self.dispatch.side_effect = None
        self.dispatch.return_value = ("ok", handoff("urgent"), [])
        self.invoke()
        self.assertEqual(self.dispatch.call_count, 5)
        self.assertEqual(self.dispatch.call_args_list[3].args[0].name, "one")
        self.assertEqual(runner.read(self.progress)[self.paths[0]]["next"], "retry")
        self.assertIn("verify T-42", self.dispatch.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
