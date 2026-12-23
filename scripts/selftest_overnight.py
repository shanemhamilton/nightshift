#!/usr/bin/env python3
"""Deterministic isolated checks for overnight.py; external tools are mocked."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).with_name("overnight.py")
spec = importlib.util.spec_from_file_location("overnight", SCRIPT)
overnight = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(overnight)


def result(stdout: str = "", stderr: str = "", code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, stdout, stderr)


def test_resume_restart_and_forget(root: Path) -> None:
    repo = root / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    with patch.object(overnight, "git", return_value=str(root / "common")):
        first = overnight.remember(repo, "NS-7", "feature/work", "finish parser")
        second = overnight.resumes(repo)
        assert second == [first]
        path = overnight.resume_path(repo, "NS-7")
        assert json.loads(path.read_text())["next"] == "finish parser"
        assert overnight.resume_path(repo, "NS-7").exists()
        path.unlink()
        assert overnight.resumes(repo) == []


def test_plan_offline_and_candidate_dedupe(root: Path) -> None:
    repo = root / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / ".beads").mkdir()
    resume = {"id": "NS-2", "ref": "work", "next": "continue"}
    ready = [
        {"id": "NS-1", "status": "open", "priority": 1},
        {"id": "NS-2", "status": "open"},
        {"id": "NS-3", "status": "in_progress"},
        {"id": "NS-4", "status": "open", "assignee": "someone"},
    ]
    calls: list[tuple[str, ...]] = []

    def fake(argv, *, cwd, env=None):
        calls.append(tuple(argv))
        if argv[0] == "git" and "--git-common-dir" in argv:
            return result(str(root / "common"))
        if argv[:2] == ["bd", "--readonly"]:
            assert "--global" not in argv and "BEADS_DIR" not in env and "BD_DB" not in env
            return result(json.dumps(ready))
        if argv[:3] == ["gh", "pr", "list"] and "--author" in argv:
            return result(json.dumps([{"number": 10, "title": "Owned", "author": {"login": "me"}, "url": "https://example/pr/10"}]))
        if argv[:3] == ["gh", "pr", "list"]:
            return result(json.dumps([
                {"number": 11, "headRefOid": "bbb", "headRefName": "other", "title": "Bump deps", "author": {"login": "dependabot[bot]"}, "url": "https://example/pr/11"},
                {"number": 12, "headRefOid": "ccc", "headRefName": "work", "title": "Other work", "author": {"login": "someone"}, "url": "https://example/pr/12"},
            ]))
        if argv[:2] == ["git", "for-each-ref"]:
            return result("main aaa  \nwork bbb *\n")
        raise AssertionError(argv)

    with patch.dict(os.environ, {"BEADS_DIR": "/wrong", "BD_DB": "/wrong"}), patch.object(overnight, "call", side_effect=fake), \
         patch.object(overnight, "resumes", return_value=[resume, dict(resume, id="NS-5")]):
        report = overnight.run_plan(repo)
    assert [item["id"] for item in report["ready_beads"]] == ["NS-1"]
    assert {pr["number"] for pr in report["pull_requests"]} == {10, 11, 12}
    prs = {pr["number"]: pr for pr in report["pull_requests"]}
    assert prs[10]["ownership"] == "authored by current GitHub user"
    assert prs[11]["ownership"].startswith("ambiguous")
    assert prs[11]["local_head_matches"] == ["work"]
    assert prs[12]["local_head_matches"] == []
    assert report["local_branches"][1]["saved_ticket_ids"] == ["NS-2", "NS-5"]
    assert report["pull_requests"][2]["candidate_reason"] == "open PR"
    assert report["local_branches"][1]["current"] is True
    assert not report["offline"]
    detailed = json.dumps(report, ensure_ascii=False, indent=2)
    compact = json.dumps(overnight.compact_plan(report), ensure_ascii=False, separators=(",", ":"))
    compact_obj = json.loads(compact)
    assert len(compact) < len(detailed)
    assert [item["id"] for item in compact_obj["ready_beads"]] == ["NS-1"]
    assert compact_obj["resumptions"] == report["resumptions"]
    assert compact_obj["local_branches"][1]["saved_ticket_ids"] == ["NS-2", "NS-5"]
    assert compact_obj["branch_ownership"].startswith("Unverified")
    assert compact_obj["offline"] == report["offline"]
    assert compact_obj["pull_requests"][1]["headRefName"] == report["pull_requests"][1]["headRefName"]
    assert "author" not in compact_obj["pull_requests"][0] and "url" not in compact_obj["pull_requests"][0]

    with patch.object(overnight, "git", return_value=str(root / "common")), \
         patch.object(overnight, "ready_beads", return_value=ready[:1]), \
         patch.object(overnight, "call", return_value=result(code=1)) as update:
        for bead in ("NS-3", "NS-1", "NS-1"):
            try:
                overnight.claim(repo, bead, "planned")
            except (RuntimeError, ValueError):
                pass
            else:
                raise AssertionError("unconfirmed claim reported success")
        assert update.call_count == 1 and overnight.resumes(repo)[0]["id"] == "NS-1"

    with patch.object(overnight, "call", side_effect=lambda *a, **k: result(stderr="network down", code=1)), \
         patch.object(overnight, "resumes", return_value=[]):
        failed = overnight.run_plan(repo)
    assert failed["offline"]


def test_missing_local_beads_fails_closed(root: Path) -> None:
    repo = root / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    with patch.object(overnight, "git", return_value=str(root / "common")), \
         patch.object(overnight, "call", side_effect=lambda argv, **kw: result("[]" if argv[0] == "gh" else "")) as mocked, \
         patch.object(overnight, "resumes", return_value=[]):
        report = overnight.run_plan(repo)
    assert any(".beads directory missing" in line for line in report["offline"])
    assert all(call.args[0][0] != "bd" for call in mocked.call_args_list)


def test_forget_cli_and_non_bot_pr(root: Path) -> None:
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    common = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "--git-common-dir"], text=True).strip()
    if not Path(common).is_absolute():
        common = str((repo / common).resolve())
    path = Path(common) / "overnight-resume" / "NS-8.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"id":"NS-8","ref":"x","next":"y"}\n')
    done = subprocess.run([sys.executable, str(SCRIPT), "forget", "--repo", str(repo), "--id", "NS-8"],
                          capture_output=True, text=True, check=False)
    assert done.returncode == 0 and not path.exists(), done.stderr


def test_explicit_tracker(root: Path) -> None:
    root = root.resolve()
    repo = root / "child"
    (repo / ".beads").mkdir(parents=True)
    (repo / ".beads/redirect").write_text("/unrelated/.beads")
    (root / ".beads").mkdir()
    spec = json.dumps({str(repo): {"root": str(root)}})
    with patch.dict(os.environ, NIGHTSHIFT_TRACKERS=spec), patch.object(overnight, "call") as cmd, \
         patch.object(overnight, "resume_path", return_value=root / "absent"), patch.object(overnight, "remember"):
        cmd.side_effect = [result('[{"id":"A-1","status":"open"}]'), result("ok")]
        overnight.claim(repo, "A-1", "branch")
        assert [c.kwargs["cwd"] for c in cmd.call_args_list] == [root, root]
        (root / ".beads/redirect").write_text("/unexpected/.beads")
        for path in (root, repo):
            try:
                overnight.ready_beads(path)
            except RuntimeError:
                continue
            raise AssertionError("unapproved tracker accepted")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="overnight-test-") as tmp:
        root = Path(tmp)
        for name, test in [("resume restart and forget", test_resume_restart_and_forget),
                           ("offline and duplicate candidates", test_plan_offline_and_candidate_dedupe),
                           ("missing local beads fails closed", test_missing_local_beads_fails_closed),
                           ("pinned tracker", test_explicit_tracker), ("forget CLI", test_forget_cli_and_non_bot_pr)]:
            case = root / name.replace(" ", "-")
            case.mkdir()
            test(case)
            print("PASS", name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
