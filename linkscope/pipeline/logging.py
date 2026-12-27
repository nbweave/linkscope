# -*- coding: utf-8 -*-
"""Run log.

Every launch gets a run_id. Each module of section 3.1 records start,
finish, duration and objects processed. Each external call records the
endpoint, status code, retries and units, never keys or tokens.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# Snapshot of the algorithm this pipeline writes. Not schema_version.
ALGORITHM_VERSION = "1.0.0"

# Section 3.1 modules. The 2.8 runner may also write other names.
PIPELINE_MODULES: tuple[str, ...] = (
    "collection",
    "classifier",
    "analysis",
    "tariffs",
    "forecast",
    "plan",
    "report",
)

REDACTED = "[REDACTED]"

# Names whose values are stripped entirely. Normalize: lower, '-' -> '_'.
_SECRET_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "bearer",
        "api_key",
        "apikey",
        "ahrefs_api_key",
        "x_api_key",
        "x_ahrefs_token",
        "access_token",
        "refresh_token",
        "id_token",
        "password",
        "secret",
        "token",
    }
)

_SECRET_NAME_FRAGMENTS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "authorization",
    "ahrefs_api_key",
)

# Bearer xxx / api_key=xxx / AHREFS_API_KEY=xxx inside an arbitrary string.
_SECRET_IN_TEXT = re.compile(
    r"(?i)(\b(?:authorization|bearer|api[_-]?key|ahrefs_api_key)\b\s*[=:]\s*)(\S+)"
)
_BEARER_TOKEN = re.compile(r"(?i)(\bbearer\s+)(\S+)")


def new_run_id() -> str:
    """Assign the launch identifier that also goes into raw.json."""
    return str(uuid.uuid4())


def _normalize_name(name: str) -> str:
    return name.strip().lower().replace("-", "_")


def is_secret_name(name: str) -> bool:
    """True for Authorization, Bearer, api_key, AHREFS_API_KEY and kin."""
    norm = _normalize_name(name)
    if norm in _SECRET_NAMES:
        return True
    return any(fragment in norm for fragment in _SECRET_NAME_FRAGMENTS)


def _redact_query(url: str) -> str:
    parts = urlparse(url)
    if not parts.query:
        return url
    redacted: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if is_secret_name(key):
            redacted.append((key, REDACTED))
        else:
            redacted.append((key, redact_text(value)))
    return urlunparse(parts._replace(query=urlencode(redacted)))


def redact_text(value: str) -> str:
    """Strip tokens from a free-form string, including URLs and Bearer lines."""
    text = _BEARER_TOKEN.sub(rf"\1{REDACTED}", value)
    text = _SECRET_IN_TEXT.sub(rf"\1{REDACTED}", text)
    if "://" in text and "?" in text:
        # urlparse on a non-URL string is safe: scheme is just empty.
        try:
            text = _redact_query(text)
        except ValueError:
            pass
    return text


def redact(value: Any) -> Any:
    """Recursive redaction. Secret values never survive in the returned structure."""
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if is_secret_name(name):
                out[name] = REDACTED
            else:
                out[name] = redact(item)
        return out
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact(item) for item in value)
    if isinstance(value, str):
        return redact_text(value)
    return value


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RunLog:
    """In-memory log of one launch. Serialized records are already redacted."""

    def __init__(
        self,
        run_id: str | None = None,
        *,
        algorithm_version: str = ALGORITHM_VERSION,
        clock: Callable[[], float] | None = None,
        now: Callable[[], str] | None = None,
    ) -> None:
        self.run_id = run_id or new_run_id()
        self.algorithm_version = algorithm_version
        self.units_spent = 0
        self._clock = clock or time.monotonic
        self._now = now or _utc_now
        self._records: list[dict[str, Any]] = []
        self._open: dict[str, dict[str, Any]] = {}

    def _base(self, event: str) -> dict[str, Any]:
        return {
            "event": event,
            "run_id": self.run_id,
            "algorithm_version": self.algorithm_version,
            "ts": self._now(),
        }

    def _append(self, record: Mapping[str, Any]) -> dict[str, Any]:
        stored = redact(dict(record))
        if not isinstance(stored, dict):
            stored = {"event": "unknown", "payload": stored}
        self._records.append(stored)
        return stored

    def module_start(self, module: str) -> dict[str, Any]:
        stamp = self._clock()
        self._open[module] = {"started": stamp, "units": self.units_spent}
        return self._append({**self._base("module_start"), "module": module})

    def module_finish(
        self,
        module: str,
        *,
        objects_processed: int = 0,
        error: str | None = None,
    ) -> dict[str, Any]:
        started = self._open.pop(module, None)
        now = self._clock()
        duration_s = 0.0 if started is None else max(0.0, now - float(started["started"]))
        units_before = 0 if started is None else int(started["units"])
        record = {
            **self._base("module_finish"),
            "module": module,
            "duration_s": round(duration_s, 6),
            "objects_processed": objects_processed,
            "units": self.units_spent - units_before,
            "error": None if error is None else redact_text(str(error)),
        }
        return self._append(record)

    @contextmanager
    def track_module(self, module: str) -> Iterator["_ModuleScope"]:
        self.module_start(module)
        scope = _ModuleScope(module)
        try:
            yield scope
        except Exception as exc:
            self.module_finish(
                module,
                objects_processed=scope.objects_processed,
                error=str(exc),
            )
            raise
        self.module_finish(module, objects_processed=scope.objects_processed)

    def record_external_call(
        self,
        endpoint: str,
        *,
        status_code: int | None = None,
        retries: int = 0,
        units: int = 0,
        headers: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        """Record one outbound call. Authorization / api_key / tokens are stripped."""
        self.units_spent += int(units)
        record = {
            **self._base("external_call"),
            "endpoint": redact_text(endpoint),
            "status_code": status_code,
            "retries": retries,
            "units": int(units),
            "units_spent": self.units_spent,
            "headers": redact(dict(headers)) if headers else {},
            "params": redact(dict(params)) if params else {},
            "error": None if error is None else redact_text(str(error)),
        }
        return self._append(record)

    def record_donor_reads(
        self, status: str, totals: Mapping[str, Any], *, guard_denial: str | None = None,
    ) -> dict[str, Any]:
        """One donor-read session's accounting (live donor reads): counts only, never a URL or page bytes; a
        guard denial a read met is named by its exception type."""
        counts = {str(k): v for k, v in totals.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
        denial = {} if guard_denial is None else {"guard_denial": guard_denial}
        return self._append({**self._base("donor_reads"), "status": status, **counts, **denial})

    def record_preflight(
        self,
        *,
        allowed: bool,
        reason: str,
        observed_workspace_remaining: int | None = None,
        observed_api_key_remaining: int | None = None,
        operator_ceiling: int | None = None,
        measured: int | None = None,
        effective_remaining: int | None = None,
        estimated_needed_units: int | None = None,
        dept_daily_use: float | None = None,
        gate_message: str | None = None,
        unknown: bool | None = None,
        skipped: bool | None = None,
    ) -> dict[str, Any]:
        """Record preflight gate evaluation and observed balances."""
        record = {
            **self._base("preflight"),
            "allowed": allowed,
            "reason": redact_text(reason),
            "observed_workspace_remaining": observed_workspace_remaining,
            "observed_api_key_remaining": observed_api_key_remaining,
            "operator_ceiling": operator_ceiling,
            "measured": measured,
            "effective_remaining": effective_remaining,
            "estimated_needed_units": estimated_needed_units,
            "dept_daily_use": dept_daily_use,
            "unknown": unknown,
            "skipped": skipped,
            "message": None if gate_message is None else redact_text(str(gate_message)),
        }
        return self._append(record)

    def records(self) -> list[dict[str, Any]]:
        return list(self._records)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "algorithm_version": self.algorithm_version,
            "units_spent": self.units_spent,
            "records": self.records(),
        }

    def dumps(self) -> str:
        """JSON snapshot. Redaction runs again as a last line of defence."""
        return json.dumps(redact(self.to_dict()), ensure_ascii=False, default=str)


class _ModuleScope:
    __slots__ = ("name", "objects_processed")

    def __init__(self, name: str) -> None:
        self.name = name
        self.objects_processed = 0
