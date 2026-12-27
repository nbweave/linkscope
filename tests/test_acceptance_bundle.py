"""Behavioral contract for the non-authoritative acceptance harness."""

from __future__ import annotations

import hashlib
import json
import socket
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, FormatChecker

import linkscope.acceptance.bundle as bundle_module
from linkscope.acceptance.__main__ import main
from linkscope.acceptance.bundle import AcceptanceBundleError, load_bundle, verify_bundle
from linkscope.acceptance.models import OverallStatus


ROOT = Path(__file__).resolve().parents[1]
SUMMARY_SCHEMA = ROOT / "design" / "schemas" / "acceptance-summary.schema.json"
PENDING_FIXTURE = (
    ROOT / "tests" / "fixtures" / "control_projects" / "pending" / "manifest.json"
)


@pytest.fixture(autouse=True)
def _isolate_manual_comparison(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep manual-oracle unit cases independent from artifact gate fixtures."""

    monkeypatch.setattr(
        bundle_module,
        "automatic_checks",
        lambda *_args, **_kwargs: [
            {
                "id": "automatic-fixture",
                "group": "automatic",
                "status": "PASS",
                "blocking": True,
            }
        ],
    )
    monkeypatch.setattr(
        bundle_module,
        "bundle_classifier_checks",
        lambda *_args, **_kwargs: [
            {
                "id": "classifier-fixture",
                "group": "classifier",
                "status": "PASS",
                "blocking": True,
            }
        ],
    )


def _write_json(path: Path, value: Any) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _oracle(
    expected: Any = 100,
    *,
    comparison_class: str = "exact",
    approval_status: str = "approved",
    tolerance: dict[str, Any] | None = None,
    expert_status: str = "approved",
) -> dict[str, Any]:
    check: dict[str, Any] = {
        "id": "analysis-value",
        "group": "analysis",
        "document": "analysis",
        "path": "$.value",
        "expected": expected,
        "comparison_class": comparison_class,
        "approval_status": approval_status,
    }
    if tolerance is not None:
        check["tolerance"] = tolerance
    reviewed = expert_status in {"approved", "rejected"}
    return {
        "schema_version": "1.0.0",
        "checks": [check],
        "expert_reviews": [
            {
                "id": "seo-review",
                "status": expert_status,
                "source": "manual-review" if reviewed else None,
                "actor": "seo-specialist" if reviewed else None,
                "at": "2026-09-01T00:00:00Z" if reviewed else None,
            }
        ],
    }


def _case(
    root: Path,
    project_id: str,
    *,
    oracle_approval: str = "approved",
    oracle: dict[str, Any] | None = None,
    actual_value: Any = 100,
    mode: str = "client",
    competitor_count: int = 3,
) -> dict[str, Any]:
    inputs_path = root / "evidence" / project_id / "inputs.json"
    oracle_path = root / "evidence" / project_id / "oracle.json"
    fixed_raw = {"project_id": project_id, "fixed": True}
    inputs_sha = _write_json(inputs_path, fixed_raw)
    oracle_sha = _write_json(oracle_path, oracle or _oracle())
    actual_root = root / "actual" / project_id
    _write_json(actual_root / "raw.json", fixed_raw)
    _write_json(actual_root / "analysis.json", {"value": actual_value})
    competitors = [f"rival-{index}.{project_id}.example" for index in range(competitor_count)]
    _write_json(actual_root / "run-manifest.json", {"competitors": competitors})
    approved = oracle_approval == "approved"
    return {
        "project_id": project_id,
        "client_domain": f"{project_id}.example",
        "mode": mode,
        "competitors_used": competitors,
        "inputs": {
            "path": str(inputs_path.relative_to(root)),
            "sha256": inputs_sha,
        },
        "oracle": {
            "path": str(oracle_path.relative_to(root)),
            "sha256": oracle_sha,
            "approval": {
                "status": oracle_approval,
                "source": "manual-review" if approved else None,
                "actor": "seo-specialist" if approved else None,
                "at": "2026-09-01T00:00:00Z" if approved else None,
            },
        },
        "export_date": "2026-09-01T00:00:00Z",
        "methodology_version": "1.2",
    }


def _manifest(root: Path, cases: list[dict[str, Any]]) -> Path:
    path = root / "manifest.json"
    _write_json(
        path,
        {
            "schema_version": "1.0.0",
            "authority": "engineer_proposed_acknowledged",
            "purpose": "offline acceptance comparison",
            "cases": cases,
        },
    )
    return path


def _assert_summary_schema(payload: dict[str, Any]) -> None:
    schema = json.loads(SUMMARY_SCHEMA.read_text(encoding="utf-8"))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(payload)


def test_checked_in_pending_control_project_is_schema_valid() -> None:
    path, payload = load_bundle(PENDING_FIXTURE)
    assert path == PENDING_FIXTURE.resolve()
    assert payload["cases"][0]["oracle"]["approval"]["status"] == "pending"
    for component in ("inputs", "oracle"):
        reference = payload["cases"][0][component]
        artifact = path.parent / reference["path"]
        assert hashlib.sha256(artifact.read_bytes()).hexdigest() == reference["sha256"]


def test_pending_oracle_is_unapproved_and_cli_exits_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    case = _case(tmp_path, "case-01", oracle_approval="pending")
    path = _manifest(tmp_path, [case])
    result = verify_bundle(path, tmp_path / "actual", intent="provisional")
    assert result.status is OverallStatus.UNAPPROVED
    assert result.cases[0].status is OverallStatus.UNAPPROVED
    assert result.provisional is True
    _assert_summary_schema(result.as_dict())
    assert (
        main(
            [
                "--manifest",
                str(path),
                "--actual-root",
                str(tmp_path / "actual"),
                "--intent",
                "provisional",
            ]
        )
        == 2
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["overall_status"] == "UNAPPROVED"


def test_formal_ten_approved_client_cases_pass(tmp_path: Path) -> None:
    cases = [_case(tmp_path, f"case-{index:02d}") for index in range(1, 11)]
    result = verify_bundle(_manifest(tmp_path, cases), tmp_path / "actual", intent="formal")
    assert result.status is OverallStatus.PASS
    assert result.provisional is False
    assert all(case.status is OverallStatus.PASS for case in result.cases)
    _assert_summary_schema(result.as_dict())


def test_numeric_fail_outranks_an_unapproved_case(tmp_path: Path) -> None:
    failed = _case(tmp_path, "failed", actual_value=120)
    pending = _case(tmp_path, "pending", oracle_approval="pending")
    result = verify_bundle(
        _manifest(tmp_path, [failed, pending]),
        tmp_path / "actual",
        intent="formal",
    )
    assert [case.status for case in result.cases] == [
        OverallStatus.FAIL,
        OverallStatus.UNAPPROVED,
    ]
    assert result.status is OverallStatus.FAIL


def test_hedged_five_percent_can_compare_but_never_formally_pass(tmp_path: Path) -> None:
    oracle = _oracle(
        comparison_class="analysis_and_monthly_forecast",
        tolerance={"value": 0.05, "authority": "sourced_hedged", "decision": "DEC-9"},
    )
    cases = [
        _case(tmp_path, f"case-{index:02d}", oracle=oracle, actual_value=104)
        for index in range(1, 11)
    ]
    result = verify_bundle(_manifest(tmp_path, cases), tmp_path / "actual", intent="formal")
    assert result.status is OverallStatus.UNAPPROVED
    assert not any(case.differences for case in result.cases)
    assert all(case.tolerances[0]["authority"] == "sourced_hedged" for case in result.cases)


def test_oracle_cannot_self_approve_partially_resolved_tolerance(tmp_path: Path) -> None:
    oracle = _oracle(
        comparison_class="analysis_and_monthly_forecast",
        tolerance={"value": 0.05, "authority": "approved", "decision": "DEC-9"},
    )
    cases = [
        _case(tmp_path, f"case-{index:02d}", oracle=oracle, actual_value=104)
        for index in range(1, 11)
    ]
    result = verify_bundle(_manifest(tmp_path, cases), tmp_path / "actual", intent="formal")
    assert result.status is OverallStatus.ERROR
    assert all("oracle schema error" in str(case.error) for case in result.cases)


def test_invalid_jsonpath_becomes_structured_case_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    oracle = _oracle()
    oracle["checks"][0]["path"] = "$..value"
    case = _case(tmp_path, "case-01", oracle=oracle)
    path = _manifest(tmp_path, [case])
    result = verify_bundle(path, tmp_path / "actual", intent="provisional")
    assert result.status is OverallStatus.ERROR
    assert "invalid oracle check" in str(result.cases[0].error)
    assert (
        main(
            [
                "--manifest",
                str(path),
                "--actual-root",
                str(tmp_path / "actual"),
                "--intent",
                "provisional",
            ]
        )
        == 1
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["overall_status"] == "ERROR"


def test_hostile_numeric_values_become_structured_errors(tmp_path: Path) -> None:
    huge = _case(tmp_path, "huge", oracle=_oracle(expected=10**400), actual_value=1)
    huge_result = verify_bundle(
        _manifest(tmp_path, [huge]),
        tmp_path / "actual",
        intent="provisional",
    )
    assert huge_result.status is OverallStatus.ERROR
    assert "invalid oracle check" in str(huge_result.cases[0].error)

    nonfinite = _case(tmp_path, "nonfinite", actual_value=float("nan"))
    nonfinite_result = verify_bundle(
        _manifest(tmp_path, [nonfinite]),
        tmp_path / "actual",
        intent="provisional",
    )
    assert nonfinite_result.status is OverallStatus.ERROR
    assert "non-finite JSON number" in str(nonfinite_result.cases[0].error)


def test_fixed_raw_input_must_match_actual_raw(tmp_path: Path) -> None:
    case = _case(tmp_path, "case-01")
    _write_json(tmp_path / "actual" / "case-01" / "raw.json", {"changed": True})
    result = verify_bundle(
        _manifest(tmp_path, [case]),
        tmp_path / "actual",
        intent="provisional",
    )
    assert result.status is OverallStatus.FAIL
    binding = next(
        check for check in result.cases[0].checks if check["id"] == "evidence:fixed-raw-binding"
    )
    assert binding["status"] == "FAIL"


def test_missing_expected_and_pending_expert_review_are_unapproved(tmp_path: Path) -> None:
    oracle = _oracle(expected=None, expert_status="pending")
    case = _case(tmp_path, "case-01", oracle=oracle)
    result = verify_bundle(_manifest(tmp_path, [case]), tmp_path / "actual", intent="provisional")
    assert result.status is OverallStatus.UNAPPROVED
    assert result.cases[0].missing_expected == ("analysis-value",)
    assert any(check["group"] == "expert" for check in result.cases[0].checks)


def test_reference_only_n7_never_satisfies_formal_shape(tmp_path: Path) -> None:
    cases = [
        _case(tmp_path, f"case-{index:02d}", mode="reference_only", competitor_count=7)
        for index in range(1, 11)
    ]
    result = verify_bundle(_manifest(tmp_path, cases), tmp_path / "actual", intent="formal")
    assert result.status is OverallStatus.UNAPPROVED


def test_path_escape_and_hash_mismatch_fail_closed(tmp_path: Path) -> None:
    case = _case(tmp_path, "case-01")
    path = _manifest(tmp_path, [case])
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["cases"][0]["oracle"]["path"] = "../outside.json"
    _write_json(path, payload)
    with pytest.raises(AcceptanceBundleError, match="escapes"):
        load_bundle(path)

    case = _case(tmp_path, "case-02")
    case["oracle"]["sha256"] = "0" * 64
    result = verify_bundle(_manifest(tmp_path, [case]), tmp_path / "actual", intent="provisional")
    assert result.status is OverallStatus.ERROR
    assert "sha256 mismatch" in str(result.cases[0].error)


def test_manifest_rejects_missing_methodology_and_duplicate_domains(tmp_path: Path) -> None:
    case = _case(tmp_path, "case-01")
    del case["methodology_version"]
    with pytest.raises(AcceptanceBundleError, match="schema error"):
        load_bundle(_manifest(tmp_path, [case]))

    first = _case(tmp_path, "case-a")
    second = _case(tmp_path, "case-b")
    second["client_domain"] = first["client_domain"]
    with pytest.raises(AcceptanceBundleError, match="duplicate client_domain"):
        load_bundle(_manifest(tmp_path, [first, second]))


def test_comparator_never_opens_a_socket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_socket(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("acceptance comparator attempted a socket")

    monkeypatch.setattr(socket, "socket", fail_socket)
    case = _case(tmp_path, "case-01")
    result = verify_bundle(_manifest(tmp_path, [case]), tmp_path / "actual", intent="provisional")
    assert result.status is OverallStatus.UNAPPROVED
