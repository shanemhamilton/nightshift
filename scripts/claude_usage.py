"""Subscription windows from Claude Code's local /usage command."""
from datetime import datetime, timedelta
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def reset_epoch(text, now):
    match = re.fullmatch(r"([A-Za-z]{3} \d{1,2}) at (\d{1,2}(?::\d\d)?[ap]m) \(([^()]+)\)", text, re.I)
    if not match:
        return None
    try:
        zone = ZoneInfo(match[3])
        local = datetime.fromtimestamp(now, zone)
        fmt = "%Y %b %d %I:%M%p" if ":" in match[2] else "%Y %b %d %I%p"
        for year in (local.year, local.year + 1):
            when = datetime.strptime(f"{year} {match[1]} {match[2]}", fmt).replace(tzinfo=zone)
            if local < when <= local + timedelta(days=8):
                return when.timestamp()
    except (ValueError, ZoneInfoNotFoundError):
        pass
    return None


def windows(raw, model, now):
    result = json.loads(raw)
    if (result.get("local_command") != "usage" or result.get("num_turns") != 0
            or result.get("is_error") is not False):
        raise ValueError("not a local usage response")
    rows = {}
    for line in result["result"].splitlines():
        m = re.fullmatch(r"Current (session|week(?: \([^)]+\))?): (\d+)% used.*?resets (.+)", line)
        if not m:
            continue
        label = m[1].lower()
        if "(" in label and label != "week (all models)" and not any(
                tier in label and tier in model for tier in ("haiku", "sonnet", "opus")):
            continue
        if int(m[2]) > 100:
            raise ValueError("invalid utilization")
        key = label if label != "week (all models)" else "week"
        rows[key] = {"remaining": (100 - int(m[2])) / 100, "reset": reset_epoch(m[3], now)}
    return rows


def allowance(rows, reserve):
    blocked = [r for r in rows.values() if r["remaining"] <= reserve]
    if blocked:
        return min(r["remaining"] for r in blocked), max((r["reset"] or 0 for r in blocked)) or None
    if not {"session", "week"} <= rows.keys():
        return None, None
    tightest = min(rows.values(), key=lambda r: r["remaining"])
    return tightest["remaining"], tightest["reset"]
