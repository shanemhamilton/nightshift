# Dated scheduler runtime walkthrough

Verified on **2026-12-10** with macOS `launchd`, the locally installed scheduler. The walkthrough uses a temporary HOME and project/job directory, a uniquely named one-shot LaunchAgent, and a deterministic Python workload. It does not read, alter, or activate existing schedules; it does not call an AI model or contact a remote service.

From the Nightshift repository root, run:

```sh
python3 scripts/demo_scheduler_walkthrough.py
```

The script waits for launchd's five-second `StartInterval` trigger. The scheduled workload acquires the normal Nightshift run lock, opens the normal run ledger, and invokes the actual `optimize_codex_automations.py --fleet <temporary-suite> --require-approved` gate on an active suite with no `approved_fingerprint`. The gate must exit `1` and report `pending (never confirmed)`; otherwise the demonstration fails. The runner leaves the queued action untouched, records the run as `deferred`, and closes the ledger. A second process attempts to acquire the same lock during the active run; its expected exit code is `2` (`DEFER`). The script checks the approval queue is unchanged, prints the temporary ledger front matter and runtime log, unloads only its own LaunchAgent, and removes its temporary HOME and project directory.

Expected output shape (timestamps, PID, token, and filename vary):

```text
scheduler=launchd label=com.nightshift.walkthrough.<pid> trigger=StartInterval/5s
approval=held gate=--require-approved exit=1 action=not-run
overlap=blocked exit=2 detail=DEFER lock held by <token> until <UTC timestamp>
ledger=job/runs/<UTC timestamp>.md
runtime-log:
<UTC timestamp> SCHEDULED_START pid=<pid> token=<token>
<UTC timestamp> APPROVAL_GATE <suite job> pending (never confirmed) [merge authority]
<UTC timestamp> APPROVAL_GATE FAIL — --require-approved: 1 job(s) pending or stale.
<UTC timestamp> SCHEDULED_CLOSE approval=held gate=refused ledger=written
ledger-frontmatter:
---
when: <UTC timestamp>
outcome: deferred
units_completed: 0
stop_reason: approval-boundary
failure_class: blocked-by-approval
runtime_s: 8
...
cleanup=confirmed temporary_label_unloaded
```

The dated ledger entry, lock contention result, `--require-approved` refusal, and scheduled workload log shown by a real run are the runtime proof. The command is repeatable; all generated artifacts are temporary and are removed after output is captured. The approval example exercises Nightshift's real suite approval validator; launchd itself does not enforce approval semantics.

The demonstration proves local scheduler dispatch, Nightshift lock acquisition and deferral, and run-ledger persistence on this macOS host. It does not prove behavior for Codex, Claude, Gemini, Cursor, cron, or a remote/cloud scheduler; nor does it test scheduler restart recovery, clock changes, cross-host locking, live AI execution, or any production automation. It creates no recurring schedule: launchd may make another interval eligible while loaded, but the demonstration unloads its isolated label immediately after the first completed run.

## Captured run (2026-12-10)

The command above was run on this host and exited `0`. Observed output:

```text
scheduler=launchd label=com.nightshift.walkthrough.10879 trigger=StartInterval/5s
approval=held gate=--require-approved exit=1 action=not-run
overlap=blocked exit=2 detail=DEFER lock held by <active-run-token> until 2026-12-10T18:31:50.576841+00:00
ledger=job/runs/20261210T183000Z.md
runtime-log:
2026-12-10T18:29:50.628509+00:00 SCHEDULED_START pid=12509 token=<active-run-token>
2026-12-10T18:29:52.171745+00:00 APPROVAL_GATE nightshift-walkthrough integrator  mode=active  pending (never confirmed) [merge authority]
2026-12-10T18:29:52.171868+00:00 APPROVAL_GATE FAIL — --require-approved: 1 job(s) pending or stale.
2026-12-10T18:30:00.459866+00:00 SCHEDULED_CLOSE approval=held gate=refused ledger=written
ledger-frontmatter:
---
when: 2026-12-10T18:30:00.350573+00:00
outcome: deferred
units_completed: 0
stop_reason: approval-boundary
failure_class: blocked-by-approval
runtime_s: 8
merged_shas: []
branches: []
tracker_ids: []
---
The real --require-approved validator refused the pending fixture suite; no queued action ran.
cleanup=confirmed temporary_label_unloaded
```

The script confirmed one dated `runs/` entry, an exit-2 overlap deferral, and launchctl's nonzero lookup for its temporary label after `bootout`. Its output labels the runner's observed approval state and confirms the queued action was not run. The temporary files were removed at successful completion.
