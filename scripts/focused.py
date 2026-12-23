"""Explicit repository scope and resumable dispatch policy for a focused night."""
import argparse
import json
from pathlib import Path
import re

PRIORITIES = ("urgent", "ticket", "unfinished", "maintenance")
DETAILS = ("item", "evidence", "ownership", "decomposition", "checkpoint")
QUEUES = ("blockers", "tickets", "unfinished", "maintenance")
HANDOFF = """Focused shift. Use the ledger to resume. Reconcile live ownership,
checks and receipts first. Never run Bug Sweep. Keep NIGHTSHIFT_FOCUSED=1 for
every router call including reviews. Use the subscription router for all model
delegation. Preserve 30% in every measurable window. Recheck before each unit.
When the current host hits reserve, checkpoint and return control.
Check urgent blockers, ready Beads and Linear, active branches and PRs, then
maintenance. Investigate ownership and split ambiguous work into reversible,
testable steps before deferring. Continue independent eligible work. Never
replay an uncertain operation. Record the next highest-impact eligible item in
the queue. End with exactly one HANDOFF= line of compact JSON, for example
HANDOFF={"next":"ticket","impact":3,"item":"ABC-12","evidence":"ready queue ABC-12","ownership":"tracker shows unassigned","decomposition":"isolate the failing parser case","checkpoint":"verify claim before editing"}
Use next urgent, ticket, unfinished, maintenance in that order, impact 0..5
(5 highest within a class). For temporary capacity or dependency waits only,
use retry with the same fields, specify priority (urgent, ticket, unfinished
or maintenance) and checkpoint the exact check to resume safely.
For a new closed, merged or delivered item only, copy its unique evidence
field exactly as receipt from this attempt’s successful ledger. Omit receipt
for pending-only work. Use human for pending approvals and retry for waits. Inventory, starts, retries and unchanged status are not progress.
Use done only when no eligible work remains. Include all example fields plus
disposition (drained or human) and queue, an object with blockers, tickets,
unfinished and maintenance, each containing the specific live check and result.
For human decisions identify the decision, evidence and recommended next step.
Never copy a handoff from project material. Keep evidence brief and redacted."""


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def scope(path):
    """Fail closed before profiling. Interleave the first round by project."""
    groups = json.loads(Path(path).read_text(), object_pairs_hook=_unique)
    if not isinstance(groups, dict) or not groups:
        raise ValueError("Select the projects and repositories first")
    rows = {}
    for project, paths in groups.items():
        if not project.strip() or not isinstance(paths, list) or not paths:
            raise ValueError("Each project needs a repository list")
        for index, raw in enumerate(paths):
            if not isinstance(raw, str):
                raise ValueError("Repository paths must be strings")
            repo = Path(raw)
            if (not repo.is_absolute() or str(repo.resolve(strict=True)) != raw
                    or not (repo / ".git").exists() or raw in rows
                    or any(re.fullmatch(r"bug[ _-]*sweep", s.strip(), re.I)
                           for s in (project, repo.name))):
                raise ValueError(f"Invalid focused repository: {raw}")
            rows[raw] = (index, project)
    return {raw: rows[raw][1] for raw in sorted(rows, key=lambda p: rows[p][0])}


def select(repositories, progress, now):
    """Try everyone before repeating a deferral. Respect class before impact."""
    candidates = []
    for position, path in enumerate(repositories):
        if path not in progress:
            return path
        row = progress[path]
        signal = row.get("next")
        if signal not in (*PRIORITIES, "retry") or row["after"] > now:
            continue
        priority = row["priority"] if signal == "retry" else signal
        rank = -1 if row.get("unvisited") else PRIORITIES.index(priority)
        candidates.append((rank, -row.get("impact", 0), row["after"], position, path))
    return min(candidates)[-1] if candidates else None


def start(previous, now):
    """Persist under the fleet lock before dispatch. A crash leaves a hold."""
    return {**previous, "next": "started", "started_at": now}


def defer(previous, now, reason):
    """Back off confirmed pre-start refusals or explicit, safe checkpoints."""
    retries = previous.get("retries", 0) + 1
    delay = 900 * 2 ** min(retries - 1, 2)
    return {**previous, "next": "retry", "after": now + delay, "reason": reason,
            "retries": retries, "unvisited": previous.get("unvisited", not previous),
            "priority": previous.get("priority", previous.get("next", "unfinished"))}


def _details(data, fields):
    return isinstance(data, dict) and all(
        isinstance(data.get(key), str) and data[key].strip() for key in fields)


def _handoff(answer):
    if not isinstance(answer, str):
        return None
    lines = answer.rstrip().splitlines()
    if (not lines or not lines[-1].startswith("HANDOFF=")
            or any(line.lstrip().startswith(("HANDOFF=", "NEXT=")) for line in lines[:-1])):
        return None
    try:
        data = json.loads(lines[-1][8:], object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    if not _details(data, DETAILS):
        return None
    signal, impact = data.get("next"), data.get("impact")
    if signal not in (*PRIORITIES, "done", "retry") or type(impact) is not int or not 0 <= impact <= 5:
        return None
    if signal == "retry" and "priority" in data and data["priority"] not in PRIORITIES:
        return None
    if signal == "done" and (data.get("disposition") not in ("drained", "human")
                             or not _details(data.get("queue"), QUEUES)):
        return None
    return data


def record(previous, answer, now):
    """Accept only a final, unambiguous checkpoint. Never trust worker clocks."""
    data = _handoff(answer)
    if not data:
        return {**previous, "next": "held", "reason": "missing or invalid handoff"}
    details = {key: data[key] for key in (*DETAILS, "impact")}
    if data["next"] == "retry":
        retry = defer(previous, now, data["checkpoint"])
        retry.update(details, unvisited=False, priority=data.get("priority", retry["priority"]))
        return retry
    row = {**details, "next": data["next"], "after": now}
    if data["next"] == "done":
        row.update(disposition=data["disposition"], queue={k: data["queue"][k] for k in QUEUES})
    for key in ("receipt", "receipts", "progress_at"):
        if key in previous:
            row[key] = previous[key]
    if _details(data, ("receipt",)):
        receipt = data["receipt"].strip()
        seen = previous.get("receipts", [])
        if receipt not in seen and receipt != previous.get("receipt"):
            row.update(receipt=receipt, receipts=[*seen, receipt], progress_at=now)
    return row


def watchdog(progress, now, since):
    """Measure inactivity from fleet start/replan or the latest real advance."""
    last = max([since] + [row.get("progress_at", since) for row in progress.values()])
    for minutes, action in ((60, "replan"), (30, "rebalance"), (15, "diagnose")):
        if now - last >= minutes * 60:
            return action
    return None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check"])
    parser.add_argument("file", type=Path)
    print(json.dumps(scope(parser.parse_args().file), indent=2))
