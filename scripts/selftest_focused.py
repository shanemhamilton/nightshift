import json
from pathlib import Path
import tempfile
import unittest

import focused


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
            for bad in ({}, {"one": []}, {"one": [excluded]}, {"one": [a, a]}):
                manifest.write_text(json.dumps(bad))
                with self.assertRaises(ValueError):
                    focused.scope(manifest)

    def test_uncertain_handoff(self):
        for answer in ("", "NEXT=urgent\nNEXT=retry", "no confirmation"):
            self.assertEqual(focused.record({}, answer, 20), {"next": "held"})
        self.assertEqual(focused.record({}, "NEXT=done\n\nDetails", 20)["next"], "done")

    def test_rounds(self):
        progress = {"a": focused.record({}, "NEXT=ticket", 10)}
        self.assertEqual(focused.select("abc", progress, 10), "b")
        progress["b"] = focused.record({}, "NEXT=maintenance", 11)
        progress["c"] = focused.record({}, "NEXT=retry", 12)
        self.assertEqual(focused.select("abc", progress, 13), "a")
        progress["a"] = focused.record({}, "NEXT=done", 14)
        self.assertEqual(focused.select("abc", progress, 14), "b")
        self.assertEqual(focused.select("abc", progress, 912), "c")
        for _ in range(2):
            progress["c"] = focused.record(progress["c"], "NEXT=retry", 913)
        self.assertIsNone(focused.select("ac", progress, 4000))
        self.assertEqual(focused.select("abc", {"a": {"next": "started"}}, 10), "b")


if __name__ == "__main__":
    unittest.main()
