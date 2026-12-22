# NightShift

**Log the work during the day. Wake up to one report across projects.**

NightShift gives a scheduled coding agent a way to pick up a half-finished pull request, claim a ready ticket in Beads, or handle a dependency patch. The agent checks what already happened before starting again. The morning report leads with completed work and highlights decisions that need you.

[Website and sample report](https://shanemhamilton.github.io/nightshift/) · [Quick start](#quick-start) · [Morning report](#morning-report) · [Upgrading](#upgrading) · [Changes in PR #13](https://github.com/shanemhamilton/nightshift/pull/13)

NightShift is an open-source skill called `automation-optimizer` plus Python tools. Your coding agent and scheduler supply the execution environment. You choose the projects, permissions and review requirements.

## Quick start

Use Git and Python 3.11 or newer on macOS or Linux. These commands clone NightShift and preview it against its own checkout. They leave your installed jobs and tickets alone.

```bash
git clone https://github.com/shanemhamilton/nightshift.git
cd nightshift
python3 scripts/install_skill.py --dry-run
python3 scripts/overnight.py plan --repo .
python3 scripts/lifecycle.py setup . --agent codex
```

Replace the dot in the last two commands with a path to your Git project. The planner lists saved work, ready Beads, local branches and open pull requests. The setup preview shows the capabilities it found, proposed jobs and approval status.

| To see | What you need |
|---|---|
| Local branches and saved work | A Git checkout. Recovery links live under `overnight-resume/` in the Git common directory. |
| Ready tickets | A project with a local `.beads/` directory and the `bd` command. |
| Open pull requests | GitHub CLI (`gh`) authenticated for the repository. |

The plan lists saved ticket IDs for each local branch and matches PRs to local branches by exact commit. These links guide the investigation. They do not grant permission to edit. If a lookup is unavailable, check the plan’s `offline` entries before assuming the queue is empty.

## How an overnight run works

One scheduled job coordinates each Git project by default. The [project orchestrator (P11)](reference/pattern-library.md) gives the agent an order of work.

1. **Cut through ambiguity.** Trace rough tickets and unfinished branches through PR discussions, commits, tests and current behavior. Define what success looks like, check whether the work already landed and take the smallest reversible step within scope. Verify ownership before editing. Investigate in a separate checkout when someone else is still working.
2. **Claim ready Beads.** A ready, unassigned ticket needs no extra opt-in label. Defer work you want to keep out of the queue. The claim helper saves a recovery link before requesting an atomic claim. The agent verifies ownership before editing.
3. **Handle maintenance.** Reuse existing updater PRs first. Apply compatible, authorized patch and minor updates in sequence when they share a lockfile. Investigate breaking upgrades and propose a migration when needed.
4. **Reconcile known advisories.** Check whether installed versions are affected. Automatic remediation is limited to authorized, low-risk, low-severity fixes. Medium or unknown findings get a recommendation. High-severity or sensitive changes go to a person before edits.
5. **Verify and finish.** Resolve review findings and rerun checks after changes. If one task needs a decision, save its next step and continue with independent work. Close the original ticket only when the evidence meets its acceptance criteria.

Workspace locks coordinate writers. Jobs on the same host reserve reviewer slots before claiming work. Use the same verified capacity across projects with `run_lock.py reserve --slots N`. If all slots are taken, the next unit stays unclaimed.

### How does NightShift choose a model?

New project orchestrators use `gpt-6.3-astra` on Codex and request `claude-opus-5-5` on Claude, both at high effort. Check the active model in your scheduler. The Claude task’s model field is a preference and the host may keep its current model. Use `--model` with `lifecycle.py setup`, `add` or `update` to override the provider default.

| Work | Routing instructions |
|---|---|
| Inventory, filtering and checks | Run scripts first. Preview the smaller input with `python3 scripts/overnight.py plan --repo . --compact`. Inspect live details before acting. |
| Routine investigation, patches and docs | Luna or Haiku 5.5. |
| Substantive work, complex fixes, debugging and integration | Sol 6.2 or Sonnet 5.5 from the outset. |
| Coordinator | Astra 6.3 high or Opus 5.5 high. |
| Final review | Require a fresh, independent Astra or Opus high reviewer on the exact SHA. If none is available, keep the review pending. |

These are instructions for a subscription-backed agent. The host controls which models can run. NightShift asks the crew to record substitutions, avoid paid fallback and keep raw logs out of handoffs.

### What happens when a subscription runs low?

The headless router checks installed, signed-in tools before starting a packet of work. Run a read-only check from the skill directory.

```bash
python3 scripts/quota_router.py status --role coordinator
python3 scripts/quota_router.py status --role routine
```

The default order is Codex, Claude Code, then Antigravity (`agl` or `agy`). Only include providers approved for that project's data. Disable paid overflow in your account settings first. The helper removes API-key environment variables and never buys credits. It cannot change or guarantee account billing settings.

- Codex checks its ChatGPT allowance. Antigravity checks its model list and separate Gemini and third-party limits. Claude verifies its subscription, then reports usage windows during headless runs. An unknown balance means the CLI hasn't supplied a percentage.
- With 15% or less remaining in a measured window, the router prefers another host. At 5% or less it skips that route. Claude reports near-exhaustion through its response stream. A known exhaustion reset pauses the affected route. When a provider rejects a start without a reset time, the router waits 15 minutes before probing that route again.
- Coordination and review stay on Astra or Opus High. Substantive workers use Sol or Sonnet. Antigravity can run Gemini Neon for routine work when the local CLI lists it. The router does not enable permission bypasses.

For headless runs, pass a self-contained, trusted task on standard input. Include scope, checks and stop conditions. This example allows only two providers.

```bash
printf '%s\n' 'Read-only. Summarize the current Git status. No edits or delegation.' | \
  python3 scripts/quota_router.py run --role routine --providers codex,claude --repo . --seconds 120
```

Use `--role worker`, `review` or `coordinator` for other roles. An external scheduler can pass the approved P11 prompt to `run --role coordinator` instead of launching a single CLI. Keep the same job directory, lock and deadline. A native scheduler tied to one host can route delegated work only while its coordinator runs. Avoid scheduling both paths for one project.

A quota refusal before work starts can move the packet to another host. A timeout, possible tool action, failed check or review finding stops automatic replay. Reconcile existing work before resuming. Exit 75 means no eligible route remains. A successful CLI exit still needs independent verification.

### How much detail should I log?

“CSV export drops the last row” gives the crew a starting point. It can trace a half-finished PR, compare it with the default branch and try a two-row export. If the second row disappears, the crew has a regression test to guide the fix. If the fix already landed, it checks the original ticket’s acceptance criteria before closing it.

When evidence runs out, the crew records what it learned and the next check on the same thread, then picks it up again next run. Only decisions that require your authority reach the morning report, with a recommendation and the consequences.

### What can merge or ship?

- **Shadow mode** limits a job to observation and local bookkeeping. Set `mode = "shadow"` in the draft manifest before approval.
- **Active mode** lets the designated integrator merge within approved scope after fresh independent review and required deterministic checks pass on the exact candidate commit. A new commit needs fresh evidence. Run `python3 scripts/verify_candidate.py --help` for the JSON format. The tool checks supplied records against a clean Git checkout. The agent must establish who produced them and whether all required checks are present.
- **Delivery** requires separate project authority. The agent checks the destination before retrying an uncertain operation. A merged PR, a verified deployment and a closed ticket are distinct outcomes. Public store releases still require direct release-specific authorization.

## Install and schedule

From the NightShift checkout, install the skill for one detected agent. For example, to use Codex, set `PROJECT` to the absolute path of your project.

```bash
PROJECT="/path/to/your/project"
python3 scripts/install_skill.py --agents codex
python3 scripts/lifecycle.py setup "$PROJECT" --agent codex
```

The installer defaults to all detected supported skill directories if you omit `--agents`. It backs up an existing directory at the canonical path. Use `--link` for a development symlink.

| Agent | What NightShift sets up | What to verify |
|---|---|---|
| Codex CLI | `~/.codex/skills/automation-optimizer` and, on approval, a scheduled `automation.toml` | Confirm the job, working directory and schedule in Codex. |
| Claude Code | Skill under `~/.claude/skills` and a scheduled task under `~/.claude/scheduled-tasks` | Confirm the cadence in the Claude scheduler. |
| Gemini CLI | Skill under `~/.gemini/skills`, prompt files and a proposed cron entry | Review and install the cron entry yourself. |
| Cursor | Cloud setup instructions only | Create the automation in Cursor. The global skill installer skips Cursor. |

For a **new project**, the following command approves and installs the generated jobs. It also creates a [project queue](reference/project-queue.md) if one is missing. Review the proposal first. If you need to customize the scope or start in shadow mode, use the draft workflow below instead.

```bash
python3 scripts/lifecycle.py setup "$PROJECT" --agent codex --apply
```

<details>
<summary>Customize a Codex manifest before installing</summary>

Generate the draft outside the project. Use a fresh output path. The profile command also scaffolds a missing project queue under the project’s `.codex/automations/` directory.

```bash
SUITE="$(mktemp -d)/suite.toml"
python3 scripts/profile_project.py profile "$PROJECT" --out "$SUITE"
cat "$SUITE"
```

Edit the draft to select the mode, schedule and write scope. Once satisfied, validate it, record your approval and preview the install.

```bash
python3 scripts/optimize_codex_automations.py --fleet "$SUITE"
python3 scripts/profile_project.py approve --suite "$SUITE"
python3 scripts/scaffold_suite.py --suite "$SUITE"
```

Run `python3 scripts/scaffold_suite.py --suite "$SUITE" --install` to write the approved Codex jobs.

</details>

Verify the installed Codex jobs and all registered suites. These checks cover configuration and approval state. Check the scheduler separately to confirm that a run took place.

```bash
python3 scripts/optimize_codex_automations.py --strict
python3 scripts/optimize_codex_automations.py --fleet --require-approved
```

## Morning report

Schedule **one publisher across projects**. The first report covers the previous 24 hours. Later reports pick up from the last successful publication for that channel. The publisher reads recorded outcomes and structured approval queues. It counts unfinished items and shows new or changed decisions, keeping earlier requests as a count.

An illustrative report might read like this.

> **Completed (2)**
>
> - API — delivered: Rolled out a dependency patch and verified the running version.
> - CLI — closed: Resumed the export fix and confirmed the missing rows are back.
>
> Still in progress: 1.
>
> **New decisions (0)**
>
> Nothing requires your attention.

Preview the report, then write the local copy.

```bash
python3 scripts/approval_digest.py --morning
python3 scripts/approval_digest.py --morning --write
```

The full file is `$CODEX_HOME/MORNING-DIGEST.md`, defaulting to `~/.codex/MORNING-DIGEST.md`. For the separate, editable approvals queue, `python3 scripts/approval_digest.py --write` produces `DAILY-APPROVALS.md`.

### Optional email

Configure a working `/usr/sbin/sendmail`, one approved recipient in `AO_DIGEST_EMAIL` and `AO_DIGEST_EXTERNAL_OPTIN=1` in the scheduler environment. Use shareable summaries and decision text. The email shortens long sections and leaves the full report local.

To **print** a daily 06:40 schedule, choose one of the following. Neither command installs the schedule or sends mail.

```bash
python3 scripts/approval_digest.py --morning --channel email --emit-launchd
python3 scripts/approval_digest.py --morning --channel email --emit-cron
```

To **submit an email now**, run `python3 scripts/approval_digest.py --morning --write --channel email`. Local and email publication track success separately. A failed mail submission leaves the local report available. An uncertain submission blocks another attempt that day, so check the mail queue before intervening. A successful handoff to sendmail cannot confirm inbox delivery.

## Upgrading

Pulling the latest source leaves copied skills and existing scheduled prompts unchanged. If you installed with `--link`, the linked skill follows your checkout.

1. Inventory jobs with `python3 scripts/discover_agents.py`. Audit Codex prompts with `python3 scripts/optimize_codex_automations.py`. Both commands are read-only by default.
2. Compare existing schedules, scopes, model choices, working directories and custom instructions before replacing anything. Refresh copied skills with the installer. The optimizer’s `--apply` updates the managed protocol with backups. It preserves the task body, so use the suite workflow to get the latest orchestrator instructions, including compact planning and quota routing in template version 7.
3. **Protocol 7 includes execution mode in approval fingerprints.** Review and reapprove existing manifests before reinstalling. To track a live Codex job without rewriting its prompt, see [lifecycle adoption](reference/lifecycle.md).
4. Verify the installed jobs and scheduler. A [disposable walkthrough](reference/scheduler-runtime-walkthrough.md) covers approval checks, overlapping runs and the ledger on macOS.

## Manage and inspect

Use [lifecycle commands](reference/lifecycle.md) to add, update or remove individual jobs. Preview changes before adding `--apply`. Removal disables a job by default. The explicit `--purge` option archives state and deletes the job directory. Choose `--classic-suite` during setup for separate jobs instead of the default project coordinator.

[Skill instructions](SKILL.md) · [Agent adapters](reference/agent-adapters.md) · [Suite format](reference/suite-manifest.md) · [Operating rules](reference/optimizer-contract.md) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)
