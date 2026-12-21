#!/usr/bin/env python3
"""Isolated fixtures for verify_candidate.py; no live repository actions."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("verify_candidate", HERE / "verify_candidate.py")
VC = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(VC)

PASSED = 0
FAILED = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  PASS  {label}")
    else:
        FAILED += 1
        print(f"  FAIL  {label} {detail}")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          text=True, capture_output=True).stdout.strip()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="verify-candidate-") as tmp:
        root = Path(tmp)
        repo = root / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "config", "user.name", "Candidate Fixture")
        git(repo, "config", "user.email", "fixture@example.invalid")
        (repo / "tracked.txt").write_text("fixture\n", encoding="utf-8")
        git(repo, "add", "tracked.txt")
        git(repo, "commit", "-qm", "fixture")
        sha = git(repo, "rev-parse", "HEAD")
        proof_path = root / "proof.json"

        proof = {
            "schema_version": 1,
            "review": {"independent": True, "reviewer": "reviewer-fixture",
                       "status": "PASS", "sha": sha,
                       "evidence": ["review-record:fixture"]},
            "required_checks": [{"name": "deterministic-fixture", "status": "PASS",
                                 "sha": sha, "exit_code": 0,
                                 "evidence": ["command:python3 fixture.py", "log:fixture"]}],
        }

        proof_path.write_text(json.dumps(proof), encoding="utf-8")
        got = VC.validate(repo, proof_path)
        check("valid exact-SHA proof passes and returns evidence",
              got["sha"] == sha and got["checks"][0]["evidence"] ==
              ["command:python3 fixture.py", "log:fixture"])

        def rejects(label: str, mutate, expected: str) -> None:
            candidate = json.loads(json.dumps(proof))
            mutate(candidate)
            proof_path.write_text(json.dumps(candidate), encoding="utf-8")
            try:
                VC.validate(repo, proof_path)
            except VC.ProofError as exc:
                check(label, expected in str(exc), str(exc))
            else:
                check(label, False, "accepted invalid proof")

        rejects("wrong review SHA rejected", lambda p: p["review"].update(sha="f" * 40),
                "review SHA")
        rejects("non-independent review rejected",
                lambda p: p["review"].update(independent=False), "independent")
        rejects("failed required check rejected",
                lambda p: p["required_checks"][0].update(status="FAIL"), "status")
        rejects("nonzero required-check exit rejected",
                lambda p: p["required_checks"][0].update(exit_code=1), "exit_code")
        rejects("missing evidence rejected",
                lambda p: p["required_checks"][0].update(evidence=[]), "non-empty")
        rejects("empty checks rejected", lambda p: p.update(required_checks=[]), "non-empty")
        rejects("duplicate check names rejected",
                lambda p: p["required_checks"].append(dict(p["required_checks"][0])),
                "duplicate")

        proof_path.write_text(json.dumps(proof), encoding="utf-8")
        (repo / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        try:
            VC.validate(repo, proof_path)
        except VC.ProofError as exc:
            check("dirty worktree rejected", "not clean" in str(exc), str(exc))
        else:
            check("dirty worktree rejected", False, "accepted dirty worktree")

        (repo / "untracked.txt").unlink()
        proof_path.write_text("{bad json", encoding="utf-8")
        try:
            VC.validate(repo, proof_path)
        except VC.ProofError as exc:
            check("malformed JSON rejected", "valid proof JSON" in str(exc), str(exc))
        else:
            check("malformed JSON rejected", False, "accepted malformed JSON")

    print(f"\n{PASSED} passed, {FAILED} failed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
