# -*- coding: utf-8 -*-
"""Public analysis types and the workbook-only mean helper.

workbook_average is the workbook drop-mean, not the TZ algorithm.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Sequence

from linkscope.pipeline.status import ResultStatus


class NegativeGrowthMode(str, Enum):
    """Policy for how negative growth enters the mean. Default is include all."""

    INCLUDE_ALL = "include_all"
    EXCLUDE_NEGATIVE = "exclude_negative"


class ZeroCompetitorMeanError(Exception):
    """TZ 3.6: competitor mean of traffic or domains is zero.

    The report is not built. The runner maps this to ResultStatus.FAILED.
    DiagnosticCode is not needed here.
    """

    result_status = ResultStatus.FAILED

    def __init__(self, metric: str, mean: float) -> None:
        self.metric = metric
        self.mean = mean
        super().__init__(
            f"competitor mean of {metric} is {mean}; comparison is meaningless (TZ 3.6)"
        )


@dataclass
class AnalysisResult:
    """Two outputs: schema and fixture keys. method=given_not_computed is not the algorithm."""

    schema: dict[str, Any]
    fixture: dict[str, Any]
    diagnostics: list[dict[str, Any]]
    given_not_computed: dict[str, dict[str, float]] = field(default_factory=dict)
    methods: dict[str, dict[str, str]] = field(default_factory=dict)

    def to_schema(self) -> dict[str, Any]:
        return self.schema

    def to_fixture(self) -> dict[str, Any]:
        return self.fixture


def workbook_average(
    values_by_domain: Mapping[str, float | int | None],
    *,
    excluded_domains: Sequence[str] = (),
    exclude_negatives: bool = False,
) -> float | None:
    """Mean as in the workbook: domains and negatives may be dropped. Not the TZ algorithm."""

    picked: list[float] = []
    excluded = set(excluded_domains)
    for domain, raw in values_by_domain.items():
        if domain in excluded or raw is None:
            continue
        value = float(raw)
        if exclude_negatives and value < 0:
            continue
        picked.append(value)
    if not picked:
        return None
    return sum(picked) / len(picked)


def _metric_value(cell: Mapping[str, Any] | None) -> float | None:
    if not cell or not cell.get("available") or cell.get("value") is None:
        return None
    return float(cell["value"])


def _mv(value: float | None, reason: str | None = None) -> dict[str, Any]:
    if value is None:
        out: dict[str, Any] = {"available": False, "value": None}
        if reason:
            out["absence_reason"] = reason
        return out
    return {"available": True, "value": float(value)}
