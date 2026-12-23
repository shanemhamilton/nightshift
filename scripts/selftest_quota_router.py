#!/usr/bin/env python3
"""Exercise subscription routing with mock CLIs and a temporary cooldown directory."""

import json
import sys
import signal
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import quota_router as router


def event_stream(*events):
    return "\n".join(map(json.dumps, events))


class HostInspectionTest(unittest.TestCase):
    def setUp(self):
        self.env = {"PATH": "/mock/bin"}
        self.which = self.enterContext(patch.object(router.shutil, "which"))
        self.which.side_effect = lambda host, **kwargs: "/mock/bin/" + host
        self.run = self.enterContext(patch.object(router.subprocess, "run"))

    def test_codex_delegates_subscription_and_quota_verification(self):
        with patch.object(router.codex_quota, "probe", return_value=(0.24, None)) as probe:
            self.assertEqual(router.inspect_host("codex", "gpt-6-luna", self.env),
                             ("/mock/bin/codex", 0.24, None))
            probe.assert_called_once_with("/mock/bin/codex", self.env, float("inf"))
            probe.side_effect = ValueError("unverified subscription")
            with self.assertRaises(ValueError):
                router.inspect_host("codex", "gpt-6-luna", self.env)
        self.run.assert_not_called()

    def test_claude_requires_first_party_subscription(self):
        approved = dict(loggedIn=True, authMethod="claude.ai", apiProvider="firstParty",
                        subscriptionType="max")
        self.run.return_value.stdout = json.dumps(approved)
        self.assertEqual(router.inspect_host("claude", "claude-haiku-5-5", self.env),
                         ("/mock/bin/claude", None, None))
        self.assertEqual(self.run.call_args.args[0], ["/mock/bin/claude", "auth", "status"])
        for changed in (dict(loggedIn=False), dict(authMethod="api_key"),
                        dict(apiProvider="vertex"), dict(subscriptionType=None)):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.run.return_value.stdout = json.dumps(approved | changed)
                router.inspect_host("claude", "claude-haiku-5-5", self.env)

    def test_agl_uses_model_bucket_and_tightest_window(self):
        self.which.side_effect = lambda host, **kwargs: None if host == "agl" else "/mock/bin/agy"
        gemini = router.MODELS["routine"][2]
        opus = router.MODELS["review"][2]
        usage = dict(status="SUCCESS", command={"data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"remaining_fraction": 0.80}, {"remaining_fraction": 0.22},
            ]},
            {"name": "Claude and GPT models", "buckets": [
                {"remaining_fraction": 0, "reset_time": "1970-01-01T00:03:20+00:00"},
                {"remaining_fraction": 0, "reset_time": "1970-01-01T00:05:00+00:00"},
            ]},
        ]}})

        def respond(args, **kwargs):
            output = f"{gemini}\n{opus}\n" if args[1] == "models" else json.dumps(usage)
            return subprocess.CompletedProcess(args, 0, stdout=output)

        self.run.side_effect = respond
        self.assertEqual(router.inspect_host("agl", gemini, self.env), ("/mock/bin/agy", 0.22, None))
        self.assertEqual(router.inspect_host("agl", opus, self.env), ("/mock/bin/agy", 0, 300))
        with self.assertRaises(ValueError):
            router.inspect_host("agl", "missing-model", self.env)
        usage["status"] = "ERROR"
        with self.assertRaises(ValueError):
            router.inspect_host("agl", gemini, self.env)

    def test_agl_second_probe_uses_remaining_time(self):
        model = router.MODELS["routine"][2]
        self.run.return_value.stdout = model
        with patch.object(router.time, "monotonic", side_effect=[100, 105]):
            with self.assertRaises(TimeoutError):
                router.inspect_host("agl", model, self.env, 105)
        self.assertEqual(self.run.call_count, 1)
        self.assertEqual(self.run.call_args.kwargs["timeout"], 5)

    def test_missing_cli_is_unavailable(self):
        self.which.side_effect = None
        self.which.return_value = None
        with self.assertRaises(ValueError):
            router.inspect_host("agl", router.MODELS["routine"][2], self.env)
        self.run.assert_not_called()

    def test_strips_alternate_credentials_without_mutating_inherited_environment(self):
        credentials = dict(OPENAI_API_KEY="key", ANTHROPIC_AUTH_TOKEN="token", GEMINI_API_KEY="key",
                           CLAUDE_CODE_OAUTH_TOKEN="token", CLAUDE_CODE_USE_VERTEX="1",
                           GOOGLE_APPLICATION_CREDENTIALS="/mock/credentials",
                           OPENAI_BASE_URL="https://example.invalid", CLAUDECODE="1")
        with patch.dict(os.environ, self.env | credentials, clear=True):
            self.assertEqual(router.environment(), self.env)
            self.assertEqual(dict(os.environ), self.env | credentials)


class ClassificationTest(unittest.TestCase):
    def test_codex_distinguishes_provider_limit_tool_failure_and_interruption(self):
        limit = {"type": "turn.failed", "error": {"message": "usage_limit_reached"}}
        command = {"type": "item.completed", "item": {
            "type": "command_execution", "exit_code": 1, "aggregated_output": "quota exhausted",
        }}
        self.assertEqual(router.classify("codex", 1, event_stream(limit)), ("limited", ""))
        self.assertEqual(router.classify("codex", 1, event_stream(command)), ("failed", ""))
        self.assertEqual(router.classify("codex", 1, event_stream(command, limit)), ("interrupted", ""))

    def test_claude_requires_structured_rate_limit_evidence(self):
        failure = dict(type="result", subtype="error_during_execution", is_error=True,
                       num_turns=1, modelUsage={}, result="Test failed: quota exhausted")
        self.assertEqual(router.classify("claude", 1, json.dumps(failure)), ("failed", ""))
        limited = failure | dict(api_error_type="rate_limit_error")
        self.assertEqual(router.classify("claude", 1, json.dumps(limited)), ("limited", ""))
        interrupted = limited | dict(num_turns=2)
        self.assertEqual(router.classify("claude", 1, json.dumps(interrupted)), ("interrupted", ""))

    def test_claude_utilization_thresholds(self):
        for focused, used, pause, low in [("0", .86, 0, 3000), ("1", .69, 0, 0),
                                          ("1", .70, 3000, 0)]:
            stream = event_stream(
                {"type": "rate_limit_event", "rate_limit_info": {"utilization": used, "resetsAt": 3000}},
                {"type": "result", "is_error": False, "subtype": "success", "result": "ok"})
            route = {"host": "claude"}
            with patch.object(router.subprocess, "Popen") as proc:
                proc.return_value.communicate.return_value = (stream.encode(), None)
                proc.return_value.returncode = 0
                router.invoke([], route, ".", "", {"NIGHTSHIFT_FOCUSED": focused}, 10)
            self.assertEqual((route["pause"], route["low"]), (pause, low))

    def test_claude_stream_observes_all_windows_and_protects_tool_calls(self):
        info = {"status": "allowed", "unifiedWindows": {
            "five_hour": {"utilization": .86, "resetsAt": 1500},
            "seven_day": {"utilization": .96, "resetsAt": 3000}}}
        with patch.object(router.time, "time", return_value=1000):
            self.assertEqual(router.claude_pause(info), 3000)
            del info["unifiedWindows"]["seven_day"]
            self.assertEqual(router.claude_pause(info), 0)
            self.assertEqual(router.claude_pause(info, .85), 1500)
        stream = event_stream({"type": "assistant", "message": {"content": [{"type": "tool_use"}]}},
                              {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
                              {"type": "result", "num_turns": 1, "is_error": True})
        self.assertEqual(router.classify("claude", 1, stream), ("interrupted", ""))

    def test_agl_requires_evidence_that_no_turn_ran(self):
        error = dict(status="ERROR", error="resource_exhausted")
        self.assertEqual(router.classify("agl", 1, json.dumps(error | {"num_turns": 0})), ("limited", ""))
        self.assertEqual(router.classify("agl", 1, json.dumps(error)), ("interrupted", ""))

    def test_successful_review_can_report_findings_that_sound_like_a_limit(self):
        text = "FAIL: the regression prints quota exhausted"
        result = event_stream({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
        self.assertEqual(router.classify("codex", 0, result), ("ok", text))


class DispatchTest(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = folder / "quota"
        self.repo = folder / "project-one"
        self.other_repo = folder / "project-two"
        self.repo.mkdir()
        self.other_repo.mkdir()
        self.inspect = self.enterContext(patch.object(router, "inspect_host"))
        self.remaining = {host: 0.5 for host in router.HOSTS}
        self.inspect.side_effect = lambda host, model, env, deadline: ("/mock/bin/" + host, self.remaining[host], None)
        self.execute = self.enterContext(patch.object(router, "execute", return_value=("ok", "result")))

    def dispatch(self, role="worker", repo=None, providers=router.HOSTS):
        return router.dispatch(repo or self.repo, "packet", role, 60, self.state, providers)

    def test_ready_route_beats_low_quota_and_reserve_is_skipped(self):
        self.remaining.update(codex=0.15, claude=0.05, agl=0.7)
        outcome, answer, attempts = self.dispatch()
        self.assertEqual((outcome, answer), ("ok", "result"))
        self.assertEqual([attempt["host"] for attempt in attempts], ["agl"])
        self.remaining["agl"] = 0.05
        _, _, attempts = self.dispatch()
        self.assertEqual([attempt["host"] for attempt in attempts], ["codex"])

    def test_cooldown_shared_across_projects_and_provider_reprobed_after_reset(self):
        with patch.object(router.time, "time", return_value=1000):
            self.execute.side_effect = [("limited", ""), ("ok", "fallback")]
            outcome, answer, attempts = self.dispatch()
            self.assertEqual((outcome, answer), ("ok", "fallback"))
            self.assertEqual([attempt["host"] for attempt in attempts], ["codex", "claude"])
        reset = float((self.state / "codex.until").read_text())
        self.inspect.reset_mock()
        self.execute.side_effect = None
        with patch.object(router.time, "time", return_value=reset - 1):
            _, _, attempts = self.dispatch(repo=self.other_repo)
            self.assertEqual([attempt["host"] for attempt in attempts], ["claude"])
            self.assertNotIn("codex", [call.args[0] for call in self.inspect.call_args_list])
        with patch.object(router.time, "time", return_value=reset + 1):
            _, _, attempts = self.dispatch(repo=self.other_repo)
            self.assertEqual([attempt["host"] for attempt in attempts], ["codex"])
            self.assertIn("codex", [call.args[0] for call in self.inspect.call_args_list])

    def test_agl_cooldown_is_scoped_to_model_bucket(self):
        self.execute.side_effect = [("limited", ""), ("ok", "result")]
        self.assertEqual(self.dispatch("routine", providers=("agl",))[0], "deferred")
        self.assertEqual(self.dispatch("review", providers=("agl",))[0], "ok")
        self.assertEqual(self.dispatch("routine", providers=("agl",))[0], "deferred")
        self.assertEqual(self.execute.call_count, 2)

    def test_lead_and_review_roles_keep_frontier_models_and_review_mode(self):
        for role, mode in (("coordinator", "accept-edits"), ("review", "plan")):
            with self.subTest(role=role):
                routes = list(router.routes(role, router.HOSTS, self.state, {}))
                self.assertEqual(tuple(route["model"] for route in routes),
                                 ("gpt-6.3-astra", "claude-opus-5-5", "claude-opus-5-5-high"))
                command = router.command(routes[-1], role, self.repo)
                self.assertEqual(command[command.index("--mode") + 1], mode)

    def test_no_fallback_for_failed_review_timeout_or_interrupted_work(self):
        for result, answer in (("ok", "FAIL"), ("failed", ""), ("timeout", ""), ("interrupted", "")):
            with self.subTest(result=result, answer=answer):
                self.execute.reset_mock()
                self.execute.return_value = (result, answer)
                outcome, response, attempts = self.dispatch("review")
                self.assertEqual((outcome, response), (result, answer))
                self.assertEqual([attempt["host"] for attempt in attempts], ["codex"])
                self.execute.assert_called_once()

    def test_stream_shared_reserve_blocks_unknown_opus(self):
        reset = router.time.time() + 8000
        info = {"unifiedWindows": {"seven_day": {"utilization": .75, "resetsAt": reset}}}
        stream = event_stream({"type":"rate_limit_event", "rate_limit_info":info},
                              {"type":"rate_limit_event", "rate_limit_info":{"status":"allowed"}},
                              {"type":"result", "subtype":"success", "is_error":False, "result":"ok"})
        with patch.dict(os.environ, NIGHTSHIFT_FOCUSED="1"), patch.object(router.subprocess, "Popen") as proc:
            proc.return_value.returncode = 0
            proc.return_value.communicate.return_value = (stream.encode(), None)
            self.execute.side_effect = lambda route, role, repo, packet, env, left: router.invoke(
                [], route, repo, packet, env, left)
            self.assertEqual(self.dispatch("worker", providers=("claude",))[0], "ok")
            self.remaining["claude"] = None
            self.assertEqual(self.dispatch("coordinator", providers=("claude",))[0], "deferred")
            self.assertEqual(float((self.state / "claude.until").read_text()), reset)
            self.execute.assert_called_once()

    def test_stream_model_specific_reserve(self):
        info = {"unifiedWindows":{"seven_day_sonnet":{"utilization":.8, "resetsAt":9000}}}
        self.assertEqual(router.claude_pause(router.claude_scope(info, "claude-opus-5-5"), .7), 0)
        self.assertEqual(router.claude_pause(router.claude_scope(info, "claude-sonnet-5-5"), .7), 9000)

    def test_sonnet_limit_is_not_an_opus_limit(self):
        with patch.dict(os.environ, NIGHTSHIFT_FOCUSED="1"):
            reset = router.time.time() + 3600
            self.inspect.side_effect = [
                ("claude", .29, reset, {"week (sonnet)": {"remaining": .29, "reset": reset}}),
                ("claude", .97, reset, {"week": {"remaining": .97, "reset": reset}}),
                ("claude", .25, reset, {"week": {"remaining": .25, "reset": reset}})]
            self.assertEqual(self.dispatch("worker", providers=("claude",))[0], "deferred")
            self.assertEqual(self.dispatch("coordinator", providers=("claude",))[0], "ok")
            self.assertEqual(self.dispatch("routine", providers=("claude",))[0], "deferred")
            self.assertEqual(self.dispatch("review", providers=("claude",))[0], "deferred")
            self.assertEqual(self.inspect.call_count, 3)

    def test_prior_claude_warning_demotes_until_reset(self):
        self.remaining["claude"] = None
        self.state.mkdir()
        with patch.object(router.time, "time", return_value=1000):
            router.remember(self.state, "claude.low", 3000)
            router.remember(self.state, "claude.low", 1500)
        with patch.object(router.time, "time", return_value=2000):
            self.assertEqual(self.dispatch(providers=("claude", "agl"))[2][0]["host"], "agl")
        with patch.object(router.time, "time", return_value=3001):
            self.assertEqual(self.dispatch(providers=("claude", "agl"))[2][0]["host"], "claude")

    def test_delayed_route_observes_another_workers_pause(self):
        self.remaining["codex"] = .10
        def limited(route, *args):
            router.remember(self.state, "codex.until", router.time.time()+300)
            return "limited", ""
        self.execute.side_effect = limited
        self.assertEqual(self.dispatch(providers=("codex", "claude"))[0], "deferred")
        self.execute.assert_called_once()

    def test_known_reset_survives_a_later_unknown_balance(self):
        self.inspect.side_effect = [("/mock/codex", 0., 4600), ("/mock/codex", None, None)]
        with patch.object(router.time, "time", return_value=1000):
            for repo in (self.repo, self.other_repo):
                self.assertEqual(self.dispatch(repo=repo, providers=("codex",))[0], "deferred")
        self.execute.assert_not_called()
        self.assertEqual(self.inspect.call_count, 1)
        with patch.object(router.time, "time", return_value=4601):
            self.assertEqual(self.dispatch(providers=("codex",))[0], "ok")

    def test_probe_budget_includes_unavailable_hosts(self):
        clock = [0.]
        def slow(*args):
            clock[0] += 7
            raise ValueError("offline")
        self.inspect.side_effect = slow
        with patch.object(router.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(router.dispatch(self.repo, "task", "worker", 5, self.state)[0], "timeout")
        self.assertEqual(self.inspect.call_count, 1)

    def test_timeout_cleans_group_after_parent_exits(self):
        # The surviving child ignores graceful shutdown. Check the final group signal
        # as a child can remain a zombie while the OS reaps it.
        program = """import os, signal, time
if os.fork() == 0:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(4)
else:
    time.sleep(4)
"""
        with patch.object(router.os, "killpg", wraps=os.killpg) as kill:
            result = router.invoke([sys.executable, "-c", program], {}, self.repo, "", {}, .4)
            self.assertEqual(result, ("timeout", ""))
            self.assertIn(signal.SIGKILL, [call.args[1] for call in kill.call_args_list])

    def test_all_providers_depleted(self):
        self.remaining.update(codex=0, claude=0, agl=0)
        self.assertEqual(self.dispatch(), ("deferred", "", []))
        self.execute.assert_not_called()

    def test_focused_mode_keeps_thirty_percent_in_measurable_windows(self):
        self.remaining.update(codex=.30, claude=.29, agl=.31)
        with patch.dict(os.environ, {"NIGHTSHIFT_FOCUSED": "1"}):
            outcome, answer, attempts = self.dispatch(providers=("codex", "claude", "agl"))
        self.assertEqual((outcome, answer), ("ok", "result"))
        self.assertEqual([attempt["host"] for attempt in attempts], ["agl"])
        self.assertEqual(self.execute.call_args.args[0]["host"], "agl")

    def test_focused_mode_prefers_measurable_routes_over_unknown_telemetry(self):
        self.remaining.update(codex=.30, claude=None, agl=.31)
        with patch.dict(os.environ, {"NIGHTSHIFT_FOCUSED": "1"}):
            outcome, answer, attempts = self.dispatch()
        self.assertEqual((outcome, answer), ("ok", "result"))
        self.assertEqual([attempt["host"] for attempt in attempts], ["agl"])
        self.assertFalse(list(self.state.glob("claude.unknown-*.count")))

    def test_focused_mode_respects_existing_low_marker(self):
        self.remaining["claude"] = None
        self.state.mkdir()
        noon = router.datetime.fromtimestamp(1_800_000_000).replace(
            hour=12, minute=0, second=0, microsecond=0).timestamp()
        with patch.dict(os.environ, {"NIGHTSHIFT_FOCUSED": "1"}), \
             patch.object(router.time, "time", return_value=noon):
            router.remember(self.state, "claude.low", noon + 3600)
            self.assertEqual(self.dispatch(providers=("claude",))[0], "deferred")
        self.execute.assert_not_called()

    def test_unknown_time_limits_only_unmeasured_work(self):
        self.remaining["claude"] = None
        with patch.dict(os.environ, {"NIGHTSHIFT_FOCUSED": "1"}), patch.object(router.time, "time", return_value=1000):
            for expected in ("ok", "deferred"):
                audit = []
                outcome, _, _ = router.dispatch(self.repo, "packet", "worker", 2700, self.state,
                                                ("claude",), audit=audit)
                self.assertEqual(outcome, expected)
            self.assertEqual(self.execute.call_args.args[-1], 600)
            self.assertEqual(audit[-1]["reason"], "unmeasured time budget")
            self.remaining["claude"] = .85
            for _ in range(7):
                self.assertEqual(self.dispatch(providers=("claude",))[0], "ok")
            self.remaining["claude"] = None
            with patch.object(router.time, "time", return_value=4601):
                self.assertEqual(self.dispatch(providers=("claude",))[0], "ok")

    def test_seven_jobs_when_only_claude_is_measurable_and_eligible(self):
        def inspect(host, model, env, deadline):
            if host == "agl":
                raise ValueError("agl authenticated email does not match configured pin")
            if host == "codex":
                return "codex", .24, router.time.time() + 86400
            return "claude", .97, None, {"week": {"remaining": .97}}

        self.inspect.side_effect = inspect
        with patch.dict(os.environ, NIGHTSHIFT_FOCUSED="1"):
            for index in range(7):
                audit = []
                outcome, _, attempts = router.dispatch(self.repo, "packet", "coordinator", 2700,
                                                        self.state, ("codex", "agl", "claude"), audit=audit)
                self.assertEqual(outcome, "ok")
                self.assertEqual(attempts[0]["host"], "claude")
                self.assertEqual([row["status"] for row in audit],
                                 ["cooldown" if index else "reserve", "unavailable", "ready"])
                self.assertIn("pin", audit[1]["reason"])
                self.assertEqual(audit[2]["windows"]["week"]["remaining"], .97)

    def test_environment_preserves_focused_mode_for_nested_router_calls(self):
        with patch.dict(os.environ, {"NIGHTSHIFT_FOCUSED": "1"}, clear=True):
            env = router.environment()
        self.assertEqual(env.get("NIGHTSHIFT_FOCUSED"), "1")


if __name__ == "__main__":
    unittest.main()
