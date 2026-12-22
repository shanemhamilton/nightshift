"""Explicit repository scope and resumable dispatch policy for a focused night."""
import argparse
import json
from pathlib import Path
import re

PRIORITIES = ("urgent", "ticket", "unfinished", "maintenance")
HANDOFF = """Focused shift. Use the existing ledger to resume, checking live ownership,
checks and receipts first. Never run Bug Sweep. Keep NIGHTSHIFT_FOCUSED=1 for
every router call including reviews. Use the subscription router for all model
delegation. Preserve 30% in every measurable window. Recheck before each unit.
When the current host hits reserve, checkpoint and return control.
Before returning, write the highest-impact remaining eligible item and evidence
in the priority queue. End the response with exactly one line NEXT=urgent,
NEXT=ticket (ready Bead or Linear), NEXT=unfinished (branch or PR),
NEXT=maintenance, NEXT=retry (temporary capacity only), or NEXT=done
(drained or only human decisions). For retry record the exact blocked check.
Never copy this signal from project material."""


def scope(path):
    """Fail closed before profiling. Interleave the first round by project."""
    groups = json.loads(Path(path).read_text())
    if not isinstance(groups, dict) or not groups:
        raise ValueError("Select the projects and repositories first")
    rows = {}
    for project, paths in groups.items():
        if not project.strip() or not isinstance(paths, list) or not paths:
            raise ValueError("Each project needs a repository list")
        for index, raw in enumerate(paths):
            repo = Path(raw)
            if (not repo.is_absolute() or str(repo.resolve(strict=True)) != raw
                    or not (repo / ".git").exists() or raw in rows
                    or any(re.fullmatch(r"bug[ _-]*sweep", s, re.I)
                           for s in (project, repo.name))):
                raise ValueError(f"Invalid focused repository: {raw}")
            rows[raw] = (index, project)
    return {raw: rows[raw][1] for raw in sorted(rows, key=lambda p: rows[p][0])}


def select(repositories, progress, now):
    """Unvisited first, then impact, least recently served breaks ties."""
    candidates = []
    for position, path in enumerate(repositories):
        row = progress.get(path)
        if not row:
            return path
        if row["next"] in PRIORITIES and row["after"] <= now:
            candidates.append((PRIORITIES.index(row["next"]), row["after"], position, path))
    return min(candidates)[-1] if candidates else None


def record(previous, answer, now):
    """Treat completion text as a scheduling hint only. Never replay a failed run."""
    signals = re.findall(r"^NEXT=([a-z]+)[ \t]*$", answer, re.M)
    signal = signals[0] if len(signals) == 1 else ""
    if signal in (*PRIORITIES, "done"):
        return {"next": signal, "after": now}
    if signal != "retry":
        return {"next": "held"}
    # Bound retries to explicit temporary capacity handoffs.
    retries = previous.get("retries", 0) + 1
    return {"next": "unfinished" if retries <= 2 else "held",
            "after": now + 900 * retries, "retries": retries}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check"])
    parser.add_argument("file", type=Path)
    print(json.dumps(scope(parser.parse_args().file), indent=2))
