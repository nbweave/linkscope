"""Typed result models for provisional control-project comparisons."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class OverallStatus(StrEnum):
    """Non-authoritative verification result vocabulary."""

    PASS = "PASS"
    FAIL = "FAIL"
    UNAPPROVED = "UNAPPROVED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class CaseResult:
    """One control-project result without stakeholder authority."""

    project_id: str
    status: OverallStatus
    missing_components: tuple[str, ...] = ()
    missing_expected: tuple[str, ...] = ()
    differences: tuple[dict[str, Any], ...] = ()
    tolerances: tuple[dict[str, Any], ...] = ()
    competitor_overlap_ratio: float | None = None
    overlap_threshold: None = None
    checks: tuple[dict[str, Any], ...] = ()
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "status": self.status.value,
            "missing_components": list(self.missing_components),
            "missing_expected": list(self.missing_expected),
            "differences": list(self.differences),
            "tolerances": list(self.tolerances),
            "competitor_overlap_ratio": self.competitor_overlap_ratio,
            "overlap_threshold": self.overlap_threshold,
            "checks": list(self.checks),
            "error": self.error,
        }


@dataclass(frozen=True)
class BundleResult:
    """Deterministic summary over a draft or formal control bundle."""

    manifest: str
    manifest_sha256: str
    intent: str
    status: OverallStatus
    cases: tuple[CaseResult, ...] = field(default_factory=tuple)
    checks: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    authority: str = "none"

    @property
    def provisional(self) -> bool:
        return self.intent != "formal" or self.status is not OverallStatus.PASS

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0.0",
            "authority": self.authority,
            "provisional": self.provisional,
            "intent": self.intent,
            "manifest": {"path": self.manifest, "sha256": self.manifest_sha256},
            "overall_status": self.status.value,
            "checks": list(self.checks),
            "cases": [case.as_dict() for case in self.cases],
        }
