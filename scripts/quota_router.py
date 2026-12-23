#!/usr/bin/env python3
"""Dispatch one bounded NightShift packet through approved local subscriptions."""
from __future__ import annotations

import argparse
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import codex_quota
import claude_usage
import provider_identity

# AGL has separate Gemini and third-party buckets. Never substitute Gemini for
# a lead or independent reviewer. One AGL CLI can have both agl and agy names.
MODELS = {
    "coordinator": ("gpt-6.3-astra", "claude-opus-5-5", "claude-opus-5-5-high"),
    "worker": ("gpt-6.2-sol", "claude-sonnet-5-5", "claude-sonnet-5-5-medium"),
    "routine": ("gpt-6-luna", "claude-haiku-5-5", "gemini-4-neon-medium"),
}
MODELS["review"] = MODELS["coordinator"]
HOSTS = ("codex", "claude", "agl")
LIMIT = re.compile(r"usage_limit_reached|rate_limit_error|quota_exceeded|resource_exhausted|"
                   r"usage limit (?:has been )?(?:reached|exceeded)|hit your (?:\w+ )?limit|"
                   r"(?:weekly|daily|session|rate|quota|5.hour) limit reached|"
                   r"quota (?:exhausted|exceeded)", re.I)
FOCUSED_RESERVE = 0.30
UNKNOWN_SECONDS = 600


def focused_enabled(env=None):
    """Focused dispatch mode is opt-in and inherited by nested router calls."""
    return (os.environ if env is None else env).get("NIGHTSHIFT_FOCUSED") == "1"


def environment():
    env = os.environ.copy()
    for key in list(env):
        if key.endswith(("_API_KEY", "_AUTH_TOKEN")) or key in {
            "CLAUDECODE", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL",
            "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
            "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GENAI_USE_VERTEXAI",
        }:
            del env[key]
    return env


def inspect_host(host, model, env, deadline=float("inf")):
    exe = shutil.which(host, path=env.get("PATH"))
    if host == "agl" and not exe:
        exe = shutil.which("agy", path=env.get("PATH"))
    if not exe:
        raise ValueError("missing CLI")

    def query(*args):
        timeout = min(8, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("probe deadline")
        return subprocess.run([exe, *args], env=env, stdin=subprocess.DEVNULL, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=timeout, check=True).stdout

    def check_identity(info):
        ok, reason = provider_identity.verify(host, info, env)
        if not ok:
            raise ValueError(reason)

    if host == "codex":
        return exe, *codex_quota.probe(exe, env, deadline)
    if host == "claude":
        info = json.loads(query("auth", "status"))
        if (info.get("loggedIn") is not True or info.get("authMethod") != "claude.ai"
                or info.get("apiProvider") != "firstParty" or not info.get("subscriptionType")):
            raise ValueError("unverified subscription")
        check_identity(info)
        if not focused_enabled(env):
            return exe, None, None
        try:
            raw = query("-p", "--no-session-persistence", "--tools", "", "--output-format", "json", "/usage")
            rows = claude_usage.windows(raw, model, time.time())
        except (ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
            rows = {}
        return (exe, *claude_usage.allowance(rows, FOCUSED_RESERVE), rows)
    if env.get("NIGHTSHIFT_EXPECT_AGL_EMAIL"):
        check_identity(provider_identity.agl_account(query("login", "--status")))
    if model not in {line.split()[0] for line in query("models").splitlines() if line.strip()}:
        raise ValueError("missing model")
    usage = json.loads(query("usage", "--json"))
    if usage["status"] != "SUCCESS":
        raise ValueError("usage unavailable")
    group = "Gemini Models" if model.startswith("gemini") else "Claude and GPT models"
    buckets = [b for g in usage["command"]["data"]["groups"] if g["name"] == group
               for b in g["buckets"]]
    if not buckets or not all(0 <= b["remaining_fraction"] <= 1 for b in buckets):
        raise ValueError("missing quota")
    resets = [datetime.fromisoformat(b["reset_time"]).timestamp() for b in buckets
              if b["remaining_fraction"] <= (FOCUSED_RESERVE if focused_enabled(env) else 0) and b.get("reset_time")]
    return exe, min(b["remaining_fraction"] for b in buckets), max(resets, default=None)


def cooldown(state, host, bucket):
    buckets = {bucket, host} if host == "claude" else {bucket}
    paths = (state / (name + ".until") for name in buckets)
    return max((float(p.read_text()) for p in paths if p.exists()), default=0)


def routes(role, providers, state, env, deadline=float("inf"), reserve=0.05):
    for host in providers:
        if time.monotonic() >= deadline:
            return
        model = MODELS[role][HOSTS.index(host)]
        bucket = ("agl-gemini" if model.startswith("gemini") else host)
        if host == "claude" and focused_enabled(env):
            bucket = model
        row = dict(host=host, model=model, bucket=bucket)
        try:
            until = cooldown(state, host, bucket)
            if until > time.time():
                yield dict(row, status="cooldown", reset=until)
                continue
            exe, remaining, reset, *details = inspect_host(host, model, env, deadline)
            if details:
                row["windows"] = details[0]
            status = ("unknown" if remaining is None else "reserve" if remaining <= reserve
                      else "low" if remaining <= .15 else "ready")
            unknown = state / (host + ".unknown-until")
            if focused_enabled(env) and remaining is None and unknown.exists():
                until = float(unknown.read_text())
                if until > time.time():
                    row.update(status="cooldown", reason="unmeasured time budget", reset=until)
                    yield row
                    continue
            low_marker = state / (bucket + ".low")
            warnings = [low_marker]
            if host == "claude":
                warnings.append(state / "claude.low")
            if remaining is None and any(p.exists() and float(p.read_text()) > time.time() for p in warnings):
                status = "reserve" if focused_enabled(env) else "low"
            row.update(status=status, executable=exe, remaining=remaining, reset=reset)
        except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError) as exc:
            reason = type(exc).__name__
            if type(exc) is ValueError and str(exc).startswith((
                    "missing ", "unverified ", "AGL login status", "quota unavailable",
                    "usage unavailable", "Codex CLI", f"{host} authenticated", f"{host} account")):
                reason = str(exc)
            row.update(status="unavailable", reason=reason)
        yield row


def command(route, role, repo):
    exe, model = route["executable"], route["model"]
    effort = "high" if role in ("coordinator", "review") else "medium"
    if route["host"] == "codex":
        return [exe, "exec", "--ephemeral", "--json", "-C", str(repo), "-m", model,
                "-c", 'model_provider="openai"',
                "-c", "model_reasoning_effort=" + json.dumps(effort), "-"]
    if route["host"] == "claude":
        return [exe, "-p", "--model", model, "--effort", effort, "--permission-prompts", "none",
                "--no-session-persistence", "--verbose", "--output-format", "stream-json"]
    return [exe, "--sandbox", "--add-dir", str(repo), "--model", model, "--effort", effort,
            "--mode", "plan" if role == "review" else "accept-edits", "--output-format", "json"]


def claude_result(output, limits=None):
    result, info, acted = {}, {}, False
    for line in output.splitlines():
        event = json.loads(line)
        kind = event.get("type")
        if kind == "rate_limit_event":
            info = event.get("rate_limit_info", {})
            if limits is not None:
                limits.append(info)
        elif kind == "result" or (kind is None and "is_error" in event):
            result = event
        elif kind in ("assistant", "user"):
            acted |= any(isinstance(block, dict) and block.get("type") in ("tool_use", "tool_result")
                         for block in event.get("message", {}).get("content", []))
    return result, info, acted


def claude_scope(info, model):
    """Shared warnings follow every model. Named tier warnings stay scoped."""
    def applies(name):
        tier = re.search(r"sonnet|opus|haiku|fable", str(name), re.I)
        return not tier or tier[0].lower() in model.lower()

    result = dict(info) if applies(info.get("rateLimitType")) else {}
    result["isUsingOverage"] = info.get("isUsingOverage")
    result["unifiedWindows"] = {k: v for k, v in info.get("unifiedWindows", {}).items() if applies(k)}
    return result


def claude_pause(info, threshold=.95):
    """Observe all reported subscription windows, never the overage allowance."""
    now = time.time()
    windows = [info, *info.get("unifiedWindows", {}).values()]
    pauses = [w.get("resetsAt") or now + 900 for w in windows
              if w.get("status") == "rejected" or (w.get("utilization") or 0) >= threshold]
    if info.get("isUsingOverage"):
        pauses.append(now + 86400)
    return max(pauses, default=0)


def claim_unknown_time(state, host, now):
    """Only unmeasured fallback gets a single ten-minute slot per rolling hour."""
    path = state / (host + ".unknown-until")
    with (state / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists() and float(path.read_text()) > now:
            return False
        with tempfile.NamedTemporaryFile(mode="w", dir=state, delete=False) as tmp:
            tmp.write(str(now + 3600))
        os.replace(tmp.name, path)
        return True


def classify(host, code, output):
    """Only provider errors can open a circuit. Never match task text or tool logs."""
    if host == "codex":
        answer, error, started = "", "", False
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                started = True
                continue
            kind = event.get("type")
            if kind in ("item.started", "item.completed", "item.updated"):
                started = True
                if event["item"]["type"] == "agent_message":
                    answer = event["item"]["text"]
            if kind == "turn.failed":
                error = event["error"]["message"]
            if kind == "error":
                error = event.get("message", "")
        if not code and answer:
            return "ok", answer
    elif host == "claude":
        result, info, acted = claude_result(output)
        if not code and result.get("is_error") is False and result.get("subtype") == "success":
            return "ok", result["result"]
        if (result.get("api_error_type") != "rate_limit_error"
                and result.get("api_error_status") != 429 and info.get("status") != "rejected"):
            return "failed", ""
        started = acted or result.get("num_turns", 2) > 1 or bool(result.get("modelUsage"))
        error = "rate_limit_error"
    else:
        result = json.loads(output)
        if not code and result.get("status") == "SUCCESS":
            return "ok", result["response"]
        error = str(result.get("error", ""))
        started = result.get("num_turns") != 0
    if LIMIT.search(error):
        return ("interrupted" if started else "limited"), ""
    return "failed", ""


def execute(route, role, repo, packet, env, seconds):
    cmd = command(route, role, repo)
    if route["host"] == "agl":
        # This CLI requires --print to take an argument. Never expose the
        # actual work packet on the process command line.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "packet.txt"
            path.write_text(packet)
            cmd.extend(["--add-dir", folder, "--print", f"Read and execute the task packet at {path}."])
            return invoke(cmd, route, repo, "", env, seconds)
    return invoke(cmd, route, repo, packet, env, seconds)


def invoke(cmd, route, repo, packet, env, seconds):
    proc = subprocess.Popen(cmd, cwd=repo, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        out, _ = proc.communicate(packet.encode(), timeout=seconds)
    except subprocess.TimeoutExpired:
        for sig, grace in [(signal.SIGINT, 15), (signal.SIGTERM, 5)]:
            try:
                os.killpg(proc.pid, sig)
                proc.wait(timeout=grace)
                break
            except ProcessLookupError:
                break
            except subprocess.TimeoutExpired:
                continue
        # The CLI can exit before its descendants. A surviving child may still
        # own the stdout pipe or have redirected it and continued editing.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        proc.stdout.close()
        if not proc.stdin.closed:
            proc.stdin.close()
        return "timeout", ""
    output = out.decode(errors="replace")
    if route["host"] == "claude":
        limits = []
        claude_result(output, limits)
        threshold = 1 - FOCUSED_RESERVE if focused_enabled(env) else .95
        route["pause"] = route["low"] = route["shared_pause"] = 0
        for info in limits:
            shared = claude_scope(info, "")
            relevant = claude_scope(info, route.get("model", ""))
            route["shared_pause"] = max(route["shared_pause"], claude_pause(shared, threshold))
            route["pause"] = max(route["pause"], claude_pause(relevant, threshold))
            route["low"] = max(route["low"], claude_pause(relevant, .85))
    return classify(route["host"], proc.returncode, output)


def remember(state, name, until):
    """Concurrent workers must not shorten an existing pause."""
    if until <= time.time():
        return
    path = state / name
    with (state / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists() and float(path.read_text()) >= until:
            return
        with tempfile.NamedTemporaryFile(mode="w", dir=state, delete=False) as tmp:
            tmp.write(str(until))
        os.replace(tmp.name, path)


def preferred(options, state, unknown_last=False):
    """Probe lazily so a healthy primary doesn't pay for other CLI startups."""
    low = []
    for route in options:
        if route["status"] == "reserve":
            reset = route["reset"] or 0
            if route["host"] == "claude" and route.get("windows"):
                shared = [w for key, w in route["windows"].items()
                          if key in ("session", "week") and w["remaining"] <= FOCUSED_RESERVE]
                if shared:
                    until = max(w["reset"] or time.time() + 900 for w in shared)
                    remember(state, "claude.until", until)
            remember(state, route["bucket"] + ".until", reset if reset > time.time() else time.time() + 900)
        elif route["status"] == "low":
            low.append(route)
        elif route["status"] == "unknown" and unknown_last:
            low.append(route)
        elif route["status"] in ("ready", "unknown"):
            yield route
    yield from low


def dispatch(repo, packet, role, seconds, state, providers=HOSTS, *, audit=None):
    """Return outcome, answer and non-sensitive routing evidence. Never replay uncertain work."""
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    deadline = time.monotonic() + seconds
    env = environment()
    focused = focused_enabled(env)
    reserve = FOCUSED_RESERVE if focused else .05
    history = []

    def observed():
        for row in routes(role, providers, state, env, deadline, reserve):
            if audit is not None:
                audit.append({k: v for k, v in row.items() if k != "executable"})
            yield row

    for route in preferred(observed(), state, unknown_last=focused):
        left = int(deadline - time.monotonic())
        if left < 1:
            return "timeout", "", history
        host = route["host"]
        # A worker may have exhausted this bucket while a prior route ran.
        if cooldown(state, host, route["bucket"]) > time.time():
            continue
        try:
            assignment = packet
            if focused and route.get("remaining") is None:
                if not claim_unknown_time(state, host, time.time()):
                    if audit is not None:
                        audit.append(dict(host=host, status="cooldown", reason="unmeasured time budget"))
                    continue
                left = min(UNKNOWN_SECONDS, left)
                assignment += (f"\nUsage unavailable. Shortened hard timeout {left}s from dispatch. "
                               "Checkpoint and release locks at least 90 seconds earlier. "
                               "This shorter deadline overrides any longer assignment.")
            result, answer = execute(route, role, repo, assignment, env, left)
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            result, answer = "failed", ""
        history.append(dict(host=host, model=route["model"], result=result))
        until = route.get("pause", 0)
        if result in ("limited", "interrupted") and until <= time.time():
            until = time.time() + 900
        if host == "claude":
            remember(state, "claude.until", route.get("shared_pause", 0))
        remember(state, route["bucket"] + ".until", until)
        remember(state, route["bucket"] + ".low", route.get("low", 0))
        if result != "limited":
            return result, answer, history
    return ("timeout" if time.monotonic() >= deadline else "deferred"), "", history


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "run"))
    parser.add_argument("--role", choices=MODELS, default="coordinator")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("--state", type=Path, default=Path.home()/".codex"/"nightshift"/"quota")
    parser.add_argument("--providers", default="codex,claude,agl")
    args = parser.parse_args()
    providers = list(dict.fromkeys(args.providers.split(",")))
    if not set(providers) <= set(HOSTS):
        parser.error("choose codex,claude,agl")
    if args.action == "status":
        env = environment()
        reserve = FOCUSED_RESERVE if focused_enabled(env) else .05
        print(json.dumps(list(routes(args.role, providers, args.state, env, reserve=reserve)), indent=2))
        return 0
    packet = sys.stdin.read().strip()
    if not packet or not args.repo.is_dir() or args.seconds < 5:
        parser.error("supply a work packet on stdin, a working directory and at least five seconds")
    result, answer, history = dispatch(args.repo.resolve(), packet, args.role, args.seconds,
                                      args.state, providers)
    print(json.dumps(dict(result=result, answer=answer, attempts=history), ensure_ascii=False))
    return 0 if result == "ok" else 75 if result == "deferred" else 1


if __name__ == "__main__":
    raise SystemExit(main())
