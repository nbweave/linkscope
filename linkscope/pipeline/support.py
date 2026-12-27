# -*- coding: utf-8 -*-
"""Small helpers the runner and stage steps share.

No module math. competitor_count is N = len(competitors), never the
integer 3.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from linkscope.modules.collect import is_empty_or_invalid_url
from linkscope.pipeline.diagnostics import Diagnostic, DiagnosticCollector
from linkscope.pipeline.status import DiagnosticCode


def competitor_count(raw: Mapping[str, Any] | None) -> int | None:
    """N = length of the competitor list, not a hardcoded 3."""
    if not raw:
        return None
    comps = raw.get("competitors")
    if isinstance(comps, list):
        return len(comps)
    declared = raw.get("competitor_count")
    if declared is None:
        return None
    try:
        return int(declared)
    except (TypeError, ValueError):
        return None


def empty_domain(domain: str | None) -> bool:
    return is_empty_or_invalid_url(domain)


def looks_like_empty_url(message: str | None) -> bool:
    if not message:
        return False
    low = message.lower()
    return "empty" in low or "url" in low


def looks_like_zero_mean(message: str) -> bool:
    """Only the 3.6 zero-mean stop, not any message that mentions an average."""
    low = message.lower()
    return (
        "равно нулю" in low
        or "equal to zero" in low
        or "zero mean" in low
        or "zero competitor mean" in low
    )


def as_mapping(value: Any) -> dict[str, Any] | None:
    return dict(value) if isinstance(value, Mapping) else None


def abort_stage_file(path: Path | None) -> None:
    if path is None:
        return
    path.unlink(missing_ok=True)
    path.with_name(path.name + ".tmp").unlink(missing_ok=True)


def ingest_diagnostics(collector: DiagnosticCollector, items: Any) -> None:
    if not items:
        return
    for item in items:
        if isinstance(item, Diagnostic):
            collector.add(item)
            continue
        if isinstance(item, Mapping):
            code = item.get("code")
            if not code:
                continue
            subject = _subject_of(item)
            message = item.get("detail") or item.get("message")
            try:
                collector.raise_code(code, message=message, subject=subject)
            except ValueError:
                continue
            continue
        code = getattr(item, "code", None)
        if code is None:
            continue
        message = getattr(item, "detail", None) or getattr(item, "message", None)
        subject = getattr(item, "tariff", None) or getattr(item, "subject", None)
        try:
            collector.raise_code(code, message=message, subject=subject)
        except ValueError:
            continue


def ensure_code(
    collector: DiagnosticCollector,
    code: DiagnosticCode,
    *,
    subject: str | None,
    message: str,
) -> None:
    existing = {item.code for item in collector.collect()}
    if code in existing:
        return
    collector.raise_code(code, message=message, subject=subject)


def _subject_of(item: Mapping[str, Any]) -> str | None:
    if item.get("subject"):
        return str(item["subject"])
    if item.get("tariff"):
        return str(item["tariff"])
    subjects = item.get("subjects")
    if isinstance(subjects, Sequence) and not isinstance(subjects, (str, bytes)):
        return ",".join(str(part) for part in subjects)
    return None
