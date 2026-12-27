# -*- coding: utf-8 -*-
"""Focused falsifiers for SA-05 evidence provenance and future gate removal."""

from __future__ import annotations

from pathlib import Path

import linkscope.pipeline.delivery as delivery
from linkscope.plan.check_evidence import (
    is_valid_checked_at,
    reconcile_supplied_page_checks,
)
from linkscope.pipeline.status import ResultStatus


def test_checked_at_must_match_schema_compatible_rfc3339_shape() -> None:
    assert is_valid_checked_at("2026-08-24T12:34:56Z") is True
    assert is_valid_checked_at("2026-08-24T12:34:56z") is True
    assert is_valid_checked_at("2026-08-24t12:34:56.123+03:00") is True
    assert is_valid_checked_at("2024-02-29T23:59:59.000001-04:30") is True

    # datetime.fromisoformat accepts a broader ISO-8601 language than the
    # plan.schema.json `format: date-time` contract. These values must not
    # authorize client delivery merely because Python can parse them.
    assert is_valid_checked_at("2026-08-24 12:34:56+00:00") is False
    assert is_valid_checked_at("2026-08-24T12:34:56") is False
    assert is_valid_checked_at("not-a-date") is False


def test_checked_at_rejects_invalid_calendar_clock_and_offset_fields() -> None:
    invalid = (
        "2026-02-29T12:34:56Z",
        "2026-13-01T12:34:56Z",
        "2026-08-24T24:00:00Z",
        "2026-08-24T12:60:00Z",
        "2026-08-24T12:34:60Z",
        "2026-08-24T12:34:56+24:00",
        "2026-08-24T12:34:56+03:60",
    )

    assert all(is_valid_checked_at(value) is False for value in invalid)


def test_checked_at_rejects_non_rfc3339_iso_extensions() -> None:
    invalid = (
        "2026-08-24T12:34Z",
        "2026-08-24T12:34:56+0300",
        "2026-08-24T12:34:56+03",
        "20260824T123456Z",
        "2026-W35-1T12:34:56Z",
        "2026-08-24T12:34:56,123Z",
        " 2026-08-24T12:34:56Z",
        "2026-08-24T12:34:56Z ",
    )

    assert all(is_valid_checked_at(value) is False for value in invalid)


def test_http_status_evidence_is_not_numeric_coercion() -> None:
    base = {
        "url": "https://example.com/page",
        "indexable": True,
        "has_redirect": False,
        "checked_at": "2026-08-24T12:34:56Z",
    }

    exact = reconcile_supplied_page_checks([{**base, "response_code": 200}])
    floatish = reconcile_supplied_page_checks([{**base, "response_code": 200.9}])
    textual = reconcile_supplied_page_checks([{**base, "response_code": "200"}])

    assert exact is not None and exact[0]["response_code"] == 200
    assert floatish is not None and floatish[0]["response_code"] is None
    assert textual is not None and textual[0]["response_code"] is None


def test_future_global_gate_removal_still_requires_materialized_page_evidence(
    monkeypatch,
    tmp_path: Path,
) -> None:
    # SA-09 removed the temporary global source-alignment blocker. SA-05 remains
    # independently
    # fail-closed when a caller claims a workbook exists but no actual workbook
    # / sibling plan evidence is materialized.
    missing_workbook = tmp_path / "report.xlsx"

    disposition = delivery.evaluate_artifact_disposition(
        status=ResultStatus.SUCCESS,
        requested_level="offline_handoff",
        source_provenance="named",
        workbook_path=missing_workbook,
        workbook_available=True,
    )

    assert disposition.report_path is None
    assert disposition.provisional_report_path is None
    assert disposition.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)
