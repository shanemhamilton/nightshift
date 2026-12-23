---
name: automation-optimizer
description: Set up NightShift, choose project scope, and create, review or harden recurring automations across Codex, Claude Code, Gemini CLI and Cursor. Use for overnight backlog work, scheduled maintenance, automation discovery, deduplication, persistent memory, locks, approval queues, verified merges and consolidated morning reporting.
---

# Automation Optimizer & Composer

Three jobs in one skill, across four agents. **Optimizer mode** hardens *existing* recurring automations so each behaves like a reliable operator instead of a stateless prompt — including a continuation loop so a job that finishes early keeps completing the next high-value unit (up to its per-run budget) instead of leaving the night idle. **Composer mode** proposes and scaffolds *new* automations per project — a coordinated suite drawn from an adaptive pattern library, wired so the jobs work together instead of colliding. **Discovery mode** inventories what's already installed across every agent. Composer always produces jobs that already satisfy the optimizer contract, so the modes compose cleanly.

Pick the mode from the request: "harden / review / optimize this job" → optimizer; "what automations should this project have / set up a nightly suite / add a coverage (etc.) automation" → composer; "what automations do I already have / check what's in place" → discovery.

For managing one automation across its whole life — **set up, add, remove, or update** a job on any agent — use the **lifecycle** front door (`scripts/lifecycle.py`), detailed in `reference/lifecycle.md`. The four verbs are the same pipeline (mutate `suite.toml` → validate the fleet → gate on approval → materialize per agent), and they produce jobs that already satisfy the optimizer contract.

## Installing this skill

Run the self-installer; it detects every agent on the machine and copies the skill into each one's skills directory (`~/.codex/skills`, `~/.claude/skills`, `~/.gemini/skills`; Cursor has no global skills dir and is skipped):

```
python3 scripts/install_skill.py            # install for all detected agents
python3 scripts/install_skill.py --dry-run  # preview
python3 scripts/install_skill.py --agents claude   # one agent
```

Re-running updates in place and backs up any prior install. Locations come from `scripts/agent_adapters.py`.

## Supported agents

Per-agent locations, formats, canonical-instruction files, and scheduler types are in `scripts/agent_adapters.py` (the single source of truth) and explained in `reference/agent-adapters.md`. Summary:

- **Codex CLI** — native file registry: `~/.codex/automations/<id>/automation.toml` (flat `prompt`, `rrule` schedule, `cwds[]`, `status=ACTIVE`), sidecars at the job root, canonical `AGENTS.md`. Fully installable by writing files.
- **Claude Code** — native daemon registry: `~/.claude/scheduled-tasks/<name>/SKILL.md`, canonical `CLAUDE.md`. Installable by writing the SKILL.md directory.
- **Gemini CLI** — no native registry: cron + `gemini -p`, canonical `GEMINI.md`. The tooling **emits** the crontab line; it never edits cron.
- **Cursor** — cloud automations (dashboard/API), canonical `.cursor/rules` / `AGENTS.md`. The tooling **emits** the cloud config; it never creates cloud resources.

The managed **protocol block is identical plain text across all four** (markers `## Automation Optimizer Protocol` … `## End Automation Optimizer Protocol`, `Protocol version: N`); only the container and scheduler differ per agent.

## Discovery — see what's already in place

```
python3 ~/.codex/skills/automation-optimizer/scripts/discover_agents.py
```
Read-only. Lists every agent's installed automations, whether each carries the protocol block (and version), missing sidecars, orphaned job folders, and which canonical-instruction files exist. Run this first when asked "what do I already have."

## Workflow

1. **Discover scheduled work.**
   - For Codex jobs, prefer the Codex automation tool when creating/updating active jobs; for local audits, inspect `${CODEX_HOME:-$HOME/.codex}/automations/*/automation.toml`.
   - For Claude/other, do not assume a universal registry. Search the project and `~/.claude` for scheduled-task definitions, cron runbooks, launch agents, or named automation prompts before editing. See `reference/claude-scheduled-tasks.md`.

2. **Inventory before changing.** Record id/name, schedule, status, working dirs, environment, model, prompt length, and whether optimizer controls already exist. Preserve schedule, status, model, cwd, and project-specific safety rules unless the user explicitly asks to change them. Do not edit project repos unless the automation's source of truth lives there.

3. **Apply the optimizer contract.** Every recurring job must satisfy the contract in `reference/optimizer-contract.md`. The canonical managed block that encodes it (and that the helper injects) is in `reference/optimizer-block.md`. Sidecar state-file templates are in `reference/state-file-templates.md`.

4. **For Codex TOML, use the helper.** It injects/upgrades the versioned managed block idempotently and creates sidecar state files.
   - Dry-run audit (prints a diff + status table, changes nothing):
     `python3 ~/.codex/skills/automation-optimizer/scripts/optimize_codex_automations.py`
   - Apply (backs up each file as `.bak` first):
     `python3 ~/.codex/skills/automation-optimizer/scripts/optimize_codex_automations.py --apply`
   - Validate every active job has the block + sidecars (non-zero exit on failure):
     `python3 ~/.codex/skills/automation-optimizer/scripts/optimize_codex_automations.py --strict`

5. **For Claude / non-Codex tasks.** Reuse the same contract but edit the discovered task source directly; keep sidecar state files next to the task definition. If an external scheduler manages it, update the prompt/runbook only and report any scheduler-level change that needs approval — do not rewrite the scheduler blindly.

6. **Verify and report.** Re-parse every changed config. Confirm each active automation has the current managed block and sidecar files. Report using the shape below.

## Composer mode (proposing & scaffolding new suites)

Use when the user wants new automations rather than hardening existing ones. Full detail in `reference/composer.md`; the patterns are in `reference/pattern-library.md`; the suite is declared in `reference/suite-manifest.md`.

1. **Profile (read-only).** On first setup, ask the user which exact projects/repos are opted in, then persist that explicit allowlist in `~/.codex/nightshift/scope.json` as project names mapped to lists of canonical absolute repo paths. Validate it with `scripts/focused.py check <scope.json>`. Only profile and schedule those listed repositories; never add newly discovered repos automatically.

   For a focused night use the installed `scripts/night_runner.py` with Python 3.11+. Set `NIGHTSHIFT_FOCUSED=1` and pin the approved subscription emails in `NIGHTSHIFT_EXPECT_CODEX_EMAIL`, `NIGHTSHIFT_EXPECT_CLAUDE_EMAIL` and `NIGHTSHIFT_EXPECT_AGL_EMAIL`. Keep private settings outside the repository. Set `NIGHTSHIFT_TRACKERS` to a JSON map from each selected repository to its approved tracker root (the repository or its parent) and any approved redirect. Keep checkpoints with the owning code repository.

   Materialize approved P11 jobs under `~/.codex/nightshift/YYYY-MM-DD/automations`. Store ordered project basenames, paths, job IDs and SHA-256 hashes of automation.toml in `fleet.json` using keys `project`, `path`, `job`, `sha`. Run `night_runner.py check --root <dated-directory>` and `preflight` with the same arguments and environment. Schedule preflight at 20:15 Central and bounded `run` wakes every five minutes from 20:30 through 06:10, only for the authorized night. Keep the host awake. Use `report` after cutoff to prepare one consolidated morning email with verified outcomes first, coverage and only essential decisions. Use a sent marker and verify delivery.

   The supervisor interleaves projects, ranks remaining work by priority and impact, rotates deferred jobs, and holds uncertain work for reconciliation. At 15, 30 and 60 minutes without progress it diagnoses, rebalances and replans. Wire one local alert to `watchdog.json` only when actionable. Use `routing.jsonl` to explain provider decisions. Read Claude Code's local `/usage` through `quota_router.py status`. Preserve 30% of each measurable window at dispatch. An unmeasured host is a last resort limited to ten minutes per rolling hour. Never enable paid overflow.

   Detect capabilities, never assume them: default branch + protection, test runners, the "gates pass" signal, the tracker, platform capabilities (e.g. iOS simulator), security scanners, complexity signals, and any existing automations. Run the optimizer audit first so you don't propose a duplicate.

2. **Propose.** Default to one P11 project orchestrator for git-backed projects, with only the capability-backed lanes enabled inside it; use `--classic-suite` when separate P1-P10 jobs are explicitly wanted. Draft a `suite.toml` plus a plain-English rationale: which lanes fit, which were skipped and why, and which single job holds merge authority. Flag anything that can write to `main`. (P9, the cross-project approval digest, is fleet-global — installed once, not selected per project.)

3. **Confirm once.** The user approves; write an approval record (`approved_fingerprint`) per job. This is the suite's one mandatory human gate.

4. **Autonomous after.** Each run a job recomputes its fingerprint; if it matches the approved one it runs unattended. A safety-relevant change (merge authority, scope, phase, schedule, or a gate-loosening param) flips the fingerprint and re-enters propose-confirm for just that change. Cosmetic edits and gate-tightening do not.

**Executable steps** (the composer is scripted, not just prose):

```
# 1–2. profile + propose: read-only detection → draft suite.toml + rationale
python3 ~/.codex/skills/automation-optimizer/scripts/profile_project.py profile <repo> \
        --out <repo>/.codex/automations/suite.toml
# validate the proposal is internally consistent before showing the user
python3 ~/.codex/skills/automation-optimizer/scripts/optimize_codex_automations.py --fleet <suite.toml>
# 3. confirm-once: stamp approval fingerprints after the user says yes
python3 ~/.codex/skills/automation-optimizer/scripts/profile_project.py approve --suite <suite.toml> --by <name>
# 4. install: materialize each approved job as a runnable automation.toml + sidecars
#    (dry run by default; --install writes into $CODEX_HOME; only approved jobs are built)
python3 ~/.codex/skills/automation-optimizer/scripts/scaffold_suite.py --suite <suite.toml> --install
# 5. verify + gate: every job carries the block, and nothing unapproved/stale runs
python3 ~/.codex/skills/automation-optimizer/scripts/optimize_codex_automations.py --codex-home ~/.codex --strict
python3 ~/.codex/skills/automation-optimizer/scripts/optimize_codex_automations.py --fleet <installed suite.toml> --require-approved
```

`profile` is read-only on the repo (it detects capabilities by file/tool presence and a couple of read-only `git` queries; it never runs tests/scanners and writes nothing unless you pass `--out`). `scaffold_suite.py` writes each job's prompt as the shared managed block + that pattern's adaptive body, creates sidecar state, and copies the manifest beside the jobs — that is what the Codex scheduler picks up. It refuses to build any job that isn't approved & current, and requires the explicit `--install` flag to write into `~/.codex` (creating active nightly jobs is a system change). After install, confirm the automations appear and are enabled in your scheduler.

**Principle — adaptive, not targeted:** templates discover their commands at runtime and degrade to propose-only when a capability is missing; they never hardcode or guess project commands. **Default suite shape:** new git-backed suites use **P11 project orchestrator**, one scheduled job that acquires the project lock once and runs producer/integrator/janitor/reflector lanes as bounded subagent-style phases. Use `--classic-suite` only when you intentionally want separate P1-P10 jobs. **Fleet rule — one merge authority:** exactly one job (the integrator/orchestrator) merges to `main`; separate producers hand off via branches + tracker tickets when classic mode is used. Use `shadow` for explicit observation. Active mode requires fresh independent review and deterministic checks on the exact candidate. A CI file provides no merge authority.

The per-project patterns: **P11 project orchestrator** (default coordinator + sole merge authority), plus classic lanes P1 coverage-and-quality ratchet, P2 product-value explore/fix/confirm loop, P3 repo-hygiene integrator, P4 leftover resolver, P5 collaboration meta-learner, P6 code-simplification ratchet, P7 code-security sweep (escalates high-severity findings to the approval queue), P8 dev-environment self-reflection (keeps CLAUDE.md/AGENTS.md and dev tooling current — instruction edits via the integrator, hooks/CI/settings via the approval queue), P10 documentation-sync ratchet (keeps user-facing docs — README/docs/API refs/CHANGELOG — in sync with merged code: change-scoped, generator-first, verify-before-write; producer that hands doc branches to the integrator in classic mode). Bug Sweep is excluded entirely: never create, schedule, launch, or delegate a Bug Sweep job or task as part of NightShift. P11 watches active work at 15, 30 and 60 minutes, reports outcomes first in one morning email, and does not run a Bug Sweep.

Before new work or a no-op, run the installed `scripts/overnight.py plan --repo <workspace>` under the project lock. Resume verified handoffs, then claim ready unassigned Beads without a separate opt-in label. Serialize updates sharing a lockfile and reconcile known advisory IDs. Use the same verified reviewer capacity across projects. Validate the complete review and check record with `scripts/verify_candidate.py` before a pinned merge. Follow only independently authorized delivery rules and verify the destination before closing a ticket. Record public-safe per-item results through `run_ledger.py close --item`.

Run **P9** once across projects. Use `scripts/approval_digest.py --morning --write` for completed outcomes and new decisions. Append `--channel email` only with an approved single recipient, explicit environment opt-in and configured sendmail. Keep evidence local. The original daily approvals file remains available separately.

## Lifecycle modes (managing one automation over time)

Full detail in `reference/lifecycle.md`. The front door is `scripts/lifecycle.py`; every verb defaults to a dry run and only writes with `--apply` (running `--apply` is the human confirmation gate). `--agent {codex,claude,gemini,cursor,all}` picks the target; emit-only agents (Gemini cron, Cursor cloud) print the config to apply rather than editing cron or the cloud.

```
SK=~/.codex/skills/automation-optimizer/scripts
python3 $SK/lifecycle.py setup  <repo> --agent codex --apply                       # stand up a P11 orchestrated suite
python3 $SK/lifecycle.py setup  <repo> --classic-suite --agent codex --apply       # stand up separate P1-P10 jobs
python3 $SK/lifecycle.py add    --suite <suite.toml> --pattern P7 --agent codex --apply
python3 $SK/lifecycle.py update --suite <suite.toml> --id myapp-coverage-ratchet --param coverage_floor=85 --agent codex --apply
python3 $SK/lifecycle.py remove --suite <suite.toml> --id myapp-code-security --agent codex --apply           # disable (reversible)
python3 $SK/lifecycle.py remove --suite <suite.toml> --id myapp-code-security --purge --agent codex --apply   # archive + delete
```

Job ids are **project-scoped** (`<project-slug>-<pattern>`) so the same suite installed in two projects never collides in the global Codex/Claude/Gemini registries; each job also carries a display `name` like `MyApp Coverage Ratchet`. Use `discover_agents.py` to see the installed ids, names, and workspaces.

- **add** is capability-checked: a pattern whose capability is absent is refused with the reason, never guessed. A producer auto-wires to the existing integrator; a second integrator is rejected.
- **update** re-stamps the fingerprint; a safety-relevant change goes stale and `--apply` is the re-confirmation.
- **remove** disables by default (reversible) and refuses to retire the sole integrator while producers/janitors depend on it; `--purge` archives state then deletes.

## Safety rules

- Never deploy, publish, send external messages, change secrets/security/billing, rewrite Git history, or delete project/user data while optimizing automations.
- **Lifecycle removal is reversible by default** — `remove` disables a job and keeps its files; only `--purge` deletes, and it archives the job's memory/ledgers first. Never delete a job's state without archiving it.
- **Exactly one merge authority across agents, not just within one.** When the same suite targets multiple agents, only the designated merge agent runs an active integrator; every other agent's integrator is forced to `shadow`.
- Never store secrets, full logs, screenshots, personal data, or large dumps in automation memory — store fingerprints and metrics only.
- Treat memory as a hint, not proof. Every run re-checks live repo, tracker, tool, and environment state before acting (this is enforced by the change-detection contract item).
- Use the installed `scripts/quota_router.py status --role worker` before delegating. On quota pressure use `run --role routine|worker|review --repo <path> --seconds <budget>` with a bounded packet on stdin and --providers restricted to approved subscriptions with paid overflow disabled. Codex, Claude and Antigravity can share work. For coordinator failover, a headless scheduler must wrap the original prompt with `run --role coordinator`. Respect the original lock and deadline. On interruption reconcile live evidence first. Never replay uncertain work or retry an adverse review on another provider.
- Keep P11 coordination lean. Use Codex `gpt-6.3-astra` at high or Claude `claude-opus-5-5` at high for the coordinator. Route substantive worker tasks, including complex fixes, debugging and integration, to Codex Sol 6.2 or Claude Sonnet 5.5 from the outset. Use Luna and Haiku 5.5 for routine work. Keep plans and handoffs compact, honor provider overrides and verify what the scheduler actually runs. A fresh independent Astra or Opus high reviewer checks the exact SHA.
- Own unclear work. Reconstruct intent from tickets, PRs, history and tests. Verify the gap, record acceptance criteria and take the smallest authorized step. Preserve human work, retain follow-up across runs and escalate only decisions requiring human authority with a recommendation.
- Prefer updating existing tracker items over creating duplicates.
- Prefer agentic execution for non-trivial work: separate inventory, implementation, verification/review, and integration responsibilities when the tool supports subagents.
- Prefer verified integration over local-only work: a completed safe fix should usually be pushed, synced, and merged to the default branch — unless project rules, deploy risk, dirty ownership, failing checks, or approval gates say otherwise.
- Keep the managed block before task-specific instructions, so the job starts with lock/preflight/memory/change-detection/integration behavior, then applies its project rules.
- If an automation is stale, orphaned, or externally managed, classify it — do not delete it.

## Final report shape (plain English)

- **Updated:** automation ids whose prompt changed
- **Already compliant:** ids that needed no change
- **State files:** memory/ledger/queue files created
- **Skipped:** stale/orphan folders and why
- **Verification:** parser / `--strict` checks run
- **Next:** exact approval or input needed, only if blocked
