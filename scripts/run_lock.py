#!/usr/bin/env python3
"""
run_lock.py — deterministic concurrency-lock helper for automations.

Implements the lock semantics prosed in the Automation Optimizer Protocol v4
managed block (see optimize_codex_automations.py BLOCK_HISTORY[4]): the lock
is a DIRECTORY created with `os.mkdir` (atomic — raises FileExistsError if it
already exists, which is the contention signal). Owner info is recorded in a
FIXED-format `owner` file INSIDE that directory, so every agent that acquires
a lock writes the same shape instead of improvising (the live fleet today has
inconsistent `token=` vs `run_token=` owner files because agents free-form it).

Subcommands: acquire, status, release, reclaim, reap, extend. See --help on each.

`acquire` transparently reclaims a workspace lock whose holder is provably
abandoned (dead pid AND expired lease); a live/unexpired workspace lock still
DEFERS. `reap` removes abandoned workspace locks under a locks-root without
holding them (operational cleanup for leaked locks).

Exit codes:
  0  success
  1  usage error (bad args, missing job dir, etc.)
  2  DEFER — lock is contended/not-abandoned; this is a normal, expected
     outcome for a concurrent run, never an uncaught exception.

Owner file format (one `key: value` line each, ISO 8601 UTC timestamps):
  token: <unique run token>
  pid: <int>              # the DURABLE owner pid when --owner-pid is passed,
                          # else run_lock.py's own (transient) pid
  host: <str>
  cwd: <str>
  start: <ISO8601 UTC>
  lease_until: <ISO8601 UTC>
  pid_trusted: true       # present ONLY when --owner-pid was supplied

Liveness/reclaim: the LEASE is authoritative. run_lock.py is a short-lived CLI
subprocess, so a pid it records for itself dies right after acquire and is NOT
trusted — only a caller-supplied same-host owner pid (pid_trusted) can shortcut
the lease when it is provably dead. A dead UNTRUSTED pid never means abandoned.

Stdlib only (Python 3.11+): argparse, pathlib, os, socket, json, datetime.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOCK_DIR_NAME = ".automation.lock"
WORKSPACE_LOCKS_SUBDIR = ".workspace-locks"
OWNER_FILE_NAME = "owner"
DEFAULT_LEASE_MINUTES = 120
OWNER_FIELDS = ("token", "pid", "host", "cwd", "start", "lease_until", "pid_trusted")
EXIT_USAGE = 1
EXIT_DEFER = 2


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def make_token(pid: int, host: str, start_iso: str) -> str:
    """Deterministically-unique token from pid+host+start, no randomness."""
    raw = f"{pid}-{host}-{start_iso}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"{pid}-{digest}"


def is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, just not ours
    except OSError:
        return False
    return True


# Legacy owner files still on the live fleet used `key=value` with variant
# field names. Map those variants onto the canonical keys the rest of run_lock
# reads (token/pid/host/cwd/start/lease_until). WRITES stay v5-only (see
# write_owner); only READS tolerate the legacy shapes.
_OWNER_KEY_ALIASES = {
    "run_token": "token",
    "started_at": "start",
}


def _split_owner_line(line: str) -> tuple[str, str] | None:
    """Split one owner line into (key, value) on the FIRST separator only —
    either `key: value` (v5) or `key=value` (legacy), whichever character
    appears first. Splitting on the first separator keeps ISO timestamps
    (which contain their own colons) intact."""
    colon = line.find(":")
    equals = line.find("=")
    positions = [i for i in (colon, equals) if i != -1]
    if not positions:
        return None
    sep = min(positions)
    return line[:sep].strip(), line[sep + 1:].strip()


def parse_owner(lock_dir: Path) -> dict | None:
    """Leniently read `<lock_dir>/owner` into a dict. None if missing/unreadable.

    Tolerant of BOTH the v5 `key: value` format and the legacy `key=value`
    format still present on the fleet, normalizing variant field names
    (run_token->token, started_at->start) so is_abandoned / reclaim read the
    canonical keys regardless of which shape wrote the file."""
    owner_path = lock_dir / OWNER_FILE_NAME
    if not owner_path.is_file():
        return None
    try:
        text = owner_path.read_text(encoding="utf-8")
    except OSError:
        return None
    raw: dict[str, str] = {}
    for line in text.splitlines():
        parsed = _split_owner_line(line)
        if parsed is None:
            continue
        key, value = parsed
        if key:
            raw[key] = value
    if not raw:
        return None
    data = dict(raw)
    for alias, canonical in _OWNER_KEY_ALIASES.items():
        if alias in raw and canonical not in raw:
            data[canonical] = raw[alias]
    return data or None


def write_owner(lock_dir: Path, owner: dict) -> None:
    lines = [f"{k}: {owner[k]}" for k in OWNER_FIELDS if k in owner]
    (lock_dir / OWNER_FILE_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_owner(lease_minutes: int, owner_pid: int | None = None) -> dict:
    """Build an owner record. `owner_pid` is the DURABLE pid of the run that
    holds the lock (the long-lived agent), supplied by the caller via
    --owner-pid. run_lock.py itself is a short-lived CLI subprocess, so its own
    os.getpid() dies moments after acquire and must NOT be trusted for reclaim —
    we mark `pid_trusted` only when a caller-supplied owner pid is recorded."""
    start = _utcnow()
    proc_pid = os.getpid()
    trusted = owner_pid is not None
    pid = owner_pid if trusted else proc_pid
    host = socket.gethostname()
    start_iso = _iso(start)
    owner = {
        # token stays unique per acquisition regardless of the recorded pid.
        "token": make_token(proc_pid, host, start_iso),
        "pid": str(pid),
        "host": host,
        "cwd": os.getcwd(),
        "start": start_iso,
        "lease_until": _iso(start + timedelta(minutes=lease_minutes)),
    }
    if trusted:
        owner["pid_trusted"] = "true"
    return owner


def is_abandoned(owner: dict | None) -> bool:
    """Whether a lock may be reclaimed.

    A TRUSTED same-host owner pid (recorded via --owner-pid) is ground truth in
    BOTH directions: alive -> the run is genuinely working, never abandoned even
    past its lease; dead -> abandoned immediately, no need to wait out the lease.

    Otherwise the LEASE is authoritative: run_lock.py runs as a transient CLI
    subprocess, so a pid it records for itself is dead within milliseconds of
    acquire and means nothing — for an untrusted (or different-host) owner we
    cannot verify liveness, so a lock is abandoned only once its lease expires.
    A dead UNTRUSTED pid on an unexpired lease is NOT abandoned (that mistaken
    shortcut would reclaim locks held by live runs)."""
    if owner is None:
        return True
    if _owner_pid_trusted(owner) and _owner_same_host(owner):
        return not _owner_pid_alive(owner)
    return _owner_lease_expired(owner)


def _owner_pid_trusted(owner: dict) -> bool:
    return str(owner.get("pid_trusted", "")).strip().lower() == "true"


def _owner_same_host(owner: dict) -> bool:
    return owner.get("host") == socket.gethostname()


def _owner_pid_alive(owner: dict) -> bool:
    try:
        pid = int(owner.get("pid", ""))
    except ValueError:
        return False
    return is_pid_alive(pid)


def _owner_lease_expired(owner: dict) -> bool:
    lease_raw = owner.get("lease_until")
    if not lease_raw:
        return True
    try:
        return _utcnow() >= _parse_iso(lease_raw)
    except ValueError:
        return True


def _acquire_single(lock_dir: Path, lease_minutes: int,
                     owner_pid: int | None = None,
                     token: str | None = None) -> dict | None:
    """Try to mkdir + write owner. Returns the owner dict on success, else None
    (lock already existed — caller decides DEFER vs. something else)."""
    try:
        os.mkdir(lock_dir)
    except FileExistsError:
        return None
    owner = build_owner(lease_minutes, owner_pid=owner_pid)
    if token is not None:
        owner["token"] = token
    write_owner(lock_dir, owner)
    return owner


def _defer_line(owner: dict | None) -> str:
    if owner is None:
        return "DEFER lock held by <unknown> until <unknown>"
    token = owner.get("token", "<unknown>")
    lease_until = owner.get("lease_until", "<unknown>")
    return f"DEFER lock held by {token} until {lease_until}"


def _workspace_lock_dir(locks_root: Path, workspace: str) -> Path:
    slug = _slugify(workspace)
    return locks_root / WORKSPACE_LOCKS_SUBDIR / f"{slug}.lock"


def _slugify(s: str) -> str:
    """Local mirror of naming.slugify — avoids a sys.path-order dependency
    when this script is invoked directly (e.g. `python3 scripts/run_lock.py`)
    from an arbitrary working directory."""
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    from naming import slugify

    return slugify(s)


def _job_lock_dir(job_dir: Path) -> Path:
    return job_dir / LOCK_DIR_NAME


def cmd_reserve(args: argparse.Namespace) -> int:
    """Share scarce review capacity across projects on this host."""
    root = Path(args.locks_root).expanduser() / ".review-slots"
    root.mkdir(parents=True, exist_ok=True)
    # Serialize slot selection and expired lease replacement across reservers.
    import fcntl
    with (root / ".guard").open("a+") as guard:
        fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
        for n in range(args.slots):
            slot = root / str(n)
            slot.mkdir(exist_ok=True)
            lock = _job_lock_dir(slot)
            if lock.is_dir() and is_abandoned(parse_owner(lock)):
                _rmdir_lock(lock)
            owner = _acquire_single(lock, DEFAULT_LEASE_MINUTES)
            if owner:
                print(json.dumps({"slot": str(slot), "token": owner["token"],
                                  "lease_until": owner["lease_until"]}))
                return 0
    print("DEFER no review capacity")
    return EXIT_DEFER


def cmd_acquire(args: argparse.Namespace) -> int:
    job_dir = Path(args.job_dir)
    job_lock = _job_lock_dir(job_dir)
    owner_pid = getattr(args, "owner_pid", None)
    job_owner = _acquire_single(job_lock, args.lease_minutes, owner_pid=owner_pid)
    if job_owner is None:
        existing = parse_owner(job_lock)
        print(_defer_line(existing))
        return EXIT_DEFER

    locks_root = Path(args.locks_root).expanduser()
    acquired_workspaces: list[Path] = []
    reclaimed_notes: list[tuple[str, str]] = []
    for workspace in args.workspace or []:
        ws_lock = _workspace_lock_dir(locks_root, workspace)
        ws_lock.parent.mkdir(parents=True, exist_ok=True)
        ws_owner = _acquire_single(ws_lock, args.lease_minutes, owner_pid=owner_pid,
                                   token=job_owner["token"])
        if ws_owner is None:
            # Contended: transparently reclaim ONLY if the holder is provably
            # abandoned (dead pid AND expired lease), with read-back confirm.
            # A live or unexpired-lease workspace lock still DEFERS. This stops
            # a crashed run's leaked workspace lock from blocking every future
            # run on that checkout until its lease naturally expires.
            existing = parse_owner(ws_lock)
            if is_abandoned(existing):
                ws_owner = _reclaim_lock_dir(ws_lock, args.lease_minutes,
                                             owner_pid=owner_pid,
                                             token=job_owner["token"])
                if ws_owner is not None:
                    reclaimed_notes.append(
                        (workspace,
                         existing.get("token", "<unknown>") if existing else "<unknown>"))
            if ws_owner is None:
                _rollback_acquire(job_lock, job_owner["token"], acquired_workspaces)
                existing = parse_owner(ws_lock)
                print(f"DEFER workspace contended: {workspace} "
                      f"held by {existing.get('token') if existing else '<unknown>'} "
                      f"until {existing.get('lease_until') if existing else '<unknown>'}")
                return EXIT_DEFER
        acquired_workspaces.append(ws_lock)

    print(f"ACQUIRED token={job_owner['token']} lease_until={job_owner['lease_until']}")
    for workspace, old_token in reclaimed_notes:
        print(f"RECLAIMED-WORKSPACE {workspace} old={old_token}")
    return 0


def _rollback_acquire(job_lock: Path, token: str, workspace_locks: list[Path]) -> None:
    for ws_lock in reversed(workspace_locks):
        _release_if_token_matches(ws_lock, token)
    _release_if_token_matches(job_lock, token)


def _release_if_token_matches(lock_dir: Path, token: str) -> bool:
    owner = parse_owner(lock_dir)
    if owner is None or owner.get("token") != token:
        return False
    _rmdir_lock(lock_dir)
    return True


def _rmdir_lock(lock_dir: Path) -> None:
    owner_file = lock_dir / OWNER_FILE_NAME
    if owner_file.exists():
        owner_file.unlink()
    lock_dir.rmdir()


def _reclaim_lock_dir(lock_dir: Path, lease_minutes: int,
                      owner_pid: int | None = None,
                      token: str | None = None) -> dict | None:
    """Remove a lock dir and atomically re-acquire it, reading back to confirm
    we hold OUR token. Returns the new owner on success, else None (a racing run
    beat us to it). Callers MUST have already confirmed is_abandoned(owner) — this
    is the shared reclaim core for both the job lock and abandoned workspace locks,
    preserving the lease/trusted-pid abandonment + read-back-confirm invariant."""
    _rmdir_lock(lock_dir)
    new_owner = _acquire_single(lock_dir, lease_minutes, owner_pid=owner_pid,
                                token=token)
    if new_owner is None:
        return None
    confirm = parse_owner(lock_dir)
    if confirm is None or confirm.get("token") != new_owner["token"]:
        return None
    return new_owner


def cmd_release(args: argparse.Namespace) -> int:
    job_dir = Path(args.job_dir)
    job_lock = _job_lock_dir(job_dir)
    locks_root = Path(args.locks_root).expanduser()

    for workspace in reversed(args.workspace or []):
        ws_lock = _workspace_lock_dir(locks_root, workspace)
        _release_if_token_matches(ws_lock, args.token)

    owner = parse_owner(job_lock)
    if owner is None or owner.get("token") != args.token:
        print("REFUSED wrong token")
        return EXIT_DEFER
    _rmdir_lock(job_lock)
    print("RELEASED")
    return 0


def cmd_reclaim(args: argparse.Namespace) -> int:
    job_dir = Path(args.job_dir)
    job_lock = _job_lock_dir(job_dir)

    if not job_lock.is_dir():
        print("DEFER nothing to reclaim (no lock present)")
        return EXIT_DEFER
    owner = parse_owner(job_lock)
    if not is_abandoned(owner):
        print(_defer_line(owner))
        return EXIT_DEFER

    owner_pid = getattr(args, "owner_pid", None)
    old_token = owner.get("token", "<unknown>") if owner else "<unknown>"
    new_owner = _reclaim_lock_dir(job_lock, DEFAULT_LEASE_MINUTES, owner_pid=owner_pid)
    if new_owner is None:
        # Another run beat us to it during the reclaim window.
        print(_defer_line(parse_owner(job_lock)))
        return EXIT_DEFER

    print(f"RECLAIMED old_token={old_token} new_token={new_owner['token']}")

    # Optionally take over abandoned workspace locks this run needs, so a run
    # reclaiming a crashed predecessor also inherits its (abandoned) workspace
    # holds instead of tripping over them on the next acquire.
    locks_root = Path(args.locks_root).expanduser()
    for workspace in getattr(args, "workspace", None) or []:
        ws_lock = _workspace_lock_dir(locks_root, workspace)
        if not ws_lock.is_dir():
            continue
        ws_owner = parse_owner(ws_lock)
        if not is_abandoned(ws_owner):
            print(f"DEFER-WORKSPACE {workspace} still held by "
                  f"{ws_owner.get('token') if ws_owner else '<unknown>'}")
            continue
        reclaimed = _reclaim_lock_dir(ws_lock, DEFAULT_LEASE_MINUTES,
                                      owner_pid=owner_pid, token=new_owner["token"])
        if reclaimed is None:
            print(f"DEFER-WORKSPACE {workspace} lost reclaim race")
        else:
            print(f"RECLAIMED-WORKSPACE {workspace} "
                  f"old={ws_owner.get('token', '<unknown>') if ws_owner else '<unknown>'}")
    return 0


def _workspace_locks_root(locks_root: Path) -> Path:
    return locks_root / WORKSPACE_LOCKS_SUBDIR


def cmd_reap(args: argparse.Namespace) -> int:
    """Remove every provably-abandoned (dead pid AND expired lease) workspace
    lock under <locks-root>/.workspace-locks/. A live or unexpired-lease lock is
    never touched. Prints one line per reaped lock; exit 0 always (a cleanup,
    not a gate). This is the operational cleanup for leaked workspace locks —
    reclaim takes over and HOLDS a lock, reap just removes abandoned ones."""
    ws_root = _workspace_locks_root(Path(args.locks_root).expanduser())
    if not ws_root.is_dir():
        print("REAP nothing (no .workspace-locks dir)")
        return 0
    reaped = 0
    try:
        entries = sorted(ws_root.iterdir())
    except OSError as exc:
        print(f"REAP error: {exc}")
        return 0
    for lock_dir in entries:
        if not lock_dir.is_dir() or not lock_dir.name.endswith(".lock"):
            continue
        owner = parse_owner(lock_dir)
        if not is_abandoned(owner):
            continue
        try:
            _rmdir_lock(lock_dir)
        except OSError as exc:
            print(f"SKIP {lock_dir.name}: {exc}")
            continue
        token = owner.get("token", "<unknown>") if owner else "<unknown>"
        pid = owner.get("pid", "<unknown>") if owner else "<unknown>"
        print(f"REAPED {lock_dir.name} old_token={token} pid={pid}")
        reaped += 1
    if reaped == 0:
        print("REAP nothing (no abandoned workspace locks)")
    else:
        print(f"REAP done: {reaped} abandoned workspace lock(s) removed")
    return 0


def cmd_extend(args: argparse.Namespace) -> int:
    job_dir = Path(args.job_dir)
    job_lock = _job_lock_dir(job_dir)
    owner = parse_owner(job_lock)
    if owner is None:
        print("DEFER nothing to extend (no lock present)")
        return EXIT_DEFER
    if args.token is not None and owner.get("token") != args.token:
        print("REFUSED wrong token")
        return EXIT_DEFER

    new_lease = _iso(_utcnow() + timedelta(minutes=args.minutes))
    owner["lease_until"] = new_lease
    write_owner(job_lock, owner)
    print(f"EXTENDED lease_until={new_lease}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    job_dir = Path(args.job_dir)
    job_lock = _job_lock_dir(job_dir)
    owner = parse_owner(job_lock)
    held = job_lock.is_dir()
    result = {
        "held": held,
        "owner": owner,
        "abandoned": is_abandoned(owner) if held else None,
    }
    print(json.dumps(result))
    return 0


def _add_common_lock_args(p: argparse.ArgumentParser, *, with_lease: bool = False,
                           with_workspace: bool = False,
                           with_owner_pid: bool = False) -> None:
    p.add_argument("job_dir", help="job directory containing the lock")
    p.add_argument("--locks-root", default="~/.codex/automations",
                    help="root for workspace locks (default: ~/.codex/automations; "
                         "override for tests)")
    if with_lease:
        p.add_argument("--lease-minutes", type=int, default=DEFAULT_LEASE_MINUTES,
                        help=f"lease length in minutes (default: {DEFAULT_LEASE_MINUTES})")
    if with_workspace:
        p.add_argument("--workspace", action="append", default=None,
                        help="workspace path to also lock (repeatable, in order)")
    if with_owner_pid:
        p.add_argument("--owner-pid", type=int, default=None,
                        help="pid of the DURABLE owning run (e.g. $$ from the "
                             "managed block); recorded as a trusted pid so a "
                             "crashed run can be reclaimed before its lease "
                             "expires. Omit and the lease alone governs reclaim.")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description="Deterministic concurrency-lock helper (mkdir-based, atomic).")
    sub = ap.add_subparsers(dest="command", required=True)

    reserve = sub.add_parser("reserve", help="reserve one fleet review slot, release via release SLOT --token TOKEN")
    reserve.add_argument("--locks-root", default="~/.codex/automations")
    reserve.add_argument("--slots", type=int, required=True, choices=range(1, 65), metavar="N")
    reserve.set_defaults(func=cmd_reserve)

    a = sub.add_parser("acquire", help="acquire the job lock (+ optional workspace locks)")
    _add_common_lock_args(a, with_lease=True, with_workspace=True, with_owner_pid=True)
    a.set_defaults(func=cmd_acquire)

    s = sub.add_parser("status", help="print lock status as JSON")
    _add_common_lock_args(s)
    s.set_defaults(func=cmd_status)

    r = sub.add_parser("release", help="release the job lock (+ optional workspace locks)")
    _add_common_lock_args(r, with_workspace=True)
    r.add_argument("--token", required=True, help="owner token; must match to release")
    r.set_defaults(func=cmd_release)

    rc = sub.add_parser("reclaim",
                         help="reclaim a provably-abandoned job lock (+ optional "
                              "abandoned workspace locks)")
    _add_common_lock_args(rc, with_workspace=True, with_owner_pid=True)
    rc.set_defaults(func=cmd_reclaim)

    rp = sub.add_parser("reap",
                         help="remove abandoned (dead-pid + expired-lease) "
                              "workspace locks under --locks-root")
    rp.add_argument("--locks-root", default="~/.codex/automations",
                     help="root whose .workspace-locks/ is swept "
                          "(default: ~/.codex/automations)")
    rp.set_defaults(func=cmd_reap)

    e = sub.add_parser("extend", help="extend the lease on a held job lock")
    _add_common_lock_args(e)
    e.add_argument("--minutes", type=int, required=True, help="new lease length in minutes")
    e.add_argument("--token", default=None, help="owner token; must match if given")
    e.set_defaults(func=cmd_extend)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except (OSError, ValueError) as exc:
        print(f"DEFER error: {exc}")
        return EXIT_DEFER


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main(sys.argv[1:]))
