"""Stable collection results and ordered, atomic ``raw.json`` publication."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from linkscope.collect.constants import FAILURE_INCOMPLETE
from linkscope.collect.models import CollectResult, Scratch
from linkscope.pipeline.status import ResultStatus


def status_for(diagnostics: Sequence[Mapping[str, Any]]) -> ResultStatus:
    """Map ordered collection diagnostics to the public run status."""
    if not diagnostics:
        return ResultStatus.SUCCESS
    return ResultStatus.SUCCESS_WITH_WARNINGS


def write_json(path: Path, document: Mapping[str, Any]) -> None:
    """Atomically write the canonical UTF-8 collection document."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    created = False
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            created = True
            json.dump(document, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        temporary.replace(path)
    except Exception:
        if created:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def failed(
    *,
    run_id: str,
    error: str,
    scratch: Scratch | None = None,
    extra_homepage_ur_calls: int = 0,
    failure: str = FAILURE_INCOMPLETE,
) -> CollectResult:
    """Build the unchanged in-memory FAILED envelope; never write it."""
    diagnostics = list(scratch.diagnostics) if scratch is not None else []
    return CollectResult(
        status=ResultStatus.FAILED,
        document=None,
        diagnostics=diagnostics,
        error=error,
        run_id=run_id,
        extra_homepage_ur_calls=extra_homepage_ur_calls,
        call_log=list(scratch.call_log) if scratch is not None else [],
        failure=failure,
    )


def publish_collection(
    *, run_id: str, produced_at: str, on: date, year_ago: date,
    settings: dict[str, Any], competitor_count: int,
    profiles: list[dict[str, Any]], candidate_rows: list[dict[str, Any]],
    scratch: Scratch, out_path: str | Path | None,
    schema_version: Callable[[], str], write: Callable[..., None],
    status: Callable[[Sequence[Mapping[str, Any]]], ResultStatus],
) -> CollectResult:
    """Publish accepted profiles without cloning their observable payloads."""
    document: dict[str, Any] = {
        "schema_version": schema_version(),
        "run_id": run_id,
        "produced_at": produced_at,
        "ahrefs_date": on.isoformat(),
        "ahrefs_date_year_ago": year_ago.isoformat(),
        "settings": settings,
        "competitor_count": competitor_count,
        "client": profiles[0],
        "competitors": profiles[1:],
    }
    if scratch.diagnostics:
        document["diagnostics"] = list(scratch.diagnostics)
    if candidate_rows:
        document["competitor_candidates"] = candidate_rows
    if out_path is not None:
        write(Path(out_path), document)
    # The write must precede both status evaluation and result construction.
    return CollectResult(
        status=status(scratch.diagnostics),
        document=document,
        diagnostics=list(scratch.diagnostics),
        run_id=run_id,
        extra_homepage_ur_calls=scratch.extra_homepage_ur_calls,
        call_log=list(scratch.call_log),
    )
