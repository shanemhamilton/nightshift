#!/usr/bin/env python3
"""
selftest_digest.py — end-to-end checks for approval_digest.py (D1/D2/D4).

Builds a throwaway codex-home under a temp dir with `<home>/automations/<job>/
human-approval.md` fixtures, exercises the digest + resolve round-trip, the
D2 classify()/aging rules, and the D4 emit-only artifacts. No network, no real
~/.codex touched — every invocation passes --codex-home into the temp dir.

Run: python3 scripts/selftest_digest.py   (exit 0 = all pass)
"""
from __future__ import annotations

import datetime as _dt
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, fn):
    s = importlib.util.spec_from_file_location(name, HERE / fn)
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


AD = _load("ad", "approval_digest.py")

PASSED = 0
FAILED = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}  {detail}")


def run_main(argv: list[str]) -> tuple[int, str]:
    # --codex-home scopes only Codex. Other agent roots still use the process home.
    with tempfile.TemporaryDirectory() as test_home:
        env = {**os.environ, "HOME": test_home, "CODEX_HOME": str(Path(test_home) / ".codex")}
        proc = subprocess.run([sys.executable, str(HERE / "approval_digest.py"), *argv],
                              env=env, cwd=test_home, capture_output=True, text=True)
        return proc.returncode, proc.stdout + (proc.stderr if proc.returncode else "")


def make_job(autos: Path, job_id: str, body: str) -> Path:
    d = autos / job_id
    d.mkdir(parents=True, exist_ok=True)
    f = d / "human-approval.md"
    f.write_text(body, encoding="utf-8")
    return f


def make_codex_job(autos: Path, job_id: str, body: str) -> Path:
    f = make_job(autos, job_id, body)
    (f.parent / "automation.toml").write_text(
        "version = 1\n"
        f'id = "{job_id}"\n'
        'kind = "cron"\n'
        f'name = "{job_id}"\n'
        'prompt = "do the thing"\n'
        'status = "ACTIVE"\n'
        'rrule = "FREQ=DAILY;BYHOUR=3;BYMINUTE=0"\n'
        'cwds = ["/tmp"]\n',
        encoding="utf-8",
    )
    return f


def write_digest_run(job_dir: Path, *, when: _dt.datetime,
                     merged_shas: list[str] | None = None) -> None:
    runs_dir = job_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    record = AD.FR.state_schema.blank_record()
    record["when"] = when.isoformat()
    record["outcome"] = "success"
    record["units_completed"] = 1
    record["stop_reason"] = "queue-drained"
    record["failure_class"] = "none"
    record["merged_shas"] = merged_shas or []
    rendered = AD.FR.state_schema.render_frontmatter(record)
    path = runs_dir / (when.strftime("%Y%m%dT%H%M%SZ") + ".md")
    path.write_text(rendered, encoding="utf-8")


STRUCTURED_ITEM = """## Delete the stale feature branch after merge
- risk: low
- suggested_default: delete it
- action: git push origin --delete feature/old-thing
- first_seen: {date}
- evidence: automations/demo-app/runs/2026-06-20.md
"""


def test_round_trip(root: Path) -> None:
    codex_home = root / "rt-home"
    autos = codex_home / "automations"
    today = _dt.date.today()
    fseen = (today - _dt.timedelta(days=1)).isoformat()
    job_path = make_job(autos, "demo-app-repo-hygiene",
                        STRUCTURED_ITEM.format(date=fseen))

    rc, out = run_main(["--write", "--codex-home", str(codex_home)])
    check("round-trip: --write exits 0", rc == 0, out)
    digest_path = codex_home / "DAILY-APPROVALS.md"
    check("round-trip: digest written", digest_path.is_file())
    digest_text = digest_path.read_text(encoding="utf-8")
    check("round-trip: has approve checkbox", "- [ ] approve" in digest_text, digest_text)
    check("round-trip: has ao:item marker", "<!-- ao:item id=ao_" in digest_text, digest_text)

    marker = re.search(r"<!-- ao:item id=(ao_[0-9a-f]{8}) src=(\S+) srchash=([0-9a-f]{12}) -->",
                       digest_text)
    check("round-trip: marker parses", marker is not None, digest_text)
    if not marker:
        return
    check("round-trip: marker src matches source file",
          Path(marker.group(2)) == job_path.resolve(), marker.group(2))

    # Operator edits the digest: check the box, add a decision.
    edited = digest_text.replace("- [ ] approve", "- [x] approve", 1)
    edited = edited.replace(
        marker.group(0), f"decision: go ahead\n{marker.group(0)}", 1)
    digest_path.write_text(edited, encoding="utf-8")

    rc, out = run_main(["resolve", "--digest", str(digest_path),
                        "--codex-home", str(codex_home)])
    check("round-trip: resolve exits 0", rc == 0, out)
    check("round-trip: resolve reports 1 resolved", "1 resolved" in out, out)

    src_after = job_path.read_text(encoding="utf-8")
    check("round-trip: item moved to ## Resolved in source",
          "## Resolved" in src_after and "go ahead" in src_after, src_after)
    check("round-trip: original item heading removed from source",
          "## Delete the stale feature branch after merge" not in
          src_after.split("## Resolved")[0], src_after)

    memory_path = job_path.parent / "memory.md"
    check("round-trip: memory.md created", memory_path.is_file())
    if memory_path.is_file():
        mem_text = memory_path.read_text(encoding="utf-8")
        check("round-trip: decision landed in ## Stable decisions",
              "## Stable decisions" in mem_text and "go ahead" in mem_text, mem_text)

    # A real pending item after the archive still belongs in the digest.
    pending = "Resolved reports still need a retention review"
    pending_action = "Review the local retention policy"
    job_path.write_text(
        src_after + "\n- [ ] archived note\n\n"
        f"## {pending}\n- risk: medium\n- action: {pending_action}\n"
        f"- first_seen: {fseen}\n",
        encoding="utf-8",
    )
    archived = job_path.read_text(encoding="utf-8")
    check("round-trip: archive retains the original action",
          "- action: git push origin --delete feature/old-thing" in archived, archived)

    rc, out2 = run_main(["--codex-home", str(codex_home)])
    check("round-trip: rendered digest includes exactly one active action",
          rc == 0 and "1 item(s)" in out2 and out2.count("- action:") == 1
          and f"- action: {pending_action}" in out2, out2)
    rc, json_out = run_main(["--json", "--codex-home", str(codex_home)])
    fresh = json.loads(json_out)
    check("round-trip: JSON excludes the archive and retains later pending items",
          rc == 0 and [(item["ask"], item.get("action")) for item in fresh["items"]]
          == [(pending, pending_action)] and not fresh["malformed"], json_out)
    check("round-trip: refreshing the digest leaves the source intact",
          job_path.read_text(encoding="utf-8") == archived)


def test_resolve_two_from_one_queue(root: Path) -> None:
    codex_home = root / "batch home srchash=0123456789ab"
    selected = {"Review local changelog", "Review local roadmap"}
    untouched = "Review local roadmap after next sprint"
    date = _dt.date.today().isoformat()
    source = make_job(
        codex_home / "automations", "batch-job",
        "# Queue\n\n" + "\n".join(
            f"## {ask}\n- risk: low\n- action: {ask}\n- first_seen: {date}\n"
            for ask in ("Review local changelog", "Review local roadmap", untouched)
        ),
    )
    rc, _ = run_main(["--write", "--codex-home", str(codex_home)])
    check("batch: generated the digest", rc == 0)
    digest = codex_home / "DAILY-APPROVALS.md"
    lines = digest.read_text(encoding="utf-8").splitlines(keepends=True)
    should_approve = False
    for n, line in enumerate(lines):
        if line.startswith("### "):
            should_approve = line.split(" — ", 1)[1].split("  `", 1)[0] in selected
        if should_approve and line == "- [ ] approve\n":
            lines[n] = "- [x] approve\n"
    digest.write_text("".join(lines), encoding="utf-8")

    rc, out = run_main(["resolve", "--codex-home", str(codex_home)])
    check("batch: resolves two decisions from a source path with spaces",
          rc == 0 and "2 resolved, 0 skipped" in out, out)
    remaining, _, archive = source.read_text(encoding="utf-8").partition("\n## Resolved\n")
    check("batch: preserves the longer unselected heading and action",
          f"## {untouched}\n- risk: low\n- action: {untouched}\n" in remaining
          and untouched not in archive, remaining)
    check("batch: records each selected decision in the archive",
          all(f"## {ask}\n" in archive for ask in selected), archive)
    memory_path = source.parent / "memory.md"
    memory = memory_path.read_text(encoding="utf-8") if memory_path.exists() else ""
    check("batch: records both stable decisions",
          all(f"{ask}: approved" in memory for ask in selected), memory)


def test_stale_source_refusal(root: Path) -> None:
    codex_home = root / "stale home"
    autos = codex_home / "automations"
    today = _dt.date.today()
    fseen = (today - _dt.timedelta(days=1)).isoformat()
    job_path = make_job(autos, "demo-app-repo-hygiene",
                        STRUCTURED_ITEM.format(date=fseen))

    rc, out = run_main(["--write", "--codex-home", str(codex_home)])
    check("stale: --write exits 0", rc == 0, out)
    digest_path = codex_home / "DAILY-APPROVALS.md"
    digest_text = digest_path.read_text(encoding="utf-8")

    # Modify the source AFTER the digest was generated (hash now stale).
    changed_source = job_path.read_bytes() + b"\n<!-- edited -->\n"
    job_path.write_bytes(changed_source)

    edited = digest_text.replace("- [ ] approve", "- [x] approve", 1)
    digest_path.write_text(edited, encoding="utf-8")

    rc, out = run_main(["resolve", "--digest", str(digest_path),
                        "--codex-home", str(codex_home)])
    check("stale: resolve exits 0", rc == 0, out)
    check("stale: resolve reports 0 resolved, 1 skipped",
          "0 resolved, 1 skipped" in out, out)
    check("stale: skip reason mentions source changed",
          "source changed since digest" in out, out)

    check("stale: leaves the changed source and memory alone",
          job_path.read_bytes() == changed_source and not (job_path.parent / "memory.md").exists())


def test_out_of_scope_source_refusal(root: Path) -> None:
    codex_home = root / "source-home"
    job_path = make_job(codex_home / "automations", "source-job",
                        STRUCTURED_ITEM.format(date=_dt.date.today().isoformat()))
    source_bytes = job_path.read_bytes()
    rc, out = run_main(["--write", "--codex-home", str(codex_home)])
    check("scope: digest generated", rc == 0, out)
    digest = codex_home / "DAILY-APPROVALS.md"
    digest.write_text(digest.read_text().replace("- [ ] approve", "- [x] approve", 1))

    rc, out = run_main(["resolve", "--digest", str(digest),
                        "--codex-home", str(root / "other-home")])
    check("scope: skips a source outside the selected automation queues",
          rc == 0 and "0 resolved, 1 skipped" in out, out)
    check("scope: leaves the source and memory alone",
          job_path.read_bytes() == source_bytes and not (job_path.parent / "memory.md").exists())


def test_classify_table(root: Path) -> None:
    cases = [
        ({"ask": "bump a dependency", "risk": "low", "_explicit_risk": True}, "safe",
         "risk: low -> safe"),
        ({"ask": "delete stale branch feature/xyz", "risk": "unknown",
          "_explicit_risk": False}, "safe",
         "unknown risk + SAFE_HINTS, no risk field -> safe"),
        ({"ask": "delete the release branch on origin/main", "risk": "unknown",
          "_explicit_risk": False}, "judgment",
         "deny regex beats SAFE_HINTS -> judgment"),
        ({"ask": "deploy the new build to prod", "risk": "high",
          "_explicit_risk": True}, "judgment",
         "risk: high deploy -> judgment"),
    ]
    for item, expected, label in cases:
        got = AD.classify(item)
        check(f"classify: {label}", got == expected, f"got {got!r}")


def test_aging(root: Path) -> None:
    today = _dt.date(2026, 7, 1)
    old_date = (today - _dt.timedelta(days=10)).isoformat()
    recent_date = (today - _dt.timedelta(days=1)).isoformat()
    items = [
        {"ask": "old risky thing", "risk": "high", "_explicit_risk": True,
         "action": "review", "first_seen": old_date, "project": "Demo",
         "agent": "codex", "source": "demo-job", "_srcpath": "/tmp/x.md",
         "_srchash": "0" * 12},
        {"ask": "recent risky thing", "risk": "high", "_explicit_risk": True,
         "action": "review", "first_seen": recent_date, "project": "Demo",
         "agent": "codex", "source": "demo-job", "_srcpath": "/tmp/x.md",
         "_srchash": "0" * 12},
    ]
    digest = AD.build_digest(items, [], today)
    check("aging: old item marked AGED", "⚠ AGED" in digest, digest)
    needs_judgment = digest.split("## Needs judgment")[1].split("## Safe")[0]
    aged_pos = needs_judgment.find("old risky thing")
    recent_pos = needs_judgment.find("recent risky thing")
    check("aging: AGED item sorts first within Needs judgment",
          0 <= aged_pos < recent_pos, needs_judgment)
    check("aging: is_aged() true at >=7 days",
          AD.is_aged(items[0], today) is True)
    check("aging: is_aged() false at 1 day",
          AD.is_aged(items[1], today) is False)


def _plutil_available() -> bool:
    return shutil.which("plutil") is not None


def test_emit_launchd_cron(root: Path) -> None:
    rc, out = run_main(["--emit-launchd"])
    check("emit-launchd: exits 0", rc == 0, out)
    check("emit-launchd: looks like a plist",
          out.strip().startswith("<?xml") and "<plist" in out, out[:200])

    if _plutil_available():
        plist_path = root / "digest.plist"
        plist_path.write_text(out, encoding="utf-8")
        proc = subprocess.run(["plutil", "-lint", str(plist_path)],
                              capture_output=True, text=True)
        check("emit-launchd: passes plutil -lint",
              proc.returncode == 0 and "OK" in proc.stdout,
              proc.stdout + proc.stderr)
    else:
        print("  SKIP  emit-launchd: plutil not available on this host")

    rc, out = run_main(["--emit-cron"])
    check("emit-cron: exits 0", rc == 0, out)
    check("emit-cron: starts with 40 6 * * *", out.startswith("40 6 * * *"), out)


def test_nonexistent_codex_home(root: Path) -> None:
    rc, out = run_main(["--codex-home", str(root / "nonexistent-codex-home")])
    check("nonexistent codex-home: exits 0", rc == 0, out)
    check("nonexistent codex-home: prints an empty-ish digest",
          "0 item(s)" in out, out)


PENDING_ITEM = """## Rotate the staging API key
- risk: medium
- suggested_default: rotate it
- action: rotate staging key in vault
- first_seen: {date}
- evidence: automations/skincrafter/runs/2026-06-20.md
"""


def test_project_from_manifest(root: Path) -> None:
    """F2: a job listed in a suite manifest resolves to the manifest's
    [suite].project label, NOT a Title-Cased first-hyphen-segment guess."""
    codex_home = root / "manifest-home"
    autos = codex_home / "automations"
    today = _dt.date.today()
    fseen = (today - _dt.timedelta(days=1)).isoformat()

    suites_dir = autos / "suites"
    suites_dir.mkdir(parents=True, exist_ok=True)
    (suites_dir / "skincrafter.toml").write_text(
        '[suite]\n'
        'project = "SkinCrafter"\n'
        'workspace = "/tmp/skincrafter"\n\n'
        '[[job]]\n'
        'id = "skincrafter-code-security"\n'
        'template = "P2"\n',
        encoding="utf-8")
    make_job(autos, "skincrafter-code-security", PENDING_ITEM.format(date=fseen))

    rc, out = run_main(["--codex-home", str(codex_home)])
    check("manifest project: exits 0", rc == 0, out)
    check("manifest project: shows SkinCrafter from the manifest",
          "SkinCrafter —" in out, out)
    check("manifest project: does NOT show split-guess 'Skincrafter'",
          "Skincrafter —" not in out, out)
    check("manifest project: does NOT show first-segment guess 'Code'",
          "Code —" not in out, out)

    rc, out = run_main(["--json", "--codex-home", str(codex_home)])
    check("manifest project (json): exits 0", rc == 0, out)
    check("manifest project (json): project is SkinCrafter",
          '"project": "SkinCrafter"' in out, out)


def test_project_fallback_full_job_id(root: Path) -> None:
    """F2: a job with NO manifest entry falls back to the full job id (e.g.
    "code-security"), never the first hyphen segment ("Code")."""
    codex_home = root / "fallback-home"
    autos = codex_home / "automations"
    today = _dt.date.today()
    fseen = (today - _dt.timedelta(days=1)).isoformat()
    make_job(autos, "code-security", PENDING_ITEM.format(date=fseen))

    rc, out = run_main(["--codex-home", str(codex_home)])
    check("fallback project: exits 0", rc == 0, out)
    check("fallback project: shows full job id 'code-security'",
          "code-security —" in out, out)
    check("fallback project: does NOT show first-segment guess 'Code'",
          "Code —" not in out, out)

    rc, out = run_main(["--json", "--codex-home", str(codex_home)])
    check("fallback project (json): exits 0", rc == 0, out)
    check("fallback project (json): project is full job id",
          '"project": "code-security"' in out, out)


def test_write_refreshes_fleet_report_summary(root: Path) -> None:
    """A written morning digest should not copy a stale FLEET-REPORT headline."""
    home = root / "fleet-home"
    codex_home = home / ".codex"
    autos = codex_home / "automations"
    today = _dt.date.today()
    fseen = (today - _dt.timedelta(days=1)).isoformat()
    job_path = make_codex_job(autos, "demo-app-repo-hygiene",
                              STRUCTURED_ITEM.format(date=fseen))
    write_digest_run(
        job_path.parent,
        when=_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=1),
        merged_shas=["abc123"],
    )
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / "FLEET-REPORT.md").write_text(
        "# Fleet report - stale\n\n28 jobs, 0 runs (7d), 0 merges (7d)\n",
        encoding="utf-8",
    )

    rc, out = run_main(["--write", "--codex-home", str(codex_home)])
    check("fleet refresh: --write exits 0", rc == 0, out)
    check("fleet refresh: digest stdout has fresh headline",
          "Fleet: 1 jobs, 1 runs (7d), 1 merges (7d)" in out, out)
    digest_text = (codex_home / "DAILY-APPROVALS.md").read_text(encoding="utf-8")
    check("fleet refresh: written digest has fresh headline",
          "Fleet: 1 jobs, 1 runs (7d), 1 merges (7d)" in digest_text,
          digest_text)
    report_text = (codex_home / "FLEET-REPORT.md").read_text(encoding="utf-8")
    check("fleet refresh: FLEET-REPORT.md was refreshed",
          "1 jobs, 1 runs (7d), 1 merges (7d)" in report_text and
          "28 jobs, 0 runs" not in report_text,
          report_text)


def test_write_skips_fleet_refresh_when_home_unmappable(root: Path) -> None:
    """A --codex-home that isn't literally named `.codex` has no safe inverse
    mapping back to a user home, so --write must NOT attempt a fleet-report
    refresh: any existing FLEET-REPORT.md is left byte-for-byte as-is, and no
    stray `.codex` dir is created under it (which a wrong fallback path would
    produce, since fleet_report._write_report always appends `.codex` itself)."""
    codex_home = root / "custom-home"  # deliberately NOT named ".codex"
    autos = codex_home / "automations"
    today = _dt.date.today()
    fseen = (today - _dt.timedelta(days=1)).isoformat()
    make_job(autos, "demo-app-repo-hygiene", STRUCTURED_ITEM.format(date=fseen))

    codex_home.mkdir(parents=True, exist_ok=True)
    stale_report = "# Fleet report - stale\n\n28 jobs, 0 runs (7d), 0 merges (7d)\n"
    (codex_home / "FLEET-REPORT.md").write_text(stale_report, encoding="utf-8")

    rc, out = run_main(["--write", "--codex-home", str(codex_home)])
    check("unmappable home: --write exits 0", rc == 0, out)
    check("unmappable home: digest stdout keeps the pre-existing (stale) headline",
          "Fleet: 28 jobs, 0 runs (7d), 0 merges (7d)" in out, out)

    report_text = (codex_home / "FLEET-REPORT.md").read_text(encoding="utf-8")
    check("unmappable home: FLEET-REPORT.md left byte-for-byte untouched",
          report_text == stale_report, report_text)
    check("unmappable home: no stray nested .codex dir was created",
          not (codex_home / ".codex").exists())


def test_reserved_suites_dir_not_a_job(root: Path) -> None:
    # Regression: iter_queue_files must exclude RESERVED_JOB_DIR_NAMES (e.g.
    # "suites"), like fleet_health/fleet_report do. A stray human-approval.md
    # under a reserved dir must not surface as a phantom job.
    codex_home = root / "phantom-home"
    autos = codex_home / "automations"
    fseen = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    make_job(autos, "demo-app-repo-hygiene", STRUCTURED_ITEM.format(date=fseen))
    make_job(autos, "suites", STRUCTURED_ITEM.format(date=fseen))  # reserved dir name

    rc, out = run_main(["--write", "--codex-home", str(codex_home)])
    check("reserved-dir: --write exits 0", rc == 0, out)
    digest_text = (codex_home / "DAILY-APPROVALS.md").read_text(encoding="utf-8")
    check("reserved-dir: a real job is still surfaced",
          "<!-- ao:item id=ao_" in digest_text, digest_text)
    check("reserved-dir: stray file under suites/ is not surfaced as a job",
          "suites/human-approval.md" not in digest_text, digest_text)


def test_closeout_during_report(root: Path) -> None:
    home = root / "overlap"
    job = make_job(home / "automations", "overlap", "").parent
    ledger = _load("overlap_ledger", "run_ledger.py")
    original_write = ledger._write_run_files
    original_lock = AD.FR.state_schema.ledger_lock
    started, reading = Event(), Event()

    def paused_write(*args):
        started.set()
        assert reading.wait(5)
        original_write(*args)

    def reader(*args, **kwargs):
        reading.set()
        return original_lock(*args, **kwargs)

    item = {"id": "fixture", "stage": "closed", "summary": "Concurrent outcome", "evidence": "verified"}
    with mock.patch.dict(os.environ, {"HOME": str(root)}), \
         mock.patch.object(ledger, "_write_run_files", paused_write), \
         mock.patch.object(AD.FR.state_schema, "ledger_lock", reader), \
         ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(ledger.main, ["close", str(job), "--outcome", "success", "--units", "1",
                                         "--failure-class", "none", "--stop-reason", "done",
                                         "--item", json.dumps(item)])
        assert started.wait(5)
        rc = AD._publish_morning(home, True, None)
        check("a close in flight at cutoff is included", rc == future.result() == 0 and
              "Concurrent outcome" in (home / "MORNING-DIGEST.md").read_text())


def test_morning_digest_and_email_idempotency(root: Path) -> None:
    home = root / "morning-home"
    job = make_job(home / "automations", "first", STRUCTURED_ITEM.format(date="2026-01-01")).parent
    other = make_job(home / "automations", "second", "").parent
    for folder in (job, other, job):
        item = {"id": "t1", "summary": "Merged safe change", "stage": "merged",
                "evidence": "/private/path"}
        subprocess.run([sys.executable, str(HERE / "run_ledger.py"), "close", str(folder),
                        "--outcome", "success", "--units", "1", "--failure-class", "none",
                        "--stop-reason", "done", "--item", json.dumps(item)], check=True)
    args = ["--morning", "--write", "--codex-home", str(home), "--channel", "email"]
    with mock.patch.dict(os.environ, {"HOME": str(root), "AO_DIGEST_EMAIL": "test@example.com",
                                      "AO_DIGEST_EXTERNAL_OPTIN": "0"}), \
            mock.patch.object(AD.subprocess, "run") as send:
        check("email requires opt-in", AD.main(args) == 1 and not send.called)
        os.environ["AO_DIGEST_EXTERNAL_OPTIN"] = "1"
        send.side_effect = OSError("unavailable")
        check("failed delivery preserves report and retry", AD.main(args) == 1
              and (home / "MORNING-DIGEST.md").exists() and not (home / ".morning-email.json").exists())
        send.side_effect = None
        check("one successful dispatch across retries", AD.main(args) == AD.main(args) == 0
              and send.call_count == 2)
        digest = (home / "MORNING-DIGEST.md").read_text()
        check("dedupe within projects and preserve equal IDs across projects",
              digest.count("Merged safe change") == 2 and "first — merged" in digest
              and "second — merged" in digest and "/private/path" not in digest, digest)
        check("outcomes before decisions", digest.index("## Completed") < digest.index("Delete the stale"))
        prior = json.loads((home / ".morning-email.json").read_text())
        now = _dt.datetime.now(_dt.timezone.utc)
        next_digest, _ = AD._morning_digest(home, _dt.datetime.fromisoformat(prior["until"]),
                                            now, prior["asks"])
        check("do not repeat outcomes or unchanged asks", "Merged safe" not in next_digest
              and "Delete the stale" not in next_digest and "remain open" in next_digest)
        uncertain = root / "uncertain"
        with mock.patch.object(Path, "replace", side_effect=OSError("cursor write failed")):
            first = AD._publish_morning(uncertain, True, "email")
        check("successful send followed by cursor failure cannot send twice",
              first == AD._publish_morning(uncertain, True, "email") == 1 and send.call_count == 3)
        send.side_effect = subprocess.TimeoutExpired("sendmail", 30)
        timeout = root / "timeout"
        check("timeout leaves submission uncertain and blocks duplicate mail",
              AD._publish_morning(timeout, True, "email") == AD._publish_morning(timeout, True, "email") == 1
              and send.call_count == 4)
        interrupted = root / "interrupted"
        send.side_effect = subprocess.CalledProcessError(-9, "sendmail")
        check("signal after possible acceptance blocks duplicate mail",
              AD._publish_morning(interrupted, True, "email") == AD._publish_morning(interrupted, True, "email") == 1
              and send.call_count == 5)
        send.reset_mock()
        os.environ["AO_DIGEST_EMAIL"] = "test@example.com\nBcc: x@example.com"
        with mock.patch.object(AD, "_roots", return_value=[]):
            check("invalid recipient is refused", AD._publish_morning(root / "invalid", True, "email") == 1
                  and not send.called)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        test_round_trip(root)
        test_resolve_two_from_one_queue(root)
        test_stale_source_refusal(root)
        test_out_of_scope_source_refusal(root)
        test_classify_table(root)
        test_aging(root)
        test_emit_launchd_cron(root)
        test_nonexistent_codex_home(root)
        test_project_from_manifest(root)
        test_project_fallback_full_job_id(root)
        test_write_refreshes_fleet_report_summary(root)
        test_write_skips_fleet_refresh_when_home_unmappable(root)
        test_reserved_suites_dir_not_a_job(root)
        test_closeout_during_report(root)
        test_morning_digest_and_email_idempotency(root)

    print(f"\n{PASSED} passed, {FAILED} failed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
