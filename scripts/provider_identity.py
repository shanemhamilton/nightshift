"""Pin a provider CLI's authenticated account to an expected email address.

Callers pass the provider's already-read account/status object. This module
never reads credential files, initiates login, or makes provider requests.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping


_SUPPORTED_EMAIL_HOSTS = frozenset(("claude", "codex", "agl"))
_AGL_SIGNED_IN = re.compile(
    r"Signed in as ([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+) \(Google OAuth\)\."
)


def agl_account(text: str) -> dict[str, str] | None:
    """Parse AGL's exact signed-in status line, returning no account on mismatch."""
    if not isinstance(text, str):
        return None
    match = _AGL_SIGNED_IN.fullmatch(text.rstrip("\r\n"))
    return {"email": match.group(1)} if match else None


def verify(host: str, account_dict: Mapping | None, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """Verify a configured provider email pin.

    Returns ``(True, reason)`` when no pin is configured. When a pin exists,
    Claude and Codex require an exact case-insensitive match against the
    provider account object's top-level ``email`` field. For AGL, callers may
    pass the result of :func:`agl_account` on the ``login --status`` output.
    """
    host_key = str(host).strip().upper()
    source = os.environ if env is None else env
    pin = source.get(f"NIGHTSHIFT_EXPECT_{host_key}_EMAIL")
    if pin is None or not pin.strip():
        return True, "no expected account email configured"

    expected = pin.strip().casefold()
    host_key = host_key.lower()
    if host_key not in _SUPPORTED_EMAIL_HOSTS:
        return False, f"identity verification is unsupported for provider {host_key!r}"

    actual = account_dict.get("email") if isinstance(account_dict, Mapping) else None
    if not isinstance(actual, str) or not actual.strip():
        if host_key == "agl":
            return False, "AGL login status did not contain the expected signed-in identity line"
        return False, f"{host_key} account response did not include an email identity"
    if actual.strip().casefold() != expected:
        return False, f"{host_key} authenticated email does not match configured pin"
    return True, f"{host_key} authenticated email matches configured pin"
