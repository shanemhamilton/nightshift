import json
from pathlib import Path
import tempfile
import unittest

import focused


def handoff(signal="ticket", **fields):
    data = dict(next=signal, impact=3, item="NS-42", evidence="bd ready NS-42",
                ownership="bd show unassigned", decomposition="isolate failing case",
                checkpoint="verify claim before editing")
    return "HANDOFF=" + json.dumps({**data, **fields})


class FocusedTest(unittest.TestCase):
    def test_scope(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root).resolve()
            a, b, c, excluded = [str(folder / name) for name in ("a", "b", "c", "Bug-Sweep")]
            for repo in (a, b, c, excluded):
                (Path(repo) / ".git").mkdir(parents=True)
            manifest = folder / "scope.json"
            manifest.write_text(json.dumps({"one": [a, b], "two": [c]}))
            self.assertEqual(list(focused.scope(manifest)), [a, c, b])
            for bad in ({}, {"one": []}, {"one": [excluded]}, {"one": [a, a]},
                        {" Bug Sweep ": [a]}, {"one": [None]}):
                manifest.write_text(json.dumps(bad))
                with self.assertRaises(ValueError):
                    focused.scope(manifest)

    def test_duplicate_scope_keys_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            repo = Path(root).resolve()
            (repo / ".git").mkdir()
            manifest = repo / "scope.json"
            manifest.write_text('{"one":[],"one":[' + json.dumps(str(repo)) + ']}')
            with self.assertRaises(ValueError):
                focused.scope(manifest)

    def test_uncertain_handoff(self):
        valid = handoff()
        for answer in (None, "", "NEXT=done", "no confirmation", valid + "\nDetails",
                       "NEXT=retry\n" + valid, valid + "\n" + valid, "HANDOFF={",
                       valid.replace('{"next"', '{"next":"done","next"'),
                       handoff("unknown"), handoff("retry", checkpoint=" "),
                       handoff("retry", priority="done"), handoff(impact=True), handoff(impact=6), handoff(impact=-1)):
            with self.subTest(answer=answer):
                row = focused.record({}, answer, 20)
                self.assertEqual(row["next"], "held")
                self.assertIsNone(focused.select(["a"], {"a": row}, 9999))
        row = focused.start(focused.record({}, valid, 10), 15)
        self.assertEqual(row["checkpoint"], "verify claim before editing")
        self.assertEqual(focused.select("ab", {"a": row}, 9999), "b")
        self.assertIsNone(focused.select("a", {"a": row}, 9999))

    def test_done_requires_disposition_and_evidence_across_queues(self):
        queues = dict(blockers="tracker zero urgent", tickets="bd and Linear zero ready",
                      unfinished="PR list and branches empty", maintenance="no enabled producers")
        for disposition in ("drained", "human"):
            answer = handoff("done", disposition=disposition, queue=queues)
            row = focused.record({}, answer, 20)
            self.assertEqual(row["next"], "done")
            self.assertEqual(row["queue"], queues)
            self.assertIsNone(focused.select(["a"], {"a": row}, 9999))
        for invalid in ({"queue": None}, {"disposition": "capacity"}, {"ownership": ""},
                        {"evidence": False}, {"decomposition": " "},
                        *({"queue": {**queues, key: ""}} for key in queues)):
            fields = {"queue": queues, "disposition": "drained", **invalid}
            self.assertEqual(focused.record({}, handoff("done", **fields), 20)["next"], "held")

    def test_quarter_hour_capacity_refusals_rotate_even_across_restarts(self):
        paths = ["TripPro", "NightShift", "MySkinIQ"]
        progress, attempts = {}, []
        for now in range(0, 9 * 3600, 900):
            progress = json.loads(json.dumps(progress))
            path = focused.select(paths, progress, now)
            if path:
                attempts.append(path)
                progress[path] = focused.defer(progress.get(path, {}), now, "no routes")
        self.assertEqual(attempts[:6], paths * 2)
        self.assertTrue(all(row["retries"] > 2 for row in progress.values()))
        self.assertIsNotNone(focused.select(paths, progress, now + 3600))

    def test_first_pass_then_priority_impact_and_recency(self):
        progress = {}
        for path, signal, impact in zip("abcde", (*focused.PRIORITIES, "ticket"), (0, 1, 5, 5, 2)):
            self.assertEqual(focused.select("abcde", progress, 20), path)
            progress[path] = focused.record({}, handoff(signal, impact=impact), 10)
        for path in "aebcd":
            self.assertEqual(focused.select("abcde", progress, 20), path)
            progress[path] = focused.start(progress[path], 20)
        progress["b"] = focused.record({}, handoff(), 10)
        progress["a"] = focused.record({}, handoff(), 15)
        self.assertEqual(focused.select("ab", progress, 20), "b")

    def test_recover_capacity_with_checkpoint_and_bounded_backoff(self):
        row = focused.record({}, handoff("urgent"), 10)
        for delay in (900, 1800, 3600, 3600):
            now = row["after"]
            row = focused.defer(row, now, "reserve")
            self.assertEqual(row["after"], now + delay)
            self.assertEqual(row["checkpoint"], "verify claim before editing")
            self.assertIsNone(focused.select("a", {"a": row}, now + delay - 1))
            self.assertEqual(focused.select("a", {"a": row}, now + delay), "a")
        row = focused.record(row, handoff("retry", checkpoint="verify reviewer slot"), row["after"])
        self.assertEqual(row["checkpoint"], "verify reviewer slot")
        self.assertEqual(row["priority"], "urgent")
        row = focused.record(row, handoff("retry", priority="ticket"), row["after"])
        self.assertEqual(row["priority"], "ticket")
        resumed = focused.record(row, handoff(), row["after"])
        self.assertNotIn("retries", resumed)

    def test_watchdog_only_new_receipts_advance_clock(self):
        progress = {"a": focused.record({}, handoff(receipt="sha 123"), 100)}
        for elapsed, expected in ((899, None), (900, "diagnose"), (1799, "diagnose"),
                                  (1800, "rebalance"), (3599, "rebalance"), (3600, "replan")):
            now = 100 + elapsed
            progress["a"] = focused.record(progress["a"], handoff(receipt="sha 123"), now)
            progress["b"] = focused.record({}, handoff("retry", receipt="waiting"), now)
            self.assertEqual(focused.watchdog(progress, now, 1), expected)
        self.assertIsNone(focused.watchdog(progress, now, now))
        progress["a"] = focused.record(progress["a"], handoff(receipt="sha 456"), now)
        self.assertIsNone(focused.watchdog(progress, now, 1))
        progress["a"] = focused.record(progress["a"], handoff(receipt="sha 123"), now + 900)
        self.assertEqual(focused.watchdog(progress, now + 900, 1), "diagnose")


if __name__ == "__main__":
    unittest.main()
