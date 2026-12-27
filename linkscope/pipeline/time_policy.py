"""Trusted Unix-expiry arithmetic; persisted clock validation belongs to callers."""

from __future__ import annotations

import math
import time
from typing import Any


def _finite_timestamp(value: Any, name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError(f"{name} must be a finite nonboolean Unix timestamp")
    try:
        parsed = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite Unix timestamp") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be a finite Unix timestamp")
    return parsed


def remaining_deadline(deadline_unix: float | None, *, now: float | None = None) -> float:
    """Return internal infinity for no expiry, or a nonnegative finite allowance.

    ``None`` is safe only after a caller has validated its versioned clock and
    run binding. The infinity is for timeout arithmetic, never persistence.
    """
    current = _finite_timestamp(time.time() if now is None else now, "now")
    if deadline_unix is None:
        return math.inf
    expiry = _finite_timestamp(deadline_unix, "deadline_unix")
    if expiry <= current:
        return 0.0
    remaining = expiry - current
    if not math.isfinite(remaining):
        raise ValueError("remaining deadline must be finite")
    return remaining


def deadline_expired(deadline_unix: float | None, *, now: float | None = None) -> bool:
    """Refuse malformed expiries; an explicitly absent trusted expiry never ends."""
    current = _finite_timestamp(time.time() if now is None else now, "now")
    if deadline_unix is None:
        return False
    return current >= _finite_timestamp(deadline_unix, "deadline_unix")
