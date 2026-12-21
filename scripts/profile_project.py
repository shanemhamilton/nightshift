#!/usr/bin/env python3
"""
profile_project.py — the executable composer side of the Automation Optimizer.

Two subcommands:

  profile  Read-only capability detection on a project, then emit a draft
           suite.toml (the coordinated automation suite) plus a plain-English
           rationale. By default, git-backed projects are proposed as one P11
           project orchestrator that runs producer/integrator/janitor/reflector
           lanes under one lock. --classic-suite emits the older separate-job
           shape. Picks only the patterns whose capabilities are present and
           degrades the rest to "skipped, with reason" — never guesses commands.
           The suite is always structurally valid for the fleet validator.

  approve  Stamp approval fingerprints into a suite.toml after a human has
           confirmed it. Implements the "confirm-once, then autonomous" gate.

Safety: `profile` does not modify the repo. It only reads files, checks which
tools are on PATH, and runs a couple of read-only `git` queries. It writes a
suite.toml only when you pass --out. `approve` writes only to the manifest.

Detection is by capability presence (files, config, tools on PATH) — it never
executes test/scan commands; running those is the automation's own runtime job.

Pairs with optimize_codex_automations.py (same fingerprint definition; keep the
FINGERPRINT_FIELDS list and BLOCK-independent format in lockstep across both).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import naming

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    try:
        import tomli as tomllib
    except ModuleNotFoundError:
        sys.exit("Needs Python 3.11+ (tomllib) or `pip install tomli`.")

TEMPLATE_VERSION = 4

# Phase schedules (cron) — keep producer < integrator < janitor < reflector.
PHASE_SCHEDULE = {
    "producer": "0 1 * * *",
    "integrator": "0 3 * * *",
    "janitor": "0 4 * * *",
    "reflector": "0 5 * * *",
}

# Single source of truth for the approval fingerprint: import the optimizer's
# definition rather than re-declaring it, so the two can never drift.
_OPT_PATH = Path(__file__).resolve().parent / "optimize_codex_automations.py"
_opt_spec = importlib.util.spec_from_file_location("ao_opt", _OPT_PATH)
OPT = importlib.util.module_from_spec(_opt_spec)
_opt_spec.loader.exec_module(OPT)  # type: ignore[union-attr]
FINGERPRINT_FIELDS = OPT.FINGERPRINT_FIELDS

INTEGRATOR_ID = "repo-hygiene"

# Per-stack source scopes used to give producers a meaningful write_scope.
STACK_SCOPES = {
    "node": ["src/**", "lib/**", "test/**", "tests/**", "__tests__/**"],
    "swift/ios": ["Sources/**", "Tests/**", "**/*.swift"],
    "python": ["src/**", "tests/**", "**/*.py"],
    "ruby": ["app/**", "lib/**", "spec/**"],
    "go": ["**/*.go"],
    "rust": ["src/**", "tests/**"],
    "java/kotlin": ["src/**"],
}

# Write scope for P10 (documentation-sync): user-facing docs only. Deliberately
# excludes the agent-instruction files (CLAUDE.md/AGENTS.md/GEMINI.md/.cursor/rules)
# and source code — those belong to P8 and P6 respectively.
DOCS_SCOPES = ["README*", "docs/**", "CHANGELOG*", "openapi*", "swagger*", "*.openapi.*"]


# --- small read-only helpers -------------------------------------------------
def _exists(root: Path, *names: str) -> str | None:
    for n in names:
        if (root / n).exists():
            return n
    return None


def _glob_any(root: Path, *patterns: str) -> str | None:
    for pat in patterns:
        for m in root.glob(pat):
            return m.name
    return None


def _which(name: str) -> bool:
    return shutil.which(name) is not None


def _git(root: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0:
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


# --- detection ---------------------------------------------------------------
def detect(root: Path) -> dict:
    caps: dict = {"evidence": {}}

    # git + default branch
    is_git = (root / ".git").exists() or _git(root, "rev-parse", "--is-inside-work-tree") == "true"
    caps["git"] = is_git
    branch = None
    if is_git:
        head = _git(root, "symbolic-ref", "refs/remotes/origin/HEAD")
        if head:
            branch = head.rsplit("/", 1)[-1]
            caps["evidence"]["default_branch"] = f"origin/HEAD → {branch}"
        if not branch:
            branches = (_git(root, "branch", "--format=%(refname:short)") or "").split()
            for cand in ("main", "master"):
                if cand in branches:
                    branch = cand
                    caps["evidence"]["default_branch"] = f"local branch '{cand}'"
                    break
        if not branch:
            branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD") or "main"
            caps["evidence"]["default_branch"] = f"current branch '{branch}'"
    else:
        branch = "main"
        caps["evidence"]["default_branch"] = "no git repo; assumed 'main'"
    caps["default_branch"] = branch

    # stacks
    stacks = []
    stack_checks = [
        ("node", lambda: _exists(root, "package.json")),
        ("swift/ios", lambda: _exists(root, "Package.swift") or _glob_any(root, "*.xcodeproj", "*.xcworkspace")),
        ("python", lambda: _exists(root, "pyproject.toml", "setup.py", "setup.cfg",
                                   "requirements.txt", "Pipfile", "poetry.lock",
                                   "uv.lock", "pixi.toml")),
        ("ruby", lambda: _exists(root, "Gemfile")),
        ("go", lambda: _exists(root, "go.mod")),
        ("rust", lambda: _exists(root, "Cargo.toml")),
        ("java/kotlin", lambda: _exists(root, "pom.xml", "build.gradle", "build.gradle.kts")),
    ]
    for name, check in stack_checks:
        ev = check()
        if ev:
            stacks.append(name)
            caps["evidence"][f"stack:{name}"] = ev
    caps["stacks"] = stacks

    # test safety net
    test_dir = _exists(root, "tests", "test", "Tests", "spec", "__tests__")
    selftest = _glob_any(root, "scripts/selftest_*.py", "scripts/selftest_*.sh",
                         "scripts/selftest_*.js", "scripts/selftest_*.ts",
                         "scripts/selftest_*.swift")
    caps["test_net"] = bool((test_dir and stacks) or selftest)
    if test_dir:
        caps["evidence"]["test_net"] = f"{test_dir}/ present"
    elif selftest:
        caps["evidence"]["test_net"] = f"{selftest} present"

    # CI gate
    ci = _glob_any(root, ".github/workflows/*.yml", ".github/workflows/*.yaml") \
        or _exists(root, ".gitlab-ci.yml", ".circleci/config.yml")
    caps["ci_gate"] = bool(ci)
    if ci:
        caps["evidence"]["ci_gate"] = ci

    # tracker
    # A binary on PATH says nothing about this repo's tracker setup. Require
    # project-local Beads configuration before advertising tracker maintenance.
    tracker = bool(_exists(root, ".beads"))
    caps["tracker"] = tracker
    if tracker:
        caps["evidence"]["tracker"] = ".beads configuration present"

    dependency_manifest = _exists(
        root, "package.json", "pyproject.toml", "requirements.txt", "Pipfile",
        "Gemfile", "go.mod", "Cargo.toml", "pom.xml", "build.gradle",
        "build.gradle.kts", "Package.swift")
    caps["dependency_updates"] = bool(dependency_manifest)
    if dependency_manifest:
        caps["evidence"]["dependency_updates"] = dependency_manifest

    # UI driver for P2
    ios_sim = ("swift/ios" in stacks) and _which("xcrun")
    web_e2e = _glob_any(root, "playwright.config.*", "cypress.config.*", "cypress.json") \
        or _exists(root, "e2e")
    caps["ui_driver"] = bool(ios_sim or web_e2e)
    if ios_sim:
        caps["evidence"]["ui_driver"] = "iOS simulator (xcrun + Xcode project)"
    elif web_e2e:
        caps["evidence"]["ui_driver"] = f"web e2e harness ({web_e2e})"

    # security scanner for P7
    # npm audit ships with npm itself, so any JS lockfile qualifies unconditionally.
    npm_lockfile = _exists(root, "package-lock.json", "yarn.lock", "pnpm-lock.yaml")
    # For python/ruby/go/rust there is no bundled audit command — a lockfile alone
    # doesn't mean scanning is possible. Only claim the capability when the actual
    # audit tool is on PATH, and name that tool (not just the lockfile) as evidence.
    ECOSYSTEM_AUDIT_TOOLS = {
        "Gemfile.lock": ("bundler-audit", "bundle-audit"),
        "poetry.lock": ("pip-audit",),
        "requirements.txt": ("pip-audit",),
        "pyproject.toml": ("pip-audit",),
        "go.sum": ("govulncheck",),
        "Cargo.lock": ("cargo-audit",),
    }
    audited_tool = None
    audited_lockfile = None
    for fname, tools in ECOSYSTEM_AUDIT_TOOLS.items():
        if not (root / fname).exists():
            continue
        found_tool = next((t for t in tools if _which(t)), None)
        if found_tool:
            audited_tool = found_tool
            audited_lockfile = fname
            break
    secret_scan = _which("gitleaks") or _which("trufflehog") or _exists(root, ".gitleaks.toml")
    sast = _which("semgrep") or _exists(root, ".semgrep.yml", ".semgrep")
    if npm_lockfile:
        scanner_ev = f"npm audit (lockfile: {npm_lockfile})"
    elif audited_tool:
        # Name the covered lockfile explicitly: a repo can have multiple
        # ecosystem lockfiles (e.g. Gemfile.lock + Cargo.lock), and this
        # loop stops at the first one with a tool on PATH — so "<tool> on
        # PATH" alone doesn't say which ecosystem is actually protected.
        scanner_ev = f"{audited_tool} on PATH (covers {audited_lockfile})"
    elif secret_scan:
        scanner_ev = "secret scanner"
    elif sast:
        scanner_ev = "SAST (semgrep)"
    else:
        scanner_ev = None
    caps["security_scanner"] = bool(npm_lockfile or audited_tool or secret_scan or sast)
    if scanner_ev:
        caps["evidence"]["security_scanner"] = scanner_ev

    # linter / complexity signal for P6
    linter = _exists(root, ".eslintrc", ".eslintrc.js", ".eslintrc.json", ".eslintrc.yml",
                     "eslint.config.js", "eslint.config.mjs", ".flake8", "ruff.toml",
                     ".ruff.toml", ".rubocop.yml", ".swiftlint.yml", ".golangci.yml",
                     ".golangci.yaml")
    caps["linter"] = bool(linter)
    if linter:
        caps["evidence"]["linter"] = linter

    # documentation surface for P10: a README, a docs/ tree, an API spec, or a
    # docs generator config — any of these is a surface worth keeping in sync.
    doc_surface = _glob_any(root, "README*") or _exists(root, "docs") \
        or _glob_any(root, "openapi.*", "swagger.*", "*.openapi.*")
    doc_generator = _exists(root, "mkdocs.yml", "mkdocs.yaml", "typedoc.json",
                            "book.toml") \
        or _glob_any(root, "docusaurus.config.*", "docs/conf.py", ".vitepress/config.*")
    caps["docs_surface"] = bool(doc_surface or doc_generator)
    if doc_surface:
        caps["evidence"]["docs_surface"] = doc_surface
    if doc_generator:
        caps["docs_generator"] = doc_generator
        caps["evidence"]["docs_generator"] = doc_generator

    # source scopes
    scopes: list[str] = []
    for s in stacks:
        scopes.extend(STACK_SCOPES.get(s, []))
    caps["source_scopes"] = sorted(set(scopes)) or ["**"]
    return caps


# --- decision ----------------------------------------------------------------
def _job(jid, template, phase, *, merge_authority=False, write_scope=None,
         hands_off_to=None, mode="active", params=None) -> dict:
    j = {
        "id": jid,
        "template": template,
        "template_version": TEMPLATE_VERSION,
        "phase": phase,
        "merge_authority": merge_authority,
        "schedule": PHASE_SCHEDULE[phase],
        "write_scope": write_scope or ["**"],
    }
    if hands_off_to:
        j["hands_off_to"] = hands_off_to
    j["mode"] = mode
    if params:
        j["params"] = params
    return j


def decide_classic(caps: dict) -> tuple[list[dict], list[tuple[str, str]]]:
    jobs: list[dict] = []
    skipped: list[tuple[str, str]] = []
    src = caps["source_scopes"]

    if not caps["git"]:
        # Without git there is no branch to merge/clean; only the reflectors are safe.
        jobs.append(_job("collab-meta-learner", "P5", "reflector",
                         write_scope=["AGENTS.md", "**/memory.md"],
                         params={"lookback_hours": 24}))
        jobs.append(_job("devenv-reflector", "P8", "reflector",
                         write_scope=["CLAUDE.md", "AGENTS.md", "GEMINI.md",
                                      ".cursor/rules", ".claude/**", "**/memory.md"],
                         params={"lookback_hours": 24, "max_edits": 3}))
        for pid, name in [("P1", "coverage-and-quality ratchet"),
                          ("P2", "product-value loop"), ("P3", "repo-hygiene integrator"),
                          ("P4", "leftover resolver"), ("P6", "code-simplification"),
                          ("P7", "code-security sweep"), ("P10", "documentation-sync ratchet")]:
            skipped.append((pid, f"{name}: not a git repo — nothing to branch/merge/clean"))
        return jobs, skipped

    # producers
    if caps["test_net"]:
        jobs.append(_job("coverage-ratchet", "P1", "producer", write_scope=src,
                         hands_off_to=INTEGRATOR_ID,
                         params={"coverage_floor": 75, "max_units": 5}))
    else:
        skipped.append(("P1", "coverage-and-quality ratchet: no test runner / coverage "
                              "capability detected"))

    if caps["ui_driver"]:
        jobs.append(_job("product-value-loop", "P2", "producer", write_scope=src,
                         hands_off_to=INTEGRATOR_ID, params={"max_loops": 10}))
    else:
        skipped.append(("P2", "product-value loop: no runnable UI driver (iOS simulator "
                              "or web e2e harness) detected"))

    if caps["test_net"] and caps["linter"]:
        jobs.append(_job("code-simplification", "P6", "producer", write_scope=src,
                         hands_off_to=INTEGRATOR_ID, params={"max_changesets": 5}))
    elif caps["linter"]:
        skipped.append(("P6", "code-simplification: linter present but no test safety net "
                              "to prove behavior-preserving refactors"))
    else:
        skipped.append(("P6", "code-simplification: no complexity signal / linter detected"))

    if caps["security_scanner"]:
        jobs.append(_job("code-security", "P7", "producer", write_scope=["**"],
                         hands_off_to=INTEGRATOR_ID,
                         params={"auto_fix_max_severity": "low",
                                 "escalate_at_or_above": "high", "max_units": 5}))
    else:
        skipped.append(("P7", "code-security sweep: no scanner detected — enable npm audit / "
                              "pip-audit / gitleaks / semgrep, then re-profile"))

    if caps["docs_surface"]:
        jobs.append(_job("docs-sync", "P10", "producer", write_scope=DOCS_SCOPES,
                         hands_off_to=INTEGRATOR_ID,
                         params={"max_docsets": 5, "require_doc_build": True,
                                 "include_inline_docstrings": False}))
    else:
        skipped.append(("P10", "documentation-sync ratchet: no documentation surface "
                               "(README, docs/, API spec, or docs generator) detected"))

    has_producers = any(j["phase"] == "producer" for j in jobs)

    # Runtime proof, not configuration discovery, determines merge eligibility.
    jobs.append(_job(INTEGRATOR_ID, "P3", "integrator", merge_authority=True,
                     write_scope=["**"],
                     params={"default_branch": caps["default_branch"], "clean_after": True}))

    # janitor only if there is produced work to clean up after
    if has_producers:
        jobs.append(_job("leftover-resolver", "P4", "janitor", write_scope=["**"],
                         params={"safe_fix_only": True, "max_units": 5}))
    else:
        skipped.append(("P4", "leftover resolver: no producers in this suite, so there are "
                              "no producer leftovers to resolve yet"))

    # reflectors always: P5 tunes collaboration → memory; P8 keeps the
    # instruction files + dev tooling current → instructions / approval-queued config.
    jobs.append(_job("collab-meta-learner", "P5", "reflector",
                     write_scope=["AGENTS.md", "**/memory.md"],
                     params={"lookback_hours": 24}))
    jobs.append(_job("devenv-reflector", "P8", "reflector",
                     write_scope=["CLAUDE.md", "AGENTS.md", "GEMINI.md",
                                  ".cursor/rules", ".claude/**", "**/memory.md"],
                     params={"lookback_hours": 24, "max_edits": 3}))
    return jobs, skipped


def decide(caps: dict, *, orchestrated: bool = True) -> tuple[list[dict], list[tuple[str, str]]]:
    """Choose the suite shape for a project.

    Default composer behavior is now one P11 project orchestrator for git-backed
    projects. The classic P1/P2/P3/... jobs remain available for explicit
    lifecycle adds and `--classic-suite` setup/profile flows.
    """
    if not orchestrated or not caps["git"]:
        return decide_classic(caps)

    skipped: list[tuple[str, str]] = []
    producers: list[str] = []

    if caps["test_net"]:
        producers.append("P1 coverage-and-quality")
    else:
        skipped.append(("P1", "coverage-and-quality lane disabled: no test runner / "
                              "coverage capability detected"))

    if caps["ui_driver"]:
        producers.append("P2 product-value")
    else:
        skipped.append(("P2", "product-value lane disabled: no runnable UI driver "
                              "(iOS simulator or web e2e harness) detected"))

    if caps["test_net"] and caps["linter"]:
        producers.append("P6 code-simplification")
    elif caps["linter"]:
        skipped.append(("P6", "code-simplification lane disabled: linter present but "
                              "no test safety net to prove behavior-preserving refactors"))
    else:
        skipped.append(("P6", "code-simplification lane disabled: no complexity signal / "
                              "linter detected"))

    if caps["security_scanner"] or caps.get("dependency_updates"):
        producers.append("P7 code-security")
    else:
        skipped.append(("P7", "code-security lane disabled: no scanner detected — enable "
                              "npm audit / pip-audit / gitleaks / semgrep, then re-profile"))

    if caps["docs_surface"]:
        producers.append("P10 documentation-sync")
    else:
        skipped.append(("P10", "documentation-sync lane disabled: no documentation surface "
                               "(README, docs/, API spec, or docs generator) detected"))

    if caps.get("dependency_updates"):
        producers.append("Dependencies")
    if caps.get("tracker"):
        producers.append("Beads")

    enabled = producers + ["P3 repo-hygiene integrator"]
    if producers:
        enabled.append("P4 leftover resolver")
    enabled += ["P5 collaboration meta-learner", "P8 dev-environment reflector"]

    mode = "active"
    skipped.append(("P11", "project orchestrator selected: individual P1-P10 lanes run "
                           "inside one lock-owning scheduled job; use --classic-suite "
                           "or lifecycle add for separate jobs"))

    jobs = [_job(
        "project-orchestrator", "P11", "integrator", merge_authority=True,
        write_scope=["**"], mode=mode,
        params={
            "default_branch": caps["default_branch"],
            "enabled_lanes": ", ".join(enabled),
            "producer_lanes": ", ".join(producers) if producers else "none",
            "reflector_lanes": "P5 collaboration meta-learner, P8 dev-environment reflector",
            "janitor_enabled": bool(producers),
            "max_total_units": 12,
        },
    )]
    # One orchestrator job runs the whole suite, so schedule it at the producer
    # window rather than the old integrator window.
    jobs[0]["schedule"] = PHASE_SCHEDULE["producer"]
    return jobs, skipped


# --- project-queue scaffold ---------------------------------------------------
PROJECT_QUEUE_TEMPLATE = """# Project queue — {project}

## Objectives
_Human-editable. What this project's automations should drive toward. One bullet each._
- (add objectives here)

## Open threads
_Machine-maintained by automations (escalation/closeout). One `### <thread-id>` block per open thread; fields: owner_job, status (open|parked|resolved), next_action, first_seen (ISO date)._
"""


def scaffold_project_queue(workspace: Path, project: str) -> Path | None:
    """Ensure `<workspace>/.codex/automations/PROJECT-QUEUE.md` exists.

    Writes the scaffold ONLY if the file is not already there — never overwrites
    human-edited objectives or machine-maintained open threads. Returns the path
    when it created the file, None when it already existed.
    """
    path = Path(workspace) / ".codex" / "automations" / "PROJECT-QUEUE.md"
    if path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PROJECT_QUEUE_TEMPLATE.format(project=project), encoding="utf-8")
    return path


# --- project-scope ids + display names ---------------------------------------
def localize(jobs: list[dict], project: str) -> list[dict]:
    """Project-scope every job id and stamp a human display name, in place.

    Codex/Claude/Gemini registries are global, so generic ids would collide
    across projects; namespacing keeps each suite in its own directory. Producer
    `hands_off_to` is rewritten with the same rule so it still points at the
    namespaced integrator. Id/name are outside FINGERPRINT_FIELDS, so this never
    changes a job's approval fingerprint.
    """
    for j in jobs:
        j["id"] = naming.namespace_id(project, j["id"])
        if j.get("hands_off_to"):
            j["hands_off_to"] = naming.namespace_id(project, j["hands_off_to"])
        j["name"] = naming.display_name(j, project)
    return jobs


# --- schedule staggering -----------------------------------------------------
# Minutes between jobs that share a phase. 13 is coprime with 60, so
# `base + i*STEP (mod 60)` yields a distinct minute for every job in a phase.
SCHEDULE_STAGGER_STEP = 13


def _project_minute_base(project: str) -> int:
    """Deterministic 0..6 minute base, stable across runs (no randomness), so two
    projects' same-phase jobs don't all land on the same minute."""
    h = int(hashlib.sha256((project or "").encode("utf-8")).hexdigest(), 16)
    return h % 7


def stagger_schedules(jobs: list[dict], project: str) -> list[dict]:
    """Spread cron MINUTES so jobs that touch the same repos never trigger at the
    same instant (the overnight-collision root cause). Phase HOURS are preserved,
    so the fleet phase-ordering-by-hour check still holds; only the minute moves.
    Generator-only: installed jobs keep their schedules until regenerated. Runs
    BEFORE approval stamping because `schedule` is a FINGERPRINT_FIELD."""
    base = _project_minute_base(project)
    idx_by_phase: dict[str, int] = {}
    for j in sorted(jobs, key=lambda x: x.get("id", "")):
        sched = j.get("schedule")
        parts = sched.split() if isinstance(sched, str) else []
        if len(parts) != 5:
            continue
        phase = j.get("phase", "")
        idx = idx_by_phase.get(phase, 0)
        idx_by_phase[phase] = idx + 1
        parts[0] = str((base + idx * SCHEDULE_STAGGER_STEP) % 60)
        j["schedule"] = " ".join(parts)
    return jobs


# --- fingerprint: reuse the optimizer's definition (single source of truth) ---
compute_fingerprint = OPT.compute_fingerprint


# --- minimal TOML emitter (for our known structure) --------------------------
def _toml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _toml_val(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, str):
        return _toml_str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_val(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{k} = {_toml_val(val)}" for k, val in v.items()) + " }"
    raise TypeError(f"unserializable: {v!r}")


JOB_KEY_ORDER = ["id", "name", "template", "template_version", "phase", "merge_authority",
                 "schedule", "write_scope", "hands_off_to", "mode", "params",
                 "approved_by", "approved_at", "approved_fingerprint"]


def serialize_suite(suite: dict, jobs: list[dict], header: str = "") -> str:
    out = []
    if header:
        out.append(header.rstrip() + "\n")
    out.append("[suite]")
    for k, v in suite.items():
        out.append(f"{k} = {_toml_val(v)}")
    out.append("")
    for job in jobs:
        out.append("[[job]]")
        for k in JOB_KEY_ORDER:
            if k in job:
                out.append(f"{k} = {_toml_val(job[k])}")
        for k, v in job.items():  # any unexpected extras, deterministically
            if k not in JOB_KEY_ORDER:
                out.append(f"{k} = {_toml_val(v)}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def rationale_text(caps: dict, jobs: list[dict], skipped: list[tuple[str, str]]) -> str:
    lines = ["Capability evidence:"]
    for k, v in caps["evidence"].items():
        lines.append(f"  - {k}: {v}")
    lines.append("")
    lines.append("Included automations:")
    for j in jobs:
        auth = " [SOLE MERGE AUTHORITY]" if j.get("merge_authority") else ""
        label = f"{j['name']} [{j['id']}]" if j.get("name") else j["id"]
        lines.append(f"  - {label} ({j['template']}, {j['phase']}, mode={j.get('mode','active')}){auth}")
    lines.append("")
    lines.append("Skipped / notes:")
    for pid, reason in skipped:
        lines.append(f"  - {pid}: {reason}")
    return "\n".join(lines)


# --- subcommands -------------------------------------------------------------
def cmd_profile(args) -> int:
    root = Path(args.path).expanduser().resolve()
    if not root.is_dir():
        print(f"Not a directory: {root}")
        return 2
    caps = detect(root)
    jobs, skipped = decide(caps, orchestrated=not args.classic_suite)
    localize(jobs, root.name)  # project-scope ids + stamp display names
    stagger_schedules(jobs, root.name)  # distinct cron minutes; no same-repo collisions
    suite = {"project": root.name, "workspace": str(root), "state_dir": "state"}
    rationale = rationale_text(caps, jobs, skipped)
    header = ("# Generated by profile_project.py — DRAFT, pending confirmation.\n"
              "# Review, then approve with:  profile_project.py approve --suite <this file>\n#\n"
              + "\n".join("# " + ln for ln in rationale.splitlines()))
    toml_text = serialize_suite(suite, jobs, header=header)

    # self-check: must round-trip
    try:
        tomllib.loads(toml_text)
    except tomllib.TOMLDecodeError as e:
        print(f"internal error: emitted invalid TOML: {e}", file=sys.stderr)
        return 3

    if args.out:
        outp = Path(args.out).expanduser()
        outp.parent.mkdir(parents=True, exist_ok=True)
        outp.write_text(toml_text, encoding="utf-8")
        print(f"Wrote draft suite → {outp}\n")
        print(rationale)
        scaffolded = scaffold_project_queue(root, root.name)
        if scaffolded:
            print(f"scaffolded {scaffolded}")
        print(f"\nNext: validate with  optimize_codex_automations.py --fleet {outp}")
        print(f"Then: confirm with   profile_project.py approve --suite {outp}")
    else:
        print(toml_text)
        print("# ---- rationale ----")
        print("\n".join("# " + ln for ln in rationale.splitlines()))
        print("#\n# (no --out given; nothing written. Re-run with --out PATH to save.)")
    return 0


def cmd_approve(args) -> int:
    suite_path = Path(args.suite).expanduser()
    if not suite_path.is_file():
        print(f"No such suite file: {suite_path}")
        return 2
    data = tomllib.loads(suite_path.read_text(encoding="utf-8"))
    suite = data.get("suite", {})
    jobs = data.get("job", [])
    targets = set(args.jobs.split(",")) if args.jobs else None
    by = args.by or os.environ.get("USER", "unknown")
    now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stamped = []
    for j in jobs:
        if targets and j.get("id") not in targets:
            continue
        j["approved_by"] = by
        j["approved_at"] = now
        j["approved_fingerprint"] = compute_fingerprint(j)
        stamped.append(j.get("id"))
    text = serialize_suite(suite, jobs,
                           header="# Approval stamped by profile_project.py approve.")
    suite_path.write_text(text, encoding="utf-8")
    print(f"Approved {len(stamped)} job(s) by '{by}': {', '.join(stamped)}")
    print(f"Wrote → {suite_path}")
    print("Gate a run with:  optimize_codex_automations.py --fleet "
          f"{suite_path} --require-approved")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Composer: profile a project and "
                                             "propose/approve an automation suite.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("profile", help="detect capabilities and emit a draft suite.toml")
    p.add_argument("path", nargs="?", default=".", help="project directory (default: .)")
    p.add_argument("--out", default=None, help="write suite.toml here (default: print only)")
    p.add_argument("--classic-suite", action="store_true",
                   help="emit separate P1-P10 jobs instead of the default P11 orchestrator")
    p.set_defaults(func=cmd_profile)

    a = sub.add_parser("approve", help="stamp approval fingerprints into a suite.toml")
    a.add_argument("--suite", required=True, help="path to suite.toml")
    a.add_argument("--jobs", default=None, help="comma-separated job ids (default: all)")
    a.add_argument("--by", default=None, help="approver name (default: $USER)")
    a.set_defaults(func=cmd_approve)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
