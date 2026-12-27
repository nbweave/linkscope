"""Fresh local authority, fail-closed password input and minimal child environment."""

from __future__ import annotations

import getpass
import json
import os
import secrets
import sys
import time
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Callable

from linkscope.launch.inputs import LaunchError
from linkscope.launch.spec import fingerprint

# Windows environment lookup is case-insensitive; do not add duplicate SystemRoot.
# Never inherit unrelated API keys, PYTHONPATH, proxy credentials or shell hooks.
ENV_NAMES = (
    "PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "HOME", "USERPROFILE",
    "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "APPDATA", "LOCALAPPDATA",
)


def terminal_available() -> bool:
    return bool(sys.stdin and sys.stderr and sys.stdin.isatty() and sys.stderr.isatty())


def ask(prompt: str) -> str:
    if not terminal_available():
        raise LaunchError("A local interactive terminal is required; prepare nonsecret JSON and use the documented terminal command.")
    try:
        return input(prompt).strip()
    except EOFError:
        raise LaunchError("Input ended; nothing was authorized.") from None


@dataclass
class Permit:
    """Process-local, single-action authority. Never serialize or restore this object."""

    digest: str
    created: float
    used: bool = False

    def check_scope(self, scope: dict[str, Any]) -> None:
        if fingerprint(scope) != self.digest or not 0 <= time.monotonic() - self.created <= 300:
            raise LaunchError("Fresh authorization for this exact action is required.")

    def consume(self, scope: dict[str, Any]) -> None:
        if self.used:
            raise LaunchError("Fresh authorization for this exact action is required.")
        self.check_scope(scope)
        self.used = True


def authorize(scope: dict[str, Any]) -> Permit:
    nonce = secrets.token_hex(4)
    print(json.dumps(scope, ensure_ascii=False, indent=2))
    answer = ask("Review subjects, market, fit, modes and ceilings above. Type AUTHORIZE " + nonce + ": ")
    if answer != "AUTHORIZE " + nonce:
        raise LaunchError("Action not authorized; no provider request was made.")
    return Permit(fingerprint(scope), time.monotonic())


def hidden_key() -> str:
    if not terminal_available():
        raise LaunchError("Secure local terminal input is unavailable. Never put the key in chat or command arguments.")
    try:
        with warnings.catch_warnings():
            # getpass warns BEFORE its echoed fallback reads. Never allow that fallback.
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("Ahrefs API key (hidden; this process only): ")
    except (getpass.GetPassWarning, EOFError, OSError):
        raise LaunchError("Hidden credential input failed; no echoed fallback is permitted.") from None
    except Exception:
        raise LaunchError("Hidden credential input failed; details withheld.") from None
    if not isinstance(key, str) or not key or len(key) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in key):
        raise LaunchError("Invalid credential input; value withheld.")
    return key


@contextmanager
def child_environment(
    *, live: bool = False, permit: Permit | None = None, scope: dict[str, Any] | None = None,
) -> Iterator[tuple[dict[str, str], Callable[[str], str]]]:
    env = {name: os.environ[name] for name in ENV_NAMES if name in os.environ}
    key = ""
    try:
        if live:
            if permit is None or scope is None:
                raise LaunchError("Live credential access requires fresh exact authorization.")
            permit.consume(scope)
            # Read an existing environment key only AFTER authorization. Parent is unchanged.
            key = os.environ.get("AHREFS_API_KEY", "") or hidden_key()
            if len(key) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in key):
                raise LaunchError("Invalid credential input; value withheld.")
            # A human can spend minutes at getpass. That must not revive stale authority.
            permit.check_scope(scope)
            env["AHREFS_API_KEY"] = key
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONNOUSERSITE"] = "1"

        def redact(value: str) -> str:
            if key:
                value = value.replace(key, "[REDACTED]")
                value = value.replace(json.dumps(key)[1:-1], "[REDACTED]")
            return value

        yield env, redact
    finally:
        env.clear()
        key = ""
        # Reference cleanup is not a promise of Python/OS memory erasure.
