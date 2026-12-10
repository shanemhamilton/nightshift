# Dated scheduler runtime walkthrough

Verified on **2026-12-10** with macOS `launchd`, the locally installed scheduler. The walkthrough uses a temporary HOME and project/job directory, a uniquely named interval LaunchAgent that is unloaded after one run, and a deterministic Python workload. It does not inspect, alter, or activate existing schedules; it does not call an AI model or contact a remote service.

From the Nightshift repository root, run:

```sh
python3 scripts/demo_scheduler_walkthrough.py
```

The script waits for launchd's five-second `StartInterval` trigger. The scheduled workload acquires the normal Nightshift run lock, opens the normal run ledger, and invokes the actual `optimize_codex_automations.py --fleet <temporary-suite> --require-approved` gate on an active suite with no `approved_fingerprint`. The gate must exit `1` and report `pending (never confirmed)`; otherwise the demonstration fails. A harmless queued Python action would write an `approval-action-ran` sentinel inside the temporary root. The harness dispatches this action only if the approval gate returns `0`; for the pending fixture, the gate refuses it and the sentinel stays absent. The run is recorded as `deferred` and the ledger is closed. A second process attempts to acquire the same lock during the active run; its expected exit code is `2` (`DEFER`). The script checks the approval queue is unchanged, prints the temporary ledger front matter and runtime log, unloads only its own LaunchAgent, and removes its temporary HOME and project directory.

Expected output shape (timestamps, PID, token, and filename vary):

```text
launchd-label=com.nightshift.walkthrough.<pid>.<random>
launchd-root=<temporary directory>
scheduler=launchd label=com.nightshift.walkthrough.<pid>.<random> trigger=StartInterval/5s
approval=held gate=--require-approved exit=1 action=not-dispatched sentinel=absent
overlap=blocked exit=2 detail=DEFER lock held by <token> until <UTC timestamp>
ledger=job/runs/<UTC timestamp>.md
runtime-log:
<UTC timestamp> SCHEDULED_START pid=<pid> token=<token>
<UTC timestamp> ACTION_NOT_DISPATCHED validator=refused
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

The dated ledger entry, lock contention result, `--require-approved` refusal, and scheduled workload log shown by a real run are the runtime proof. The command is repeatable; all generated artifacts are temporary and are removed after output is captured. The harness exercises Nightshift's real suite approval validator and explicitly places the harmless action dispatch behind that result; launchd itself does not enforce approval semantics.

The demonstration proves local scheduler dispatch, Nightshift lock acquisition and deferral, and run-ledger persistence on this macOS host. It does not prove behavior for Codex, Claude, Gemini, Cursor, cron, or a remote/cloud scheduler; nor does it test scheduler restart recovery, clock changes, cross-host locking, live AI execution, or any production automation. launchd may make another interval eligible while loaded, but the demonstration unloads its isolated label after the first completed run.

The parent process handles `SIGTERM`, `SIGHUP`, and `SIGINT` only while this demo runs. If interrupted after bootstrap is attempted, it calls `launchctl bootout` for its prechecked, random, demo-only label and verifies that label is absent before the temporary directory is removed. It restores the prior process signal handlers before exiting. This cleanup applies to the demo parent; it does not add handlers to Nightshift workloads or affect any other launchd jobs.

## Captured run (2026-12-10)

The command above was run on this host and exited `0`. Observed output:

```text
launchd-label=com.nightshift.walkthrough.50604.02a26dc81a534e8881220c68c754bb39
launchd-root=<temporary directory; removed after run>
scheduler=launchd label=com.nightshift.walkthrough.50604.02a26dc81a534e8881220c68c754bb39 trigger=StartInterval/5s
approval=held gate=--require-approved exit=1 action=not-dispatched sentinel=absent
overlap=blocked exit=2 detail=DEFER lock held by <active-run-token> until 2026-12-10T18:40:25.626647+00:00
ledger=job/runs/20261210T183834Z.md
runtime-log:
2026-12-10T18:38:25.636323+00:00 SCHEDULED_START pid=52447 token=<active-run-token>
2026-12-10T18:38:25.872071+00:00 ACTION_NOT_DISPATCHED validator=refused
2026-12-10T18:38:25.872221+00:00 APPROVAL_GATE nightshift-walkthrough integrator  mode=active  pending (never confirmed) [merge authority]
2026-12-10T18:38:25.872275+00:00 APPROVAL_GATE FAIL — --require-approved: 1 job(s) pending or stale.
2026-12-10T18:38:34.011234+00:00 SCHEDULED_CLOSE approval=held gate=refused ledger=written
ledger-frontmatter:
---
when: 2026-12-10T18:38:34.005936+00:00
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

The script confirmed one dated `runs/` entry, an exit-2 overlap deferral, an absent action sentinel, and launchctl's nonzero lookup for its temporary label after `bootout`. The temporary directory was removed at successful completion.

## Interruption cleanup check (2026-12-10)

A disposable parent process was separately sent each signal immediately after `launchctl print gui/<uid>/<label>` confirmed its unique label was loaded. A Python `subprocess.Popen` wrapper launched `python3 scripts/demo_scheduler_walkthrough.py`, read its `launchd-label=...` and `launchd-root=...` lines, polled only that generated label until loaded, sent the signal to the demo parent PID, then checked the process status, temporary root, and same label after exit. Results:

```text
SIGTERM: exit=143 expected=143; label_absent=True; root_absent=True; cleanup_line=True
SIGHUP: exit=129 expected=129; label_absent=True; root_absent=True; cleanup_line=True
SIGINT: exit=130 expected=130; label_absent=True; root_absent=True; cleanup_line=True
```

The wrapper verified each temporary root was removed after process exit. These checks cover interruption immediately after the LaunchAgent became visible in the user domain; they do not test power loss or forced `SIGKILL`.
