#!/usr/bin/env python3
"""Validate exact-commit review and deterministic-check evidence.

Proof schema (JSON):
{
  "schema_version": 1,
  "review": {"independent": true, "reviewer": "agent-id",
              "status": "PASS", "sha": "<full git SHA>",
              "evidence": ["review record reference"]},
  "required_checks": [{"name": "...", "status": "PASS",
                       "sha": "<full git SHA>", "exit_code": 0,
                       "evidence": ["command/log reference"]}]
}

This is a validator only: it reads local Git metadata and the proof file; it
never executes commands declared in the proof or performs merge/release work.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

_SHA = re.compile(r"^[0-9a-f]{40}$")


class ProofError(ValueError):
    """The candidate proof is missing, malformed, or stale."""


def _git(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args], check=True, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise ProofError(f"git {' '.join(args)} failed: {detail.strip()}") from exc
    return result.stdout.strip()


def _obj(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProofError(f"{label} must be an object")
    return value


def _evidence(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ProofError(f"{label}.evidence must be a non-empty list")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ProofError(f"{label}.evidence entries must be non-empty strings")
    return value


def validate(repo: Path, proof_path: Path) -> dict[str, Any]:
    if not repo.is_dir():
        raise ProofError(f"repository path is not a directory: {repo}")
    if not proof_path.is_file():
        raise ProofError(f"proof file does not exist: {proof_path}")

    try:
        proof = json.loads(proof_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ProofError(f"cannot read valid proof JSON: {exc}") from exc
    proof = _obj(proof, "proof")
    if proof.get("schema_version") != 1:
        raise ProofError("schema_version must be 1")

    head = _git(repo, "rev-parse", "HEAD")
    if not _SHA.fullmatch(head):
        raise ProofError("repository HEAD is not a full 40-character SHA")
    if _git(repo, "status", "--porcelain"):
        raise ProofError("worktree is not clean")

    review = _obj(proof.get("review"), "review")
    if review.get("independent") is not True:
        raise ProofError("review.independent must be true")
    if not isinstance(review.get("reviewer"), str) or not review["reviewer"].strip():
        raise ProofError("review.reviewer must be a non-empty reviewer ID")
    if review.get("status") != "PASS":
        raise ProofError("independent review status must be PASS")
    if review.get("sha") != head:
        raise ProofError("independent review SHA does not match live HEAD")
    review_evidence = _evidence(review.get("evidence"), "review")

    checks = proof.get("required_checks")
    if not isinstance(checks, list) or not checks:
        raise ProofError("required_checks must be a non-empty list")
    names: set[str] = set()
    checked: list[dict[str, Any]] = []
    for index, raw_check in enumerate(checks):
        label = f"required_checks[{index}]"
        check = _obj(raw_check, label)
        name = check.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ProofError(f"{label}.name must be a non-empty string")
        if name in names:
            raise ProofError(f"duplicate required check name: {name}")
        names.add(name)
        if check.get("status") != "PASS":
            raise ProofError(f"required check {name!r} status must be PASS")
        if check.get("sha") != head:
            raise ProofError(f"required check {name!r} SHA does not match live HEAD")
        if type(check.get("exit_code")) is not int or check["exit_code"] != 0:
            raise ProofError(f"required check {name!r} exit_code must be 0")
        checked.append({"name": name, "evidence": _evidence(check.get("evidence"), label)})

    return {"sha": head, "reviewer": review["reviewer"],
            "review_evidence": review_evidence, "checks": checked}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path, help="candidate Git repository")
    parser.add_argument("--proof", required=True, type=Path, help="JSON evidence file")
    args = parser.parse_args(argv)
    try:
        result = validate(args.repo.resolve(), args.proof.resolve())
    except ProofError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"result": "PASS", **result}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
