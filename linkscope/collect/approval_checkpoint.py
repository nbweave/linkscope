# -*- coding: utf-8 -*-
"""competitor-approval candidate-review checkpoint serialization and file lifecycle.

This artifact is operator evidence, not ``raw.json`` and not a canonical
competitor list. Keeping its construction separate from the admission guard
makes the policy boundary easier to review: ``approval.py`` decides *when to
stop*; this module only describes and persists *what was discovered*.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from linkscope.collect import engine as _engine

CANDIDATE_CHECKPOINT_NAME = "competitor-candidates.json"
CANDIDATE_CHECKPOINT_VERSION = "1.0.0"


def candidate_rows(rows: Sequence[Any], domain: str) -> list[dict[str, Any]]:
    """Map, de-duplicate and exclude the client from captured candidate rows."""
    client_host, _ = _engine.split_host(domain)
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for row in rows:
        mapped = _engine._map_candidate(row)
        if mapped is None:
            continue
        host = str(mapped["domain"])
        if host == client_host or host in seen:
            continue
        seen.add(host)
        result.append(mapped)
    return result


def build_checkpoint(
    run_id: str,
    domain: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    response_complete: bool,
    settings: Mapping[str, Any] | None,
    ahrefs_date: date | str | None,
    now: datetime | None,
) -> dict[str, Any]:
    """Build the non-canonical operator checkpoint for one discovery attempt."""
    form = _engine._as_mapping(settings)
    snap = _engine._build_settings(form)
    clock = now or datetime.now(timezone.utc)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=timezone.utc)
    if isinstance(ahrefs_date, date):
        on = ahrefs_date
    elif isinstance(ahrefs_date, str) and ahrefs_date:
        on = date.fromisoformat(ahrefs_date[:10])
    else:
        on = clock.date()
    client_host, _ = _engine.split_host(domain)
    country = snap["geography"].get("country_code")

    operator_action = (
        "Review business-model and geography suitability, then rerun with "
        "3..6 approved competitors supplied explicitly. For the pipeline, "
        "use a new outdir or --force because the approved competitor list "
        "changes the run manifest identity."
    )
    if not response_complete:
        operator_action = (
            "Candidate discovery response was incomplete; do not treat this pool as "
            "exhaustive. Rerun discovery, or supply 3..6 independently approved "
            "competitors explicitly. For the pipeline, use a new outdir or --force "
            "because the approved competitor list changes the run manifest identity."
        )

    return {
        "checkpoint_version": CANDIDATE_CHECKPOINT_VERSION,
        "artifact_kind": "competitor_approval_checkpoint",
        "run_id": run_id,
        "produced_at": clock.isoformat().replace("+00:00", "Z"),
        "ahrefs_date": on.isoformat(),
        "client_domain": client_host,
        "country_code": str(country or "").upper(),
        "selection_basis": "organic_visibility_candidates",
        "approval_required": True,
        "candidate_response_complete": response_complete,
        "required_approved_count": {
            "min": _engine.MIN_COMPETITORS,
            "max": _engine.MAX_COMPETITORS,
        },
        "candidate_count": len(candidates),
        "candidates": list(candidates),
        "operator_action": operator_action,
    }


def checkpoint_path(out_path: str | Path | None) -> Path | None:
    if out_path is None:
        return None
    return Path(out_path).with_name(CANDIDATE_CHECKPOINT_NAME)


def unlink_with_tmp(path: Path) -> None:
    """Remove a checkpoint/stage file and the atomic-writer sibling if present."""
    path.unlink(missing_ok=True)
    path.with_name(path.name + ".tmp").unlink(missing_ok=True)
