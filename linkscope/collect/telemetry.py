"""Source-call telemetry, ordered journals and failure normalization."""

from __future__ import annotations

from typing import Any, Callable

from linkscope.collect.constants import (
    CREDENTIAL_HTTP,
    FAILURE_INCOMPLETE,
    FAILURE_RATE_LIMIT,
    INCOMPLETE_HTTP,
    MISSING,
)
from linkscope.collect.models import (
    CollectIncompleteError,
    CollectSourceError,
    Scratch,
)
from linkscope.sources.base import PreflightRefused, SourceHttpError, SourceTimeout


def is_fatal(exc: BaseException) -> bool:
    """Return whether a provider exception represents rejected credentials."""
    return getattr(exc, "status_code", None) in CREDENTIAL_HTTP


def fetch(
    scratch: Scratch,
    subject: str,
    label: str,
    fn: Callable[[], Any],
    *,
    counts_as_success: bool = True,
) -> Any:
    """Call one injected source method and normalize its failure semantics.

    A 400/404 response is a completed call with unavailable data. Timeouts,
    exhausted rate-limit retries, server errors, and malformed responses make
    the whole collection incomplete so a truncated ``raw.json`` is never
    written.
    """
    call_entry: dict[str, Any] = {"subject": subject, "call": label}
    scratch.call_log.append(call_entry)
    try:
        payload = fn()
    except CollectIncompleteError:
        raise
    except CollectSourceError:
        raise
    except PreflightRefused:
        raise
    except SourceTimeout as exc:
        raise CollectIncompleteError(subject, label, f"timeout: {exc}") from exc
    except SourceHttpError as exc:
        return _handle_http_failure(scratch, call_entry, subject, label, exc)
    except Exception as exc:
        raise CollectIncompleteError(
            subject,
            label,
            f"{type(exc).__name__}: {exc}",
        ) from exc
    if counts_as_success:
        scratch.successful_calls += 1
    return payload


def _handle_http_failure(
    scratch: Scratch, call_entry: dict[str, Any], subject: str,
    label: str, exc: SourceHttpError,
) -> Any:
    """Preserve HTTP diagnostics and fail-closed provider error precedence."""
    call_entry["status_code"] = exc.status_code
    call_entry["units"] = 0
    call_entry["error"] = str(exc)[:200]
    if exc.status_code in CREDENTIAL_HTTP:
        raise CollectSourceError(
            f"source rejected credentials on {label}"
        ) from exc
    if exc.status_code == 429:
        # The source owns Retry-After handling. Reaching collection means
        # its retries were exhausted; this is not unit exhaustion.
        raise CollectIncompleteError(
            subject,
            label,
            f"HTTP {exc.status_code}",
            kind=FAILURE_RATE_LIMIT,
            status_code=429,
        ) from exc
    if exc.status_code in INCOMPLETE_HTTP:
        raise CollectIncompleteError(
            subject,
            label,
            f"HTTP {exc.status_code}",
            kind=FAILURE_INCOMPLETE,
            status_code=exc.status_code,
        ) from exc
    scratch.partial(subject, f"{label}: HTTP {exc.status_code}")
    return MISSING


def merge_scratch(target: Scratch, source: Scratch) -> None:
    """Replay one worker journal through the legacy ordered merge rules."""
    for row in source.diagnostics:
        target.note(
            str(row.get("code") or ""),
            subjects=row.get("subjects") or (),
            detail=row.get("detail"),
        )
    target.call_log.extend(source.call_log)
    target.successful_calls += source.successful_calls
    target.extra_homepage_ur_calls += source.extra_homepage_ur_calls
