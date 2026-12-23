"""Read the included Codex allowance through the local Codex app server."""

from __future__ import annotations

import json
import os
import select
import subprocess
import time

import provider_identity

_TIMEOUT_SECONDS = 8
_MAX_LINE_BYTES = 1024 * 1024


def _responses(fd: int, deadline: float):
    """Yield complete JSONL messages without blocking on a partial line."""
    buffered = b""
    while (remaining := deadline - time.monotonic()) > 0:
        if not select.select([fd], [], [], remaining)[0]:
            return
        chunk = os.read(fd, 65536)
        if not chunk:
            return
        buffered += chunk
        while b"\n" in buffered:
            line, buffered = buffered.split(b"\n", 1)
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(message, dict):
                yield message
        if len(buffered) > _MAX_LINE_BYTES:
            return


def _allowance(result: dict, reserve=0) -> tuple[float | None, float | None]:
    by_limit = result.get("rateLimitsByLimitId")
    snapshot = result.get("rateLimits")
    accepted_ids = (None, "codex")
    if isinstance(by_limit, dict) and by_limit:
        if "codex" in by_limit:
            snapshot = by_limit["codex"]
        else:
            # An unlabelled legacy bucket is ambiguous when other buckets are named.
            accepted_ids = ("codex",)

    blocked = result.get("ordinaryUsageAllowed") is False
    if not isinstance(snapshot, dict) or snapshot.get("limitId") not in accepted_ids:
        return (0.0, None) if blocked else (None, None)
    blocked |= bool(snapshot.get("rateLimitReachedType")) or snapshot.get("spendControlReached") is True

    remaining = []
    exhausted_resets = []
    for slot in ("primary", "secondary"):
        window = snapshot.get(slot)
        if not isinstance(window, dict):
            continue
        used = window.get("usedPercent")
        if type(used) is not int or used < 0:
            continue
        remaining.append(max(0, 100 - used) / 100)
        if used >= 100 - reserve * 100:
            reset = window.get("resetsAt")
            if type(reset) is int and 0 < reset < 2**63:
                exhausted_resets.append(float(reset))

    # An unknown reset cannot shorten a known pause. Re-probe after it ends.
    reset_at = max(exhausted_resets, default=None)
    return (0.0 if blocked else min(remaining, default=None), reset_at)


def probe(executable: str, env: dict, deadline: float = float("inf")) -> tuple[float | None, float | None]:
    """Return minimum remaining fraction and reset epoch, or unknown values.

    Raise ValueError unless the CLI confirms ChatGPT authentication. The account
    and quota responses can contain identifiers, so errors omit response data.
    """
    verified = False
    try:
        with subprocess.Popen(
            [executable, "app-server", "--listen", "stdio://"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                responses = _responses(process.stdout.fileno(), min(deadline, time.monotonic() + _TIMEOUT_SECONDS))

                def send(method, request_id=None, params=None):
                    message = {"method": method}
                    if request_id is not None:
                        message["id"] = request_id
                    if params is not None:
                        message["params"] = params
                    process.stdin.write(json.dumps(message).encode() + b"\n")
                    process.stdin.flush()

                def result(request_id):
                    for message in responses:
                        if message.get("id") == request_id and "method" not in message:
                            value = message.get("result")
                            return value if isinstance(value, dict) else None
                    return None

                send("initialize", 1, {"clientInfo": {"name": "nightshift", "version": "1.0"}})
                if result(1) is not None:
                    send("initialized")
                    send("account/read", 2, {"refreshToken": False})
                    account = (result(2) or {}).get("account")
                    if isinstance(account, dict) and account.get("type") == "chatgpt":
                        ok, reason = provider_identity.verify("codex", account, env)
                        if not ok:
                            raise ValueError(reason)
                        verified = True
                if verified:
                    send("account/rateLimits/read", 3)
                    reserve = .30 if env.get("NIGHTSHIFT_FOCUSED") == "1" else 0
                    return _allowance(result(3) or {}, reserve)
            finally:
                process.kill()
    except OSError:
        if verified:
            return None, None
    raise ValueError("Codex CLI did not confirm ChatGPT authentication")
