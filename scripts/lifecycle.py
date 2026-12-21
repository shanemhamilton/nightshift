#!/usr/bin/env python3
"""
lifecycle.py — manage a single automation across its whole life, on any agent.

Four verbs, one front door:
  setup   profile a project and stand up its whole suite (propose → confirm → install)
  add     add one pattern (P1..P11) to an existing suite
  remove  retire a job — DISABLE by default (reversible), --purge to archive+delete
  update  change a job's schedule / params / scope / mode / model, re-gated

Every verb is the same pipeline: mutate the suite.toml manifest → validate the
fleet → gate on approval → materialize into each target agent's registry. The
manifest is the agent-neutral source of truth; --agent {codex,claude,gemini,
cursor,all} chooses where jobs land, resolved through agent_adapters.

Default is a DRY RUN that writes nothing. --apply persists the manifest edit,
stamps the approval fingerprint for the affected job, and materializes it — the
human running --apply IS the confirmation gate.

Safety: writing active jobs requires --apply. remove never deletes by default.
Across agents the "exactly one merge authority" rule still holds: only the
designated merge agent keeps an active integrator; others get it in shadow mode.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import importlib.util
import os
import sys
import tempfile
from pathlib import Path


def _load(mod_name: str, filename: str):
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore
    return mod


PP = _load("ao_profile", "profile_project.py")
OPT = _load("ao_opt", "optimize_codex_automations.py")
MAT = _load("ao_mat", "agent_materializers.py")
ADAPTERS = MAT.agent_adapters.ADAPTERS
ALL_AGENTS = list(ADAPTERS.keys())
tomllib = OPT.tomllib


# --- manifest io -------------------------------------------------------------
def load_suite(path: Path) -> tuple[dict, list[dict]]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return data.get("suite", {}), data.get("job", [])


def save_suite(path: Path, suite: dict, jobs: list[dict], header: str = "") -> None:
    if path.exists():
        backup = path.with_suffix(path.suffix + f".bak.{OPT.timestamp()}")
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PP.serialize_suite(suite, jobs, header=header), encoding="utf-8")


def validate(suite: dict, jobs: list[dict]) -> int:
    """Run the real fleet validator against the proposed manifest state."""
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
        fh.write(PP.serialize_suite(suite, jobs))
        tmp = Path(fh.name)
    try:
        return OPT.fleet(tmp, require_approved=False)
    finally:
        tmp.unlink(missing_ok=True)


def stamp_approval(job: dict, by: str) -> None:
    job["approved_by"] = by
    job["approved_at"] = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    job["approved_fingerprint"] = PP.compute_fingerprint(job)


def find_job(jobs: list[dict], jid: str) -> dict | None:
    return next((j for j in jobs if j.get("id") == jid), None)


def integrator_id(jobs: list[dict]) -> str | None:
    j = next((j for j in jobs if j.get("phase") == "integrator"), None)
    return j.get("id") if j else None


def _auto_assign_integrator(job: dict, jobs: list[dict]) -> None:
    """A producer hands off to the suite's integrator (fleet rule 3). Sets
    hands_off_to only when the suite actually has an integrator; callers own
    the guard for *when* to (re)assign it."""
    integ = integrator_id(jobs)
    if integ:
        job["hands_off_to"] = integ


# --- materialize across agents ----------------------------------------------
def targets(agent: str) -> list[str]:
    return ALL_AGENTS if agent == "all" else [agent]


def remember_model(job: dict, agents: list[str], model: str | None) -> None:
    """Keep a provider override across later schedule-only updates."""
    if model:
        key = MAT.model_key(model)
        provider = "claude" if key == "claude_model" else "codex"
        if provider not in agents and ("codex" in agents or "claude" in agents):
            raise ValueError(f"{model} requires --agent {provider}")
        job[key] = model


def materialize_job(agents: list[str], job: dict, *, cwd: str,
                    apply: bool, home_override: str | None,
                    project: str | None = None) -> None:
    """Materialize one job onto each agent, enforcing one real merge authority."""
    merge_agent = agents[0]  # the designated keeper of merge authority
    name = MAT.naming.display_name(job, project)
    for agent in agents:
        j = dict(job)
        if j.get("merge_authority") and agent != merge_agent:
            j["mode"] = "shadow"  # cross-agent guard: only one active integrator
        res = MAT.materialize(agent, j, cwd=cwd, apply=apply,
                              home_override=home_override, project=project)
        _report(agent, name, res)


def retire_job(agents: list[str], job: dict, *, purge: bool, apply: bool,
               home_override: str | None) -> None:
    for agent in agents:
        fn = MAT.purge if purge else MAT.disable
        res = fn(agent, job, apply=apply, home_override=home_override)
        _report(agent, job["id"], res)


def _report(agent: str, jid: str, res: dict) -> None:
    line = f"  [{agent:6}] {jid:22} {res['action']:9}"
    if res.get("path"):
        line += f" -> {res['path']}"
    print(line)
    if res.get("notes"):
        print(f"           note: {res['notes']}")
    if res.get("emit"):
        print("           " + res["emit"].replace("\n", "\n           "))


# --- param parsing -----------------------------------------------------------
def parse_value(raw: str):
    low = raw.lower()
    if low in ("true", "false"):
        return low == "true"
    try:
        return int(raw)
    except ValueError:
        return raw


def parse_params(pairs: list[str] | None) -> dict:
    out: dict = {}
    for p in pairs or []:
        if "=" not in p:
            sys.exit(f"bad --param '{p}', expected key=value")
        k, v = p.split("=", 1)
        out[k] = parse_value(v)
    return out


# --- verbs -------------------------------------------------------------------
def cmd_setup(args) -> int:
    root = Path(args.path).expanduser().resolve()
    if not root.is_dir():
        print(f"Not a directory: {root}")
        return 2
    caps = PP.detect(root)
    jobs, skipped = PP.decide(caps, orchestrated=not args.classic_suite)
    PP.localize(jobs, root.name)  # project-scope ids + stamp display names
    PP.stagger_schedules(jobs, root.name)
    suite = {"project": root.name, "workspace": str(root), "state_dir": "state"}
    print(PP.rationale_text(caps, jobs, skipped) + "\n")
    if validate(suite, jobs) != 0:
        print("\nProposed suite is not internally consistent; not installing.")
        return 1
    agent = args.agent or "codex"
    for job in jobs:
        remember_model(job, targets(agent), args.model)
    if args.suite:
        suite_path = Path(args.suite).expanduser()
    elif args.local:
        suite_path = root / ".codex" / "automations" / "suite.toml"
    else:
        suite_path = OPT.suite_manifest_path(OPT.codex_home(args.home_override),
                                             suite["project"])
    if not args.apply:
        print(f"\nDry run. Re-run with --apply to write {suite_path} and install "
              f"into: {', '.join(targets(agent))}.")
        return 0
    for j in jobs:
        j["agents"] = targets(agent)
        stamp_approval(j, args.by)
    save_suite(suite_path, suite, jobs, header="# Installed by lifecycle.py setup.")
    print(f"\nWrote {suite_path}. Materializing {len(jobs)} job(s):")
    for j in jobs:
        materialize_job(targets(agent), j, cwd=suite["workspace"],
                        apply=True, home_override=args.home_override,
                        project=suite.get("project"))
    scaffolded = PP.scaffold_project_queue(Path(suite["workspace"]), suite["project"])
    if scaffolded:
        print(f"scaffolded {scaffolded}")
    return 0


def cmd_add(args) -> int:
    suite_path = Path(args.suite).expanduser()
    if not suite_path.is_file():
        print(f"No such suite: {suite_path}")
        return 2
    suite, jobs = load_suite(suite_path)
    workspace = args.workspace or suite.get("workspace")
    if not workspace:
        print("No workspace: pass --workspace or set [suite].workspace.")
        return 2
    caps = PP.detect(Path(workspace).expanduser())
    proposed, skipped = PP.decide(caps, orchestrated=(args.pattern == "P11"))
    cand = next((j for j in proposed if j.get("template") == args.pattern), None)
    if cand is None:
        reason = next((r for pid, r in skipped if pid == args.pattern), "capability missing")
        print(f"Cannot add {args.pattern}: {reason}.")
        return 1
    project = suite.get("project") or Path(workspace).name
    cand["id"] = args.id or PP.naming.namespace_id(project, cand["id"])
    cand["name"] = PP.naming.display_name(cand, project)
    if find_job(jobs, cand["id"]):
        print(f"Job id '{cand['id']}' already exists in the suite.")
        return 1
    if cand.get("phase") == "producer":
        _auto_assign_integrator(cand, jobs)
    cand.setdefault("params", {}).update(parse_params(args.param))
    agent = args.agent or "codex"
    remember_model(cand, targets(agent), args.model)
    jobs.append(cand)
    if validate(suite, jobs) != 0:
        print("\nAdding this job breaks the fleet; not written.")
        return 1
    if not args.apply:
        print(f"\nDry run. Re-run with --apply to add '{cand['id']}' "
              f"({args.pattern}) and install it.")
        return 0
    cand["agents"] = targets(agent)
    stamp_approval(cand, args.by)
    save_suite(suite_path, suite, jobs, header="# Job added by lifecycle.py add.")
    print(f"\nAdded '{cand['id']}'. Materializing:")
    materialize_job(targets(agent), cand, cwd=workspace,
                    apply=True, home_override=args.home_override,
                    project=project)
    return 0


def cmd_update(args) -> int:
    suite_path = Path(args.suite).expanduser()
    if not suite_path.is_file():
        print(f"No such suite: {suite_path}")
        return 2
    suite, jobs = load_suite(suite_path)
    job = find_job(jobs, args.id)
    if job is None:
        print(f"No job '{args.id}' in {suite_path}.")
        return 1
    if args.schedule:
        job["schedule"] = args.schedule
    if args.scope:
        job["write_scope"] = args.scope
    if args.mode:
        job["mode"] = args.mode
    agents = targets(args.agent) if args.agent else job.get("agents") or ["codex"]
    remember_model(job, agents, args.model)
    if args.param:
        job.setdefault("params", {}).update(parse_params(args.param))
    stale = job.get("approved_fingerprint") != PP.compute_fingerprint(job)
    if validate(suite, jobs) != 0:
        print("\nUpdate breaks the fleet; not written.")
        return 1
    if not args.apply:
        flag = " (safety-relevant: needs re-approval)" if stale else ""
        print(f"\nDry run{flag}. Re-run with --apply to confirm and re-install "
              f"'{args.id}'.")
        return 0
    if args.agent:
        job["agents"] = agents
    stamp_approval(job, args.by)
    save_suite(suite_path, suite, jobs, header="# Job updated by lifecycle.py update.")
    workspace = suite.get("workspace", ".")
    print(f"\nUpdated '{args.id}'. Re-materializing:")
    materialize_job(agents, job, cwd=workspace,
                    apply=True, home_override=args.home_override,
                    project=suite.get("project"))
    return 0


def cmd_remove(args) -> int:
    suite_path = Path(args.suite).expanduser()
    if not suite_path.is_file():
        print(f"No such suite: {suite_path}")
        return 2
    suite, jobs = load_suite(suite_path)
    job = find_job(jobs, args.id)
    if job is None:
        print(f"No job '{args.id}' in {suite_path}.")
        return 1
    remaining = [j for j in jobs if j.get("id") != args.id]
    dependents = [j for j in remaining if j.get("phase") in ("producer", "janitor")]
    if job.get("phase") == "integrator" and dependents and not args.reassign:
        print(f"Refusing to remove integrator '{args.id}': {len(dependents)} "
              f"producer/janitor job(s) still depend on it. Add another integrator "
              f"and pass --reassign <id>, or remove the dependents first.")
        return 1
    if args.reassign:
        if not find_job(remaining, args.reassign):
            print(f"--reassign '{args.reassign}' is not an existing job.")
            return 1
        for j in remaining:
            if j.get("phase") == "producer":
                j["hands_off_to"] = args.reassign

    if args.purge:
        new_jobs = remaining
    else:
        job["mode"] = "disabled"  # reflect the disable in the manifest
        new_jobs = jobs
    if validate(suite, new_jobs) != 0:
        print("\nRemoval would break the fleet; not written.")
        return 1
    action = "purge (archive + delete)" if args.purge else "disable (reversible)"
    if not args.apply:
        print(f"\nDry run — would {action} '{args.id}'. Re-run with --apply.")
        return 0
    if not args.purge:
        stamp_approval(job, args.by)
    save_suite(suite_path, suite, new_jobs, header="# Job retired by lifecycle.py remove.")
    print(f"\n{action} '{args.id}':")
    agents = targets(args.agent) if args.agent else (job.get("agents") or ["codex"])
    retire_job(agents, job, purge=args.purge, apply=True,
               home_override=args.home_override)
    return 0


def _resolve_adopt_suite_path(args) -> Path | None:
    """--suite as a literal existing file path wins; else treat it as a project
    slug and resolve to the suites/ manifest path for that slug.

    A bare slug (no path separators, no .toml suffix) that doesn't exist yet is
    legitimate — cmd_adopt starts a fresh manifest for it. But a string that
    looks like a PATH (contains '/' or os.sep, or ends in .toml) and doesn't
    resolve to an existing file is almost certainly a typo, not a slug; return
    None so the caller can fail clearly instead of silently reinterpreting it
    as a project slug and building a nonsensical manifest filename."""
    candidate = Path(args.suite).expanduser()
    if candidate.is_file():
        return candidate
    looks_like_path = "/" in args.suite or os.sep in args.suite or args.suite.endswith(".toml")
    if looks_like_path:
        return None
    home = OPT.codex_home(args.home_override)
    return OPT.suite_manifest_path(home, args.suite)


def cmd_adopt(args) -> int:
    if args.template != "custom" and args.template not in OPT.KNOWN_TEMPLATES:
        print(f"--template must be one of {sorted(OPT.KNOWN_TEMPLATES)} or 'custom', "
              f"got {args.template!r}.")
        return 2
    home = OPT.codex_home(args.home_override)
    live_toml = home / "automations" / args.job_id / "automation.toml"
    if not live_toml.is_file():
        print(f"No live job '{args.job_id}' at {live_toml}.")
        return 2
    data = tomllib.loads(live_toml.read_text(encoding="utf-8"))
    cwds = data.get("cwds") or []
    if not cwds:
        print(f"Live job '{args.job_id}' has no cwds; cannot infer workspace.")
        return 2
    workspace = cwds[0]
    live_prompt = data.get("prompt", "")
    schedule = MAT.rrule_to_cron(data.get("rrule", ""))

    suite_path = _resolve_adopt_suite_path(args)
    if suite_path is None:
        print(f"No such suite manifest at {args.suite!r}.")
        return 2
    if suite_path.is_file():
        suite, jobs = load_suite(suite_path)
    else:
        # --suite wasn't an existing file, so _resolve_adopt_suite_path treated
        # it as a project slug; start a fresh manifest for that project.
        suite, jobs = {"project": args.suite, "workspace": workspace}, []
    suite.setdefault("workspace", workspace)

    if find_job(jobs, args.job_id):
        print(f"Job id '{args.job_id}' already exists in {suite_path}.")
        return 1

    job = {
        "id": args.job_id,
        "template": args.template,
        "phase": args.phase,
        "schedule": schedule,
        "write_scope": args.scope or [],
        "merge_authority": bool(args.merge_authority),
        "mode": "active",
    }
    if args.template in OPT.KNOWN_TEMPLATES:
        job["template_version"] = OPT.PROTOCOL_VERSION
    else:
        job["prompt_hash"] = hashlib.sha256(live_prompt.encode("utf-8")).hexdigest()[:16]

    # A producer must hand off to the suite's integrator (fleet rule 3), same
    # as cmd_add. Only set it when the target suite already has an integrator
    # and no explicit handoff was drafted.
    if job.get("phase") == "producer" and "hands_off_to" not in job:
        _auto_assign_integrator(job, jobs)

    candidate_jobs = jobs + [job]
    if validate(suite, candidate_jobs) != 0:
        print("\nAdopting this job breaks the fleet; not written.")
        return 1

    if not args.apply:
        print(f"\nDry run. Re-run with --apply to adopt '{args.job_id}' "
              f"({args.template}) into {suite_path}.")
        return 0

    job["agents"] = targets(args.agent or "codex")
    stamp_approval(job, args.by)
    jobs.append(job)
    save_suite(suite_path, suite, jobs, header="# Job adopted by lifecycle.py adopt.")
    print(f"\nAdopted '{args.job_id}' into {suite_path} "
          f"(schedule '{schedule}', workspace '{workspace}'). Live prompt untouched.")
    return 0


# --- cli ---------------------------------------------------------------------
def _common(p, *, needs_suite=True):
    p.add_argument("--agent", default=None, choices=ALL_AGENTS + ["all"],
                   help="target agent (setup/add default: codex; update/remove "
                        "default: the job's recorded agents, else codex)")
    p.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    p.add_argument("--by", default=os.environ.get("USER", "unknown"), help="approver name")
    p.add_argument("--model", default=None, help="model to set on the job (optional)")
    p.add_argument("--home-override", default=None,
                   help="redirect the agent home dir (testing)")
    if needs_suite:
        p.add_argument("--suite", required=True, help="path to suite.toml")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Manage an automation across its lifecycle.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup", help="profile a project and install its suite")
    s.add_argument("path", nargs="?", default=".", help="project dir (default: .)")
    s.add_argument("--suite", default=None,
                   help="suite.toml output path (default: <codex-home>/automations/"
                        "suites/<project-slug>.toml)")
    s.add_argument("--local", action="store_true",
                   help="write to <repo>/.codex/automations/suite.toml instead "
                        "(ignored if --suite is given)")
    _common(s, needs_suite=False)
    s.set_defaults(func=cmd_setup)

    s.add_argument("--classic-suite", action="store_true",
                   help="install separate P1-P10 jobs instead of the default P11 orchestrator")

    a = sub.add_parser("add", help="add one pattern (P1..P11) to a suite")
    a.add_argument("--pattern", required=True, choices=sorted(OPT.KNOWN_TEMPLATES))
    a.add_argument("--id", default=None, help="override the job id")
    a.add_argument("--workspace", default=None, help="project dir (default: [suite].workspace)")
    a.add_argument("--param", action="append", help="param override key=value (repeatable)")
    _common(a)
    a.set_defaults(func=cmd_add)

    u = sub.add_parser("update", help="change a job's schedule/params/scope/mode/model")
    u.add_argument("--id", required=True, help="job id to update")
    u.add_argument("--schedule", default=None, help="new 5-field cron schedule")
    u.add_argument("--scope", action="append", help="replace write_scope (repeatable)")
    u.add_argument("--mode", default=None, choices=["active", "shadow", "disabled"])
    u.add_argument("--param", action="append", help="param override key=value (repeatable)")
    _common(u)
    u.set_defaults(func=cmd_update)

    r = sub.add_parser("remove", help="disable (default) or --purge a job")
    r.add_argument("--id", required=True, help="job id to remove")
    r.add_argument("--purge", action="store_true", help="archive state then delete the dir")
    r.add_argument("--reassign", default=None, help="integrator id to hand producers to")
    _common(r)
    r.set_defaults(func=cmd_remove)

    d = sub.add_parser("adopt", help="bring an existing LIVE job under manifest/governance "
                                     "without rewriting its prompt")
    d.add_argument("--job-id", required=True, help="the live job's id (codex automation dir name)")
    d.add_argument("--suite", required=True,
                   help="an existing suite.toml path, or a project slug to resolve/create "
                        "under <codex-home>/automations/suites/<slug>.toml")
    d.add_argument("--phase", required=True,
                   choices=["producer", "integrator", "janitor", "reflector"])
    d.add_argument("--template", required=True,
                   help="P1..P11, or 'custom' for a bespoke prompt (drift-tracked via prompt_hash)")
    d.add_argument("--merge-authority", action="store_true",
                   help="mark this job as the suite's sole merge authority")
    d.add_argument("--scope", action="append", help="write_scope entry (repeatable)")
    _common(d, needs_suite=False)
    d.set_defaults(func=cmd_adopt)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except ValueError as exc:
        print(f"Error: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
