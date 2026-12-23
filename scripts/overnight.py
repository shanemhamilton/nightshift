#!/usr/bin/env python3
"""Discover overnight work, claim ready tickets and preserve recovery links."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def call(argv: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True,
                              check=False, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(argv, 127, "", f"{type(exc).__name__}: {exc}")


def safe_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("BD_", "BEADS_")):
            env.pop(key, None)
    env.pop("GH_REPO", None)
    return env


def git(repo: Path, *args: str) -> str:
    result = call(["git", *args], cwd=repo)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "git command failed")
    return result.stdout.strip()


def state_dir(repo: Path) -> Path:
    common = Path(git(repo, "rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = (repo / common).resolve()
    return common / "overnight-resume"


def valid_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
        raise ValueError("invalid Bead ID")
    return value


def resume_path(repo: Path, bead_id: str) -> Path:
    return state_dir(repo) / (valid_id(bead_id) + ".json")


def remember(repo: Path, bead_id: str, ref: str, next_step: str) -> dict[str, Any]:
    if not ref.strip() or not next_step.strip():
        raise ValueError("ref and next step must be non-empty")
    path = resume_path(repo, bead_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"id": bead_id, "ref": ref.strip(), "next": next_step.strip(),
               "updated_at": datetime.now(timezone.utc).isoformat()}
    fd, tmp_name = tempfile.mkstemp(prefix=".resume-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return payload


def resumes(repo: Path) -> list[dict[str, Any]]:
    directory = state_dir(repo)
    entries = []
    if not directory.is_dir():
        return entries
    for path in sorted(directory.glob("*.json")):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(item, dict) and item.get("id") == path.stem and item.get("ref") and item.get("next"):
                entries.append(item)
            else:
                raise ValueError(f"invalid resume link: {path.name}")
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"unreadable resume link: {path.name}") from exc
    return entries


def tracker_root(repo: Path) -> Path:
    """A pinned parent tracker can differ from a checkout's legacy redirect."""
    spec = os.environ.get("NIGHTSHIFT_TRACKERS")
    if not spec:
        return repo
    row = json.loads(spec).get(str(repo.resolve()))
    if not isinstance(row, dict) or not isinstance(row.get("root"), str):
        raise RuntimeError("missing approved tracker mapping")
    root = Path(row["root"])
    if root.resolve() != root or root not in (repo.resolve(), *repo.resolve().parents):
        raise RuntimeError("tracker must be the approved workspace or its parent")
    db = root / ".beads"
    redirect = db / "redirect"
    if db.is_symlink() or redirect.is_symlink() or not db.is_dir():
        raise RuntimeError("tracker directory unavailable or replaced")
    target = redirect.read_text().strip() if redirect.exists() else None
    if target != row.get("redirect"):
        raise RuntimeError("tracker redirect changed")
    return root


def ready_beads(repo: Path) -> list[dict]:
    tracker = tracker_root(repo)
    if not (tracker / ".beads").is_dir():
        raise RuntimeError("local .beads directory missing; skipped bd to avoid global database")
    result = call(["bd", "--readonly", "--json", "ready", "--sort", "hybrid",
                   "--unassigned", "-n", "1000"], cwd=tracker, env=safe_env())
    if result.returncode:
        raise RuntimeError(f"bd ready unavailable (exit {result.returncode})")
    data = json.loads(result.stdout)
    if not isinstance(data, list):
        raise ValueError("expected bd ready JSON array")
    fields = ("id", "title", "priority", "created_at", "issue_type", "labels")
    return [{k: item[k] for k in fields if k in item} for item in data
            if isinstance(item, dict) and item.get("id") and item.get("status") == "open"
            and not item.get("assignee")]


def claim(repo: Path, bead_id: str, ref: str) -> dict:
    valid_id(bead_id)
    if resume_path(repo, bead_id).exists():
        raise ValueError("resume the saved item instead of claiming twice")
    if not any(item["id"] == bead_id for item in ready_beads(repo)):
        raise ValueError("ticket is no longer ready and unassigned")
    # Checkpoint first. A lost response can mean bd actually accepted the claim.
    remember(repo, bead_id, ref, "reconcile claim and verify ownership before editing")
    result = call(["bd", "update", bead_id, "--claim", "--json"], cwd=tracker_root(repo), env=safe_env())
    if result.returncode:
        raise RuntimeError("claim unconfirmed; reconcile live ownership before retry")
    return remember(repo, bead_id, ref, "verify ownership and resume implementation")


def run_plan(repo: Path) -> dict[str, Any]:
    repo = repo.resolve()
    if not (repo / ".git").exists():
        raise ValueError(f"not a git worktree: {repo}")
    report: dict[str, Any] = {"repo": str(repo), "resumptions": resumes(repo),
                              "ready_beads": [], "pull_requests": [], "local_branches": [], "offline": []}
    env = safe_env()
    try:
        resumed = {entry["id"] for entry in report["resumptions"]}
        report["ready_beads"] = [item for item in ready_beads(repo) if item["id"] not in resumed]
    except (RuntimeError, ValueError) as exc:
        report["offline"].append(str(exc))

    pr_args = ["gh", "pr", "list", "--state", "open", "--limit", "1000", "--json",
               "number,title,url,author,headRefName,headRefOid,assignees,labels,updatedAt"]
    owned = call([*pr_args[:3], "--author", "@me", *pr_args[3:]], cwd=repo, env=env)
    all_prs = call(pr_args, cwd=repo, env=env)
    if owned.returncode or all_prs.returncode:
        failed = owned if owned.returncode else all_prs
        report["offline"].append("GitHub PR discovery unavailable: " + (failed.stderr.strip() or f"exit {failed.returncode}"))
    else:
        try:
            own_entries, all_entries = json.loads(owned.stdout), json.loads(all_prs.stdout)
            if not isinstance(own_entries, list) or not isinstance(all_entries, list):
                raise ValueError("expected JSON arrays")
            seen: set[int] = set()
            for pr, owned_by_user in [(item, True) for item in own_entries] + [(item, False) for item in all_entries]:
                if not isinstance(pr, dict):
                    continue
                number = pr.get("number")
                if number in seen:
                    continue
                author = pr.get("author") or {}
                login = str(author.get("login", "")).lower() if isinstance(author, dict) else ""
                bot = login in {"dependabot", "renovate", "app/dependabot", "app/renovate", "renovate[bot]", "dependabot[bot]"}
                seen.add(number)
                pr["candidate_reason"] = ("dependency updater" if bot else
                                           "authored by current GitHub user" if owned_by_user else "open PR")
                pr["ownership"] = ("ambiguous; inspect before acting" if not owned_by_user else
                                   "authored by current GitHub user")
                report["pull_requests"].append(pr)
        except (json.JSONDecodeError, ValueError) as exc:
            report["offline"].append(f"gh returned unusable JSON: {exc}")
    branches = call(["git", "for-each-ref", "--format=%(refname:strip=2) %(objectname) %(HEAD)",
                     "refs/heads/"], cwd=repo)
    if branches.returncode:
        report["offline"].append("local branch discovery unavailable")
    else:
        by_sha: dict[str, list[str]] = {}
        for row in branches.stdout.splitlines():
            branch, sha, marker = row.split(" ", 2)
            by_sha.setdefault(sha, []).append(branch)
            tickets = [item["id"] for item in report["resumptions"] if item["ref"] == branch]
            report["local_branches"].append({
                "name": branch, "current": marker == "*", "head_sha": sha,
                "saved_ticket_ids": tickets,
                "ownership": "ambiguous; investigate ticket, history and active worktrees",
            })
        # Names can collide across forks. Even identical commits are leads, never permission.
        for pr in report["pull_requests"]:
            pr["local_head_matches"] = by_sha.get(pr.get("headRefOid"), [])
    return report


def compact_plan(report: dict[str, Any]) -> dict[str, Any]:
    """Keep actionable P11 fields while dropping verbose API metadata."""
    return {
        "repo": report["repo"],
        "resumptions": report["resumptions"],
        "ready_beads": report["ready_beads"],
        "pull_requests": [{key: pr[key] for key in (
            "number", "title", "headRefName", "headRefOid", "candidate_reason",
            "ownership", "local_head_matches") if key in pr} for pr in report["pull_requests"]],
        "branch_ownership": "Unverified. Investigate before acting.",
        "local_branches": [{k: v for k, v in branch.items() if k != "ownership"}
                           for branch in report["local_branches"]],
        "offline": report["offline"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="read-only ready work, PRs, branches and resume links")
    plan.add_argument("--repo", required=True, type=Path)
    plan.add_argument("--compact", action="store_true", help="emit a concise P11 plan")
    remember_cmd = sub.add_parser("remember", help="store a durable per-Bead resume pointer")
    remember_cmd.add_argument("--repo", required=True, type=Path)
    remember_cmd.add_argument("--id", required=True)
    remember_cmd.add_argument("--ref", required=True)
    remember_cmd.add_argument("--next", required=True, dest="next_step")
    take = sub.add_parser("claim", help="claim a ready Bead under the held project lock")
    take.add_argument("--repo", required=True, type=Path)
    take.add_argument("--id", required=True)
    take.add_argument("--ref", required=True)
    forget_cmd = sub.add_parser("forget", help="remove a completed Bead resume pointer")
    forget_cmd.add_argument("--repo", required=True, type=Path)
    forget_cmd.add_argument("--id", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "claim":
            result = claim(args.repo.resolve(), args.id, args.ref)
        elif args.command == "remember":
            result = remember(args.repo, args.id, args.ref, args.next_step)
        elif args.command == "forget":
            path = resume_path(args.repo.resolve(), args.id)
            existed = path.exists()
            path.unlink(missing_ok=True)
            result = {"id": args.id, "forgotten": existed}
        else:
            result = run_plan(args.repo)
            if args.compact:
                print(json.dumps(compact_plan(result), ensure_ascii=False, separators=(",", ":")))
                return 0
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"overnight: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
