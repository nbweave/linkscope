# -*- coding: utf-8 -*-
"""Private durable invocation clock, separate from stage/report provenance.

Pipeline admission writes this under its outdir writer claim before source
construction or stage work. Fresh v2 invocations have no global expiry; legacy
v1 clocks keep their original finite expiry. Session phases share one token.
This unsigned local coordination record is not a seventh report upstream.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from linkscope.pipeline.deadline import GLOBAL_DEADLINE_SECONDS
from linkscope.pipeline.io import load_json, write_json_atomic

RUN_START_NAME = "run-start.json"
RUN_START_VERSION = "2.0.0"
_RUN_START_FIELDS = {
    "version", "invocation_id", "started_unix", "deadline_unix",
}


class RunStartError(ValueError):
    """A required invocation clock is absent or malformed."""


def _finite_time(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _valid_start(payload: Any) -> bool:
    if not isinstance(payload, dict) or set(payload) != _RUN_START_FIELDS:
        return False
    token = payload.get("invocation_id")
    version = payload.get("version")
    if not isinstance(version, str) or version not in {"1.0.0", RUN_START_VERSION} or not isinstance(token, str):
        return False
    if len(token) != 32 or any(char not in "0123456789abcdef" for char in token):
        return False
    start = payload.get("started_unix")
    end = payload.get("deadline_unix")
    if not _finite_time(start):
        return False
    if version == RUN_START_VERSION:
        return end is None
    return _finite_time(end) and end == start + GLOBAL_DEADLINE_SECONDS


def read_run_start(outdir: Path) -> dict[str, Any] | None:
    """Missing is distinct from corrupt; neither is a timestamp fallback."""
    try:
        payload = load_json(outdir / RUN_START_NAME)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RunStartError(f"{RUN_START_NAME} is unreadable") from exc
    if not _valid_start(payload):
        raise RunStartError(f"{RUN_START_NAME} is malformed")
    return payload


def write_run_start(outdir: Path, started_unix: float) -> dict[str, Any]:
    """Start an explicitly fresh invocation; callers own the writer claim."""
    if not _finite_time(started_unix):
        raise RunStartError("invocation start must be a finite Unix timestamp")
    payload = {
        "version": RUN_START_VERSION,
        "invocation_id": uuid4().hex,
        "started_unix": float(started_unix),
        "deadline_unix": None,
    }
    write_json_atomic(outdir / RUN_START_NAME, payload)
    return payload


def require_run_start(outdir: Path) -> dict[str, Any]:
    payload = read_run_start(outdir)
    if payload is None:
        raise RunStartError(
            "missing run-start.json; run a fresh pipeline or --rebuild-saved "
            "through plan before preparing/resuming narrative"
        )
    return payload


def run_start_matches(start: Mapping[str, Any], identity: Mapping[str, Any]) -> bool:
    """A handoff belongs to this invocation only if token AND clock agree."""
    if not isinstance(start, Mapping) or not _valid_start(dict(start)):
        return False
    if not isinstance(identity, Mapping) or not _finite_time(identity.get("started_unix")):
        return False
    end = identity.get("deadline_unix")
    if start["version"] == "1.0.0" and not _finite_time(end):
        return False
    if start["version"] == RUN_START_VERSION and end is not None:
        return False
    if not all(key in identity for key in ("invocation_id", "started_unix", "deadline_unix")):
        return False
    return all(
        identity.get(key) == start.get(key)
        for key in ("invocation_id", "started_unix", "deadline_unix")
    )
