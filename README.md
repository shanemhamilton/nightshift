# Automation Optimizer & Composer

A skill that makes recurring AI-agent automations behave like reliable operators instead of stateless prompts — and composes coherent new automation suites per project — across **Codex CLI, Claude Code, Gemini CLI, and Cursor**.

It does three things:

- **Optimize** existing recurring automations: inject a versioned operating protocol (persistent memory, run ledger, **atomic acquire-or-defer concurrency lock** with a lease, tool preflight, change-detection, failure taxonomy, stop rules, a continuation loop that completes multiple bounded work-units per run, multi-agent execution, structured human-approval queue, **scope-gated safe-merge** closeout), idempotently and with backups.
- **Compose** new automation suites from a project orchestrator (**P11**) that runs the producer/integrator/janitor/reflector lanes under one project lock by default. The older individual adaptive patterns (coverage ratchet, product-value loop, repo-hygiene integrator, leftover resolver, collaboration meta-learner, code-simplification, code-security, dev-environment self-reflection, documentation-sync ratchet) remain available through `--classic-suite` or lifecycle `add`. Templates are capability-driven: they detect what a project supports and degrade gracefully, never guessing commands. A fleet-global pattern (**P9**) collapses every project's pending human decisions into one daily `~/.codex/DAILY-APPROVALS.md` inbox.
- **Discover** what automations are already installed across every agent.

## Install

```bash
git clone https://github.com/shanemhamilton/nightshift.git
cd nightshift
python3 scripts/install_skill.py            # installs into every detected agent
python3 scripts/install_skill.py --dry-run  # preview first
```

The installer copies the skill into each agent's skills directory it finds:

| Agent | Install location | Scheduler |
|---|---|---|
| Codex CLI | `~/.codex/skills/automation-optimizer` | native file (`automation.toml`, `rrule`) |
| Claude Code | `~/.claude/skills/automation-optimizer` | native daemon (`scheduled-tasks/*/SKILL.md`) |
| Gemini CLI | `~/.gemini/skills/automation-optimizer` | external cron + `gemini -p` |
| Cursor | (no global skills dir — project `.cursor/` only) | cloud (dashboard/API) |

The install directory is always named `automation-optimizer`, even if you rename the checkout. Re-running from the checkout backs up the previous install at that path. Use `--link` to symlink instead of copy (dev mode), `--agents claude,codex` to scope.

If you previously installed the skill as `nightshift` or under another checkout name, run the installer again and verify the canonical path above. Move the old copy or symlink outside the skills directory if you no longer need it.

## Use

```bash
SK=~/.codex/skills/automation-optimizer/scripts
python3 $SK/discover_agents.py                              # inventory all agents (read-only)
python3 $SK/optimize_codex_automations.py                   # audit existing Codex jobs (dry run)
python3 $SK/optimize_codex_automations.py --apply           # harden them (backs up first)
python3 $SK/profile_project.py profile <repo> --out suite.toml   # propose a suite for a project
python3 $SK/profile_project.py profile <repo> --classic-suite --out suite.toml  # separate P1-P10 jobs
python3 $SK/profile_project.py approve --suite suite.toml        # confirm once
python3 $SK/scaffold_suite.py --suite suite.toml --install       # materialize runnable jobs
python3 $SK/optimize_codex_automations.py --fleet suite.toml --require-approved
```

For a disposable macOS runtime proof of the approval gate, overlapping-run deferral, and run ledger, see the [scheduler walkthrough](reference/scheduler-runtime-walkthrough.md).

### Lifecycle — manage one automation over time, on any agent

```bash
python3 $SK/lifecycle.py setup  <repo> --agent codex --apply                 # stand up a P11 orchestrated suite
python3 $SK/lifecycle.py setup  <repo> --classic-suite --agent codex --apply # legacy separate-job suite
python3 $SK/lifecycle.py add    --suite suite.toml --pattern P7 --agent codex --apply   # add one job
python3 $SK/lifecycle.py update --suite suite.toml --id myapp-coverage-ratchet --param coverage_floor=85 --agent codex --apply
python3 $SK/lifecycle.py remove --suite suite.toml --id myapp-code-security --agent codex --apply           # disable (reversible)
python3 $SK/lifecycle.py remove --suite suite.toml --id myapp-code-security --purge --agent codex --apply   # archive + delete
```

Job ids are **project-scoped** (`<project-slug>-<pattern>`, e.g. `myapp-coverage-ratchet`) because
Codex/Claude/Gemini registries are global — run `discover_agents.py` to list the exact ids, names,
and workspaces installed.

`setup` / `add` / `remove` / `update` all follow one pipeline — mutate the manifest → validate the
fleet → gate on approval → materialize per agent. Every verb defaults to a dry run; `--apply` is the
confirmation. `--agent all` targets Codex, Claude, Gemini, and Cursor (cron/cloud agents get the
config emitted, never applied for you). See [`reference/lifecycle.md`](reference/lifecycle.md).

## Layout

```
SKILL.md                     # the skill entry point (loaded by the agent)
LICENSE                      # MIT
scripts/
  agent_adapters.py          # per-agent locations/formats/schedulers (source of truth)
  install_skill.py           # self-installer into each agent
  discover_agents.py         # read-only cross-agent inventory
  optimize_codex_automations.py  # optimizer + fleet validator
  profile_project.py         # composer: profile + approve
  scaffold_suite.py          # composer: materialize approved jobs (Codex)
  lifecycle.py               # lifecycle front door: setup / add / remove / update
  agent_materializers.py     # per-agent write/disable/purge + shared template bodies
  selftest_lifecycle.py      # end-to-end lifecycle checks
reference/                   # contract, pattern library, suite manifest, lifecycle, agent adapters, examples
```

## Safety

Never deploys, publishes, sends external messages, changes secrets/billing, rewrites git history, or deletes data while optimizing. Composer install is approval-gated; writing into `~/.<agent>` requires an explicit flag. For cron (Gemini) and cloud (Cursor) schedulers the tooling emits the command/config for you to apply — it never edits cron or creates cloud resources itself.

## License

MIT — see [LICENSE](LICENSE).
