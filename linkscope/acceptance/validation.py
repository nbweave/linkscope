"""Dependency-free JSON Schema format checks used by acceptance tooling."""

from __future__ import annotations

from datetime import datetime

from jsonschema import FormatChecker


FORMAT_CHECKER = FormatChecker()


@FORMAT_CHECKER.checks("date-time")
def _timezone_aware_datetime(value: object) -> bool:
    if not isinstance(value, str):
        return True
    candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return False
    return "T" in value and parsed.tzinfo is not None


__all__ = ["FORMAT_CHECKER"]
