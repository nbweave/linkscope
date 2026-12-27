"""Automatic fail-closed checks over one saved pipeline artifact directory."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from linkscope.pipeline.forecast_delivery import client_forecast_delivery_ready
from linkscope.pipeline.io import is_valid_stage_json
from linkscope.pipeline.page_delivery import client_page_checks_ready
from linkscope.pipeline.report_binding import is_valid_bound_report
from linkscope.pipeline.tariff_delivery import (
    client_tariff_delivery_ready,
    operator_target_mapping_ready,
)
from linkscope.reporting.workbook import validate_saved_report_workbook

from .classifier_metrics import case_coverage_check

STAGE_PATHS = {
    "collect": "raw.json",
    "classify": "classified.json",
    "analyze": "analysis.json",
    "tariffs": "tariffs.json",
    "forecast": "forecast.json",
    "plan": "plan.json",
}


def _check(check_id: str, group: str, status: str) -> dict[str, Any]:
    return {"id": check_id, "group": group, "status": status, "blocking": True}


def _manifest_targets(manifest: Any) -> Mapping[str, Any] | None:
    if not isinstance(manifest, Mapping):
        return None
    input_block = manifest.get("input")
    settings = input_block.get("settings") if isinstance(input_block, Mapping) else None
    tariff = settings.get("tariff") if isinstance(settings, Mapping) else None
    targets = tariff.get("tariff_targets") if isinstance(tariff, Mapping) else None
    return targets if isinstance(targets, Mapping) else None


def _workbook_check(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return _check("report:workbook-invariants", "report", "FAIL")
    try:
        validate_saved_report_workbook(path)
    except Exception:
        return _check("report:workbook-invariants", "report", "FAIL")
    return _check("report:workbook-invariants", "report", "PASS")


def automatic_checks(
    project_root: Path,
    documents: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Evaluate structural, delivery and classifier gates without network I/O."""

    checks = [
        _check(
            f"stage:{stage}:valid",
            "stage",
            "PASS" if is_valid_stage_json(project_root / filename, stage) else "FAIL",
        )
        for stage, filename in STAGE_PATHS.items()
    ]
    checks.append(case_coverage_check(documents.get("classified")))
    plan = documents.get("plan")
    checks.append(
        _check(
            "delivery:page-evidence",
            "delivery",
            "PASS" if client_page_checks_ready(plan) else "FAIL",
        )
    )
    tariffs = documents.get("tariffs")
    manifest = documents.get("manifest")
    expected_targets = _manifest_targets(manifest)
    mapping_ready = operator_target_mapping_ready(tariffs, expected_targets)
    checks.append(
        _check(
            "delivery:tariff-target-mapping",
            "delivery",
            "PASS" if mapping_ready else "UNAPPROVED" if expected_targets is None else "FAIL",
        )
    )
    checks.append(
        _check(
            "delivery:tariff-authority",
            "delivery",
            "PASS" if client_tariff_delivery_ready(tariffs, expected_targets) else "UNAPPROVED",
        )
    )
    checks.append(
        _check(
            "delivery:forecast-readiness",
            "delivery",
            "PASS"
            if client_forecast_delivery_ready(documents.get("forecast"), manifest)
            else "FAIL",
        )
    )
    report_path = project_root / "report.xlsx"
    checks.append(_workbook_check(report_path))
    checks.append(
        _check(
            "report:binding",
            "report",
            "PASS" if is_valid_bound_report(report_path) else "FAIL",
        )
    )
    return checks
