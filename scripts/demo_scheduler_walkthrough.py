#!/usr/bin/env python3
"""Run a harmless, isolated launchd + Nightshift control-path walkthrough.

This is an opt-in local demonstration, not a production scheduler installer.
It creates one temporary LaunchAgent, runs a deterministic workload, proves a
concurrent acquisition is deferred, and removes only its own temporary agent.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
LOCK = REPO / "scripts" / "run_lock.py"
LEDGER = REPO / "scripts" / "run_ledger.py"
APPROVAL_GATE = REPO / "scripts" / "optimize_codex_automations.py"


class DemoInterrupted(Exception):
    def __init__(self, signum: int):
        self.signum = signum


def run(args: list[str], *, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, text=True, capture_output=True, env=env)
    if check and result.returncode:
        raise RuntimeError(f"command failed ({result.returncode}): {args}\n{result.stdout}{result.stderr}")
    return result


def append_log(path: Path, message: str) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"{datetime.now(timezone.utc).isoformat()} {message}\n")
        stream.flush()


def run_once(root: Path) -> int:
    job = root / "job"
    done = root / "done"
    started = root / "started"
    output = root / "runtime.log"
    if done.exists():
        return 0
    run([sys.executable, str(LOCK), "acquire", str(job), "--locks-root", str(root / "locks"), "--lease-minutes", "2", "--owner-pid", str(os.getpid())])
    token = (job / ".automation.lock" / "owner").read_text(encoding="utf-8").splitlines()[0].split(": ", 1)[1]
    append_log(output, f"SCHEDULED_START pid={os.getpid()} token={token}")
    run([sys.executable, str(LEDGER), "open", str(job)])
    started.write_text("started\n", encoding="utf-8")
    approval_path = job / "human-approval.md"
    approval = approval_path.read_text(encoding="utf-8")
    approval_hash = hashlib.sha256(approval.encode("utf-8")).hexdigest()
    sentinel = root / "approval-action-ran"
    action_code = f"from pathlib import Path; Path({str(sentinel)!r}).write_text('ran')"
    action_argv = [sys.executable, "-c", action_code]
    if "## Await owner approval" not in approval or f"- action: {shlex.join(action_argv)}" not in approval:
        raise RuntimeError("the expected pending approval item is missing")
    gate = run([
        sys.executable, str(APPROVAL_GATE), "--fleet", str(root / "pending-suite.toml"),
        "--require-approved", "--codex-home", str(root / "home" / ".codex"),
    ], check=False)
    gate_output = gate.stdout + gate.stderr
    if gate.returncode == 0:
        run(action_argv)
        append_log(output, "ACTION_DISPATCHED validator=approved")
    else:
        append_log(output, "ACTION_NOT_DISPATCHED validator=refused")
    if gate.returncode != 1 or "pending (never confirmed)" not in gate_output or "FAIL — --require-approved" not in gate_output:
        raise RuntimeError(f"expected the real approval gate to refuse the pending suite; exit={gate.returncode}\n{gate_output}")
    for line in gate_output.splitlines():
        if "pending (never confirmed)" in line or "FAIL — --require-approved" in line:
            append_log(output, f"APPROVAL_GATE {line.strip()}")
    time.sleep(8)
    # The pending fixture must leave both its queue and sentinel untouched.
    if hashlib.sha256(approval_path.read_bytes()).hexdigest() != approval_hash:
        raise RuntimeError("the pending approval item changed during the run")
    if sentinel.exists():
        raise RuntimeError("approval-gated action unexpectedly ran")
    run([sys.executable, str(LEDGER), "close", str(job), "--outcome", "deferred", "--units", "0", "--stop-reason", "approval-boundary", "--failure-class", "blocked-by-approval", "--notes", "The real --require-approved validator refused the pending fixture suite; no queued action ran."])
    done.write_text("done\n", encoding="utf-8")
    append_log(output, "SCHEDULED_CLOSE approval=held gate=refused ledger=written")
    run([sys.executable, str(LOCK), "release", str(job), "--token", token])
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-once", type=Path, metavar="TEMP_ROOT", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.run_once is not None:
        return run_once(args.run_once)
    if sys.platform != "darwin":
        parser.error("this walkthrough requires macOS launchd")
    uid = os.getuid()
    domain = f"gui/{uid}"
    label = f"com.nightshift.walkthrough.{os.getpid()}.{uuid.uuid4().hex}"
    signals = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
    previous_handlers = {sig: signal.getsignal(sig) for sig in signals}
    cleaning_up = False
    interrupted: int | None = None

    def handle_signal(signum: int, _frame: object) -> None:
        nonlocal interrupted
        interrupted = signum
        if not cleaning_up:
            raise DemoInterrupted(signum)

    for sig in signals:
        signal.signal(sig, handle_signal)

    try:
        try:
            with tempfile.TemporaryDirectory(prefix="nightshift-launchd-") as temp:
                root = Path(temp)
                home = root / "home"
                home.mkdir()
                (home / ".codex").mkdir()
                job = root / "job"
                job.mkdir()
                (root / "project").mkdir()
                (root / "pending-suite.toml").write_text(
                    "[suite]\nproject = \"Nightshift Walkthrough\"\n"
                    f"workspace = {json.dumps(str(root / 'project'))}\n\n"
                    "[[job]]\nid = \"nightshift-walkthrough\"\n"
                    "name = \"Nightshift Walkthrough\"\ntemplate = \"P11\"\n"
                    "template_version = 2\nphase = \"integrator\"\nmerge_authority = true\n"
                    "schedule = \"0 1 * * *\"\nwrite_scope = [\"**\"]\nmode = \"active\"\n",
                    encoding="utf-8",
                )
                sentinel = root / "approval-action-ran"
                action_code = f"from pathlib import Path; Path({str(sentinel)!r}).write_text('ran')"
                action_argv = [sys.executable, "-c", action_code]
                action = shlex.join(action_argv)
                approval_path = job / "human-approval.md"
                approval_path.write_text(
                    "# Human approval queue\n\nUnsafe actions await owner approval.\n\n"
                    "## Await owner approval\n- risk: low\n- suggested_default: keep queued\n"
                    f"- action: {action}\n- first_seen: "
                    + datetime.now(timezone.utc).date().isoformat()
                    + "\n- evidence: disposable walkthrough\n",
                    encoding="utf-8",
                )
                plist_path = root / "agent.plist"
                stdout = root / "launchd.stdout.log"
                stderr = root / "launchd.stderr.log"
                plist = {
                    "Label": label,
                    "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "--run-once", str(root)],
                    "StartInterval": 5,
                    "RunAtLoad": False,
                    "EnvironmentVariables": {"HOME": str(home), "PYTHONUNBUFFERED": "1"},
                    "StandardOutPath": str(stdout),
                    "StandardErrorPath": str(stderr),
                }
                plist_path.write_bytes(plistlib.dumps(plist))

                contention: dict[str, str | int] = {}

                def contend() -> None:
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline:
                        if (root / "started").exists():
                            result = run([sys.executable, str(LOCK), "acquire", str(job), "--locks-root", str(root / "locks"), "--lease-minutes", "2"], check=False)
                            contention["exit"] = result.returncode
                            contention["output"] = (result.stdout + result.stderr).strip()
                            return
                        time.sleep(0.05)
                    contention["error"] = "scheduled workload did not start before timeout"

                contender = threading.Thread(target=contend, daemon=True)
                bootstrap_attempted = False
                try:
                    if run(["launchctl", "print", f"{domain}/{label}"], check=False).returncode == 0:
                        raise RuntimeError(f"refusing to replace pre-existing LaunchAgent {label}")
                    contender.start()
                    print(f"launchd-label={label}", flush=True)
                    print(f"launchd-root={root}", flush=True)
                    bootstrap_attempted = True
                    result = run(["launchctl", "bootstrap", domain, str(plist_path)], check=False)
                    if result.returncode:
                        raise RuntimeError(f"launchctl bootstrap failed: {result.stderr.strip()}")
                    deadline = time.monotonic() + 45
                    while time.monotonic() < deadline and not (root / "done").exists():
                        time.sleep(0.1)
                    contender.join(timeout=2)
                    if not (root / "done").exists():
                        raise RuntimeError("launchd did not complete the scheduled workload within 45 seconds")
                    if contention.get("exit") != 2:
                        raise RuntimeError(f"expected concurrent acquire exit 2; observed {contention}")
                    ledger_entries = sorted((job / "runs").glob("*.md"))
                    if len(ledger_entries) != 1:
                        raise RuntimeError(f"expected exactly one dated ledger entry, found {len(ledger_entries)}")
                    if sentinel.exists():
                        raise RuntimeError("approval-gated action ran")
                    print(f"scheduler=launchd label={label} trigger=StartInterval/5s")
                    print("approval=held gate=--require-approved exit=1 action=not-dispatched sentinel=absent")
                    print(f"overlap=blocked exit={contention['exit']} detail={contention['output']}")
                    print(f"ledger={ledger_entries[0].relative_to(root)}")
                    print("runtime-log:")
                    print((root / "runtime.log").read_text(encoding="utf-8"), end="")
                    print("ledger-frontmatter:")
                    print("\n".join(ledger_entries[0].read_text(encoding="utf-8").splitlines()[:12]))
                finally:
                    cleaning_up = True
                    try:
                        if contender.ident is not None:
                            contender.join(timeout=1)
                        if bootstrap_attempted:
                            run(["launchctl", "bootout", f"{domain}/{label}"], check=False)
                            still_loaded = run(["launchctl", "print", f"{domain}/{label}"], check=False)
                            if still_loaded.returncode == 0:
                                raise RuntimeError("temporary LaunchAgent remained loaded after bootout")
                            print("cleanup=confirmed temporary_label_unloaded", flush=True)
                    finally:
                        cleaning_up = False
        except DemoInterrupted as exc:
            interrupted = exc.signum
    finally:
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
    if interrupted is not None:
        print(f"interrupted signal={signal.Signals(interrupted).name} cleanup=complete", file=sys.stderr)
        return 128 + interrupted
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
