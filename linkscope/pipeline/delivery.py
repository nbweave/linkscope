# -*- coding: utf-8 -*-
"""Pipeline delivery-DISPOSITION boundary (SA-01 + SA-05).

This module decides whether a built workbook may be exposed as a
client-deliverable artifact, as a provisional one, or not at all. It is the
single place where that decision is made, so no return path in the runner
carries its own report_path condition.

It is UNRELATED to linkscope/reporting/delivery.py, which builds the
client-delivery SHEET family inside the workbook. This module never modifies a
workbook; it classifies run intent, provenance and already-built local evidence.
SA-07 adds a path-based sibling adapter over forecast.json and run-manifest.json.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from linkscope.pipeline.delivery_policy import (
    DEFAULT_DELIVERY_LEVEL as DEFAULT_DELIVERY_LEVEL,
    DELIVERY_LEVELS as DELIVERY_LEVELS,
    normalize_delivery_level as normalize_delivery_level,
)
from linkscope.pipeline.forecast_delivery import load_forecast_delivery_readiness
from linkscope.pipeline.page_delivery import load_page_check_readiness
from linkscope.pipeline.status import ResultStatus
from linkscope.pipeline.tariff_delivery import load_tariff_delivery_readiness
from linkscope.sources.fixture import FixtureSource

# Canonical serialization order for withholding reasons.
WITHHOLDING_REASON_ORDER: tuple[str, ...] = (
    "RUN_FAILED",
    "DEMO_ONLY",
    "SOURCE_PROVENANCE_UNVERIFIED",
    "REQUIRES_REVIEW",
    "SOURCE_ALIGNMENT_INCOMPLETE",
    "ACCEPTANCE_EVIDENCE_UNVERIFIED",
)

# Source string aliases that resolve to a local fixture payload.
_FIXTURE_ALIASES = frozenset(
    {"", "fixture", "offline", "manual", "manual_example"}
)


def classify_source_provenance(source: Any) -> str:
    """Classify the RAW source argument without constructing or calling it.

    Returns "fixture", "named" or "injected". This runs before source
    resolution, so it must not touch the network or any source method.
    """
    if source is None:
        return "fixture"
    if isinstance(source, FixtureSource):
        return "fixture"
    if isinstance(source, str):
        if source.strip().lower() in _FIXTURE_ALIASES:
            return "fixture"
        return "named"
    return "injected"


def effective_delivery_level(requested: str, provenance: str) -> str:
    """A fixture or manual-example run can never be promoted above demo."""
    if provenance == "fixture":
        return DEFAULT_DELIVERY_LEVEL
    return requested


@dataclass(frozen=True)
class ArtifactDisposition:
    """The single authoritative answer about artifact exposure."""

    delivery_level: str
    report_path: Path | None
    provisional_report_path: Path | None
    withheld_reasons: tuple[str, ...]


def resolve_disposition_paths(
    reasons: tuple[str, ...],
    workbook_path: Path | None,
    workbook_available: bool,
) -> tuple[Path | None, Path | None]:
    """Derive the client and provisional paths from the withholding reasons.

    The client path is granted only when no reason withholds it. A workbook is
    exposed through exactly one path: client when authorized, provisional when
    withheld, and neither when unavailable.
    """
    if not workbook_available:
        return None, None
    if reasons:
        return None, workbook_path
    return workbook_path, None


def load_report_delivery_readiness(workbook_path: Path | None) -> bool:
    """Validate the SA-09 workbook bundle without creating an import cycle."""
    if workbook_path is None:
        return False
    # report_binding imports manifest, whose pre-run defaults import delivery.
    from linkscope.pipeline.report_binding import is_valid_bound_report

    return is_valid_bound_report(workbook_path)


def evaluate_artifact_disposition(
    *,
    status: ResultStatus,
    requested_level: str,
    source_provenance: str,
    workbook_path: Path | None,
    workbook_available: bool,
) -> ArtifactDisposition:
    """Evaluate delivery gates while preserving the SA-01 reason vocabulary.

    SA-05, SA-06 and SA-07 compose page, tariff and forecast evidence into the
    existing ``SOURCE_ALIGNMENT_INCOMPLETE`` reason instead of changing the
    published reason vocabulary. The current disposition API receives an
    artifact path, so those predicates load sibling ``plan.json``,
    ``tariffs.json`` and ``forecast.json`` plus ``run-manifest.json`` only for
    offline-handoff/acceptance evaluation.

    Standalone truth-table calls with ``workbook_available=False`` need no
    sibling artifacts. Once a caller claims a workbook is available, however,
    absence of that physical workbook or of valid sibling evidence is
    fail-closed.
    """
    level = effective_delivery_level(
        normalize_delivery_level(requested_level), source_provenance
    )

    if status is ResultStatus.FAILED:
        return ArtifactDisposition(level, None, None, ("RUN_FAILED",))

    page_checks_ready = True
    tariffs_ready = True
    forecast_ready = True
    report_ready = True
    artifact_available = workbook_available
    if workbook_available:
        report_ready = load_report_delivery_readiness(workbook_path)
        artifact_available = report_ready
    if level in ("offline_handoff", "acceptance") and workbook_available:
        # A materialized workbook claim must be backed by a real workbook and
        # valid sibling evidence. ``None`` from a loader therefore means
        # missing evidence here, not a standalone call.
        page_checks_ready = load_page_check_readiness(workbook_path) is True
        tariffs_ready = load_tariff_delivery_readiness(workbook_path) is True
        forecast_ready = load_forecast_delivery_readiness(workbook_path) is True

    reasons: set[str] = set()
    if level == "demo":
        reasons.add("DEMO_ONLY")
    if source_provenance == "injected":
        reasons.add("SOURCE_PROVENANCE_UNVERIFIED")
    if status is ResultStatus.REQUIRES_REVIEW:
        reasons.add("REQUIRES_REVIEW")
    if _source_alignment_incomplete(
        level,
        page_checks_ready,
        tariffs_ready,
        forecast_ready,
        report_ready,
    ):
        reasons.add("SOURCE_ALIGNMENT_INCOMPLETE")
    if level == "acceptance":
        reasons.add("ACCEPTANCE_EVIDENCE_UNVERIFIED")
    ordered = tuple(
        reason for reason in WITHHOLDING_REASON_ORDER if reason in reasons
    )

    report, provisional = resolve_disposition_paths(
        ordered, workbook_path, artifact_available
    )
    return ArtifactDisposition(level, report, provisional, ordered)


def _source_alignment_incomplete(
    level: str,
    page_checks_ready: bool,
    tariffs_ready: bool,
    forecast_ready: bool,
    report_ready: bool,
) -> bool:
    """Compose the durable SA-05 through SA-09 delivery predicates."""
    if level not in ("offline_handoff", "acceptance"):
        return False
    return (
        page_checks_ready is not True
        or tariffs_ready is not True
        or forecast_ready is not True
        or report_ready is not True
    )
