"""Automatic artifact checks and bundle-level classifier acceptance metrics."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import linkscope.acceptance.automatic as automatic_module
from linkscope.acceptance.classifier_metrics import (
    ClassifierEvidence,
    bundle_classifier_checks,
    case_coverage_check,
)


def _donor(
    index: int,
    *,
    category: str,
    score: float = 0.0,
    subject: str = "client.example",
) -> dict[str, Any]:
    return {
        "subject_domain": subject,
        "donor_domain": f"donor-{index}.example",
        "primary_category": category,
        "pbn_score": score,
    }


def _oracle(
    rows: list[dict[str, Any]],
    *,
    approval: str,
    roles: tuple[str, ...],
) -> dict[str, Any]:
    approved = approval == "approved"
    return {
        "classifier_gold": {
            "approval": {
                "status": approval,
                "source": "manual-review" if approved else None,
                "actor": "seo-specialist" if approved else None,
                "at": "2026-09-01T00:00:00Z" if approved else None,
            },
            "labels": [
                {
                    "subject_domain": row["subject_domain"],
                    "donor_domain": row["donor_domain"],
                    "primary_category": row["primary_category"],
                    "roles": list(roles),
                }
                for row in rows
            ],
        }
    }


def _evidence(
    project_id: str,
    rows: list[dict[str, Any]],
    oracle: dict[str, Any] | None = None,
) -> ClassifierEvidence:
    return ClassifierEvidence(
        project_id=project_id,
        document={"donors": rows},
        oracle=oracle or {},
    )


def test_empty_classifier_bundle_keeps_required_metrics_not_measured() -> None:
    checks = bundle_classifier_checks([])
    assert [item["id"] for item in checks] == [
        "classifier:macro-f1",
        "classifier:pbn-precision",
    ]
    assert checks[0]["status"] == "NOT_MEASURED"
    assert checks[0]["blocking"] is True


def test_coverage_counts_every_row_and_is_checked_per_project() -> None:
    rows = [_donor(index, category="crowd") for index in range(30)]
    rows.extend(
        {
            "subject_domain": "client.example",
            "donor_domain": "",
            "primary_category": "other",
            "pbn_score": 0.0,
        }
        for _index in range(70)
    )
    check = case_coverage_check({"donors": rows})
    assert check["status"] == "FAIL"
    assert check["value"] == pytest.approx(0.3)

    healthy = {"donors": [_donor(index, category="crowd") for index in range(60)]}
    weak = {"donors": [_donor(index, category="other") for index in range(100)]}
    assert case_coverage_check(healthy)["status"] == "PASS"
    assert case_coverage_check(weak)["status"] == "FAIL"


def test_macro_f1_uses_approved_random_sample_of_exactly_one_hundred() -> None:
    rows = [_donor(index, category="crowd") for index in range(400)]
    oracle = _oracle(rows[:100], approval="approved", roles=("macro_f1",))
    checks = bundle_classifier_checks([_evidence("case-01", rows, oracle)])
    by_id = {item["id"]: item for item in checks}
    assert by_id["classifier:macro-f1"]["status"] == "PASS"
    assert by_id["classifier:macro-f1"]["value"] == 1.0


def test_macro_f1_requires_exact_sample_size_and_approved_provenance() -> None:
    rows = [_donor(index, category="crowd") for index in range(100)]
    too_small = _oracle(rows[:99], approval="approved", roles=("macro_f1",))
    pending = _oracle(rows, approval="pending", roles=("macro_f1",))
    small_checks = bundle_classifier_checks([_evidence("case-01", rows, too_small)])
    pending_checks = bundle_classifier_checks([_evidence("case-01", rows, pending)])
    assert small_checks[0]["status"] == "NOT_MEASURED"
    assert pending_checks[0]["status"] == "UNAPPROVED"


def test_duplicate_gold_identity_fails_integrity_instead_of_faking_sample_size() -> None:
    rows = [_donor(index, category="crowd") for index in range(100)]
    oracle = _oracle(rows, approval="approved", roles=("macro_f1",))
    duplicate = dict(oracle["classifier_gold"]["labels"][0])
    duplicate["roles"] = ["macro_f1", "pbn_precision"]
    oracle["classifier_gold"]["labels"].append(duplicate)
    checks = bundle_classifier_checks([_evidence("case-01", rows, oracle)])
    assert checks[0]["id"] == "classifier:gold-integrity"
    assert checks[0]["status"] == "FAIL"


def test_pbn_precision_aggregates_candidates_across_ten_projects() -> None:
    evidence: list[ClassifierEvidence] = []
    for project in range(10):
        rows = [
            _donor(
                project * 10 + index,
                category="pbn",
                score=0.7,
                subject=f"client-{project}.example",
            )
            for index in range(5)
        ]
        evidence.append(
            _evidence(
                f"case-{project}",
                rows,
                _oracle(rows, approval="approved", roles=("pbn_precision",)),
            )
        )
    checks = bundle_classifier_checks(evidence)
    pbn = next(item for item in checks if item["id"] == "classifier:pbn-precision")
    assert pbn["status"] == "PASS"
    assert pbn["value"] == 1.0
    assert pbn["blocking"] is True


def test_pbn_precision_below_aggregate_threshold_is_nonblocking_not_measured() -> None:
    rows = [_donor(index, category="pbn", score=0.7) for index in range(29)]
    rows.append(_donor(999, category="crowd", score=10**400))
    checks = bundle_classifier_checks(
        [
            _evidence(
                "case-01",
                rows,
                _oracle(rows, approval="approved", roles=("pbn_precision",)),
            )
        ]
    )
    pbn = next(item for item in checks if item["id"] == "classifier:pbn-precision")
    assert pbn["status"] == "NOT_MEASURED"
    assert pbn["blocking"] is False


def _patch_automatic_predicates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(automatic_module, "is_valid_stage_json", lambda *_args: True)
    monkeypatch.setattr(automatic_module, "client_page_checks_ready", lambda *_args: True)
    monkeypatch.setattr(automatic_module, "operator_target_mapping_ready", lambda *_args: True)
    monkeypatch.setattr(automatic_module, "client_tariff_delivery_ready", lambda *_args: False)
    monkeypatch.setattr(automatic_module, "client_forecast_delivery_ready", lambda *_args: True)
    monkeypatch.setattr(automatic_module, "validate_saved_report_workbook", lambda *_args: None)
    monkeypatch.setattr(automatic_module, "is_valid_bound_report", lambda *_args: True)


def test_automatic_checks_preserve_current_tariff_authority_as_unapproved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_automatic_predicates(monkeypatch)
    (tmp_path / "report.xlsx").write_bytes(b"fixture")
    documents = {
        "manifest": {"input": {"settings": {"tariff": {"tariff_targets": {"minimum": 1}}}}},
        "tariffs": {},
        "forecast": {},
        "plan": {},
    }
    checks = automatic_module.automatic_checks(tmp_path, documents)
    by_id = {item["id"]: item for item in checks}
    assert by_id["delivery:tariff-target-mapping"]["status"] == "PASS"
    assert by_id["delivery:tariff-authority"]["status"] == "UNAPPROVED"
    assert by_id["delivery:tariff-authority"]["blocking"] is True
    assert by_id["report:workbook-invariants"]["status"] == "PASS"
    assert by_id["report:binding"]["status"] == "PASS"


def test_automatic_checks_fail_closed_on_invalid_stage_and_workbook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_automatic_predicates(monkeypatch)
    monkeypatch.setattr(
        automatic_module,
        "is_valid_stage_json",
        lambda _path, stage: stage != "analyze",
    )
    monkeypatch.setattr(
        automatic_module,
        "validate_saved_report_workbook",
        lambda *_args: (_ for _ in ()).throw(ValueError("bad workbook")),
    )
    monkeypatch.setattr(automatic_module, "is_valid_bound_report", lambda *_args: False)
    (tmp_path / "report.xlsx").write_bytes(b"fixture")
    checks = automatic_module.automatic_checks(tmp_path, {})
    by_id = {item["id"]: item["status"] for item in checks}
    assert by_id["stage:analyze:valid"] == "FAIL"
    assert by_id["classifier:coverage"] == "NOT_MEASURED"
    assert by_id["report:workbook-invariants"] == "FAIL"
    assert by_id["report:binding"] == "FAIL"
