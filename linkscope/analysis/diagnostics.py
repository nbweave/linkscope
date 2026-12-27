"""Ordered analysis diagnostics; these do not decide delivery readiness."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from linkscope.analysis.constants import OTHER_SHARE_THRESHOLD
from linkscope.analysis.subjects import _SubjectIn
from linkscope.analysis.type_shares import (
    _other_share_of,
)
from linkscope.constants import MAX_COMPETITORS, MIN_COMPETITORS
from linkscope.pipeline.status import DiagnosticCode


def _calibration_diagnostics(client_in: _SubjectIn, n: int) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    if n < MIN_COMPETITORS:
        diagnostics.append(
            _diag(
                DiagnosticCode.INSUFFICIENT_COMPETITORS,
                detail=f"N={n}, product range is {MIN_COMPETITORS}..{MAX_COMPETITORS}",
            )
        )
    elif n > MAX_COMPETITORS:
        diagnostics.append(
            _diag(
                DiagnosticCode.OUTSIDE_CALIBRATION_RANGE,
                detail=f"N={n}, product range is {MIN_COMPETITORS}..{MAX_COMPETITORS}",
            )
        )
    if client_in.referring_domains is not None and client_in.referring_domains > 1000:
        diagnostics.append(
            _diag(
                DiagnosticCode.OUTSIDE_CALIBRATION_RANGE,
                detail=(
                    f"client referring_domains={client_in.referring_domains:g}, "
                    "calibration client maximum is 1000"
                ),
            )
        )
    return diagnostics


def _shares_availability(
    donors_now: Sequence[Mapping[str, Any]],
    type_count_map: Mapping[str, Mapping[str, int]],
) -> tuple[list[dict[str, Any]], str | None]:
    if not donors_now and not type_count_map:
        return (
            [
                _diag(
                    DiagnosticCode.NOT_AVAILABLE,
                    detail="no classified donors; type shares empty (TZ 5.4)",
                )
            ],
            "no classified donors; type shares empty",
        )
    return [], None


def _other_share_diagnostics(
    subjects: Sequence[_SubjectIn],
    type_rows: Mapping[str, Mapping[str, int]],
) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    for subject in subjects:
        types = type_rows.get(subject.domain) or {}
        other_share = _other_share_of(types)
        if other_share is not None and other_share > OTHER_SHARE_THRESHOLD:
            diagnostics.append(
                _diag(
                    DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD,
                    subjects=[subject.domain],
                    detail=f"other share {other_share:.4f} > {OTHER_SHARE_THRESHOLD}",
                )
            )
    return diagnostics


def _anomalous_diagnostics(
    anomalous_subjects: Sequence[str], anomalous_detail: str
) -> list[dict[str, Any]]:
    if not anomalous_subjects:
        return []
    return [
        _diag(
            DiagnosticCode.ANOMALOUS_COMPETITOR,
            subjects=anomalous_subjects,
            detail=anomalous_detail,
        )
    ]


def _empty_dr_diagnostics(dr_schema: Mapping[str, Any]) -> list[dict[str, Any]]:
    if all(
        all(bucket["count"] == 0 for bucket in block["buckets"])
        for block in (dr_schema["client"], *dr_schema["competitors"])
    ):
        return [
            _diag(
                DiagnosticCode.NOT_AVAILABLE,
                metric="dr_distribution",
                detail="no donor domain_rating_source; buckets are zeros (OPEN O-16)",
            )
        ]
    return []


def _diag(
    code: DiagnosticCode,
    *,
    subjects: Sequence[str] | None = None,
    metric: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code.value}
    if subjects:
        item["subjects"] = list(subjects)
    if metric:
        item["metric"] = metric
    if detail:
        item["detail"] = detail
    return item
