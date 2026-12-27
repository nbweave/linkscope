"""Offline contract tests for the forecast reference-calculation harness."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from linkscope.forecast.reference import (
    APPROVED_STATUS,
    Difference,
    ReferenceComparison,
    ReferenceError,
    compare_reference,
    json_path_get,
    load_manifest,
    load_reference_case,
    main,
    run_reference_case,
)


FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "forecast_reference"
MANIFEST = FIXTURE_DIR / "manifest.json"


def _expected(case_id: str, assertions: dict) -> dict:
    return {
        "case_id": case_id,
        "approval": {
            "status": APPROVED_STATUS,
            "source": "test-only",
            "approved_by": "test",
            "approved_at": "2026-08-20T00:00:00+00:00",
        },
        "assertions": assertions,
    }


def test_manifest_contains_five_pending_slots() -> None:
    manifest_path, entries = load_manifest(MANIFEST)
    assert manifest_path == MANIFEST.resolve()
    assert [entry["case_id"] for entry in entries] == [
        "case-01",
        "case-02",
        "case-03",
        "case-04",
        "case-05",
    ]
    cases = [load_reference_case(manifest_path, entry) for entry in entries]
    assert len(cases) == 5
    assert all(case.expected["approval"]["status"] == "pending" for case in cases)
    assert all(value is None for case in cases for value in case.expected["assertions"].values())


def test_pending_expected_never_passes_and_generated_output_is_separate() -> None:
    manifest_path, entries = load_manifest(MANIFEST)
    case = load_reference_case(manifest_path, entries[0])
    actual = run_reference_case(case)
    comparison = compare_reference(actual, case.expected)
    assert comparison == ReferenceComparison(
        approved=False,
        passed=False,
        missing_expected=("$.status", "$.forecast_mode", "$.potential_ratio", "$.document"),
        differences=(),
    )
    assert actual["case_id"] == case.case_id
    assert case.expected["assertions"]["$.document"] is None


def test_approved_numeric_and_nested_values_pass_with_tolerance() -> None:
    actual = {
        "case_id": "synthetic",
        "status": "SUCCESS",
        "forecast_mode": "full",
        "potential_ratio": 1.0000004,
        "document": {
            "baseline": {
                "realistic": {"monthly_organic_traffic": [100.0, 200.0000004]}
            }
        },
    }
    expected = _expected(
        "synthetic",
        {
            "$.status": "SUCCESS",
            "$.forecast_mode": "full",
            "$.potential_ratio": 1.0,
            "$.document.baseline.realistic.monthly_organic_traffic": [100.0, 200.0],
        },
    )
    comparison = compare_reference(actual, expected, abs_tol=1e-6, rel_tol=1e-9)
    assert comparison.approved
    assert comparison.passed
    assert not comparison.differences


def test_numeric_difference_reports_json_path_and_delta() -> None:
    actual = {"status": "SUCCESS", "potential_ratio": 1.25}
    expected = _expected(
        "synthetic",
        {"$.status": "SUCCESS", "$.potential_ratio": 1.0},
    )
    comparison = compare_reference(actual, expected)
    assert comparison.approved
    assert not comparison.passed
    assert len(comparison.differences) == 1
    difference = comparison.differences[0]
    assert difference.path == "$.potential_ratio"
    assert difference.expected == 1.0
    assert difference.actual == 1.25
    assert difference.delta == pytest.approx(0.25)


def test_expected_null_marker_is_distinct_from_pending_blank() -> None:
    expected = _expected(
        "synthetic",
        {"$.forecast_mode": {"expected_null": True}},
    )
    assert compare_reference({"forecast_mode": None}, expected).passed
    comparison = compare_reference({"forecast_mode": "full"}, expected)
    assert not comparison.passed
    assert comparison.differences[0].path == "$.forecast_mode"


def test_missing_path_reports_expected_value_with_none_actual() -> None:
    expected = _expected("synthetic", {"$.document.missing.value": 7})
    comparison = compare_reference({"document": {}}, expected)
    assert comparison.differences == (
        Difference("$.document.missing.value", 7, None),
    )


def test_nested_mapping_children_preserve_paths_and_insertion_order() -> None:
    actual = {"payload": {"present": {"value": 2}}}
    expected = _expected(
        "synthetic",
        {
            "$.payload": {
                "missing": 1,
                "present": {"value": 1},
                "odd-key": {"nested": 3},
            }
        },
    )
    comparison = compare_reference(actual, expected)
    assert comparison.differences == (
        Difference("$.payload.missing", 1, None),
        Difference("$.payload.present.value", 1, 2, 1.0),
        Difference('$.payload["odd-key"]', {"nested": 3}, None),
    )


def test_sequence_length_precedes_nested_child_differences_in_index_order() -> None:
    actual = {
        "items": [
            {"value": 9},
            {"nested": {}},
        ]
    }
    expected = _expected(
        "synthetic",
        {
            "$.items": [
                {"value": 1},
                {"nested": {"x": 2}},
                {"tail": 3},
            ]
        },
    )
    comparison = compare_reference(actual, expected)
    assert comparison.differences == (
        Difference("$.items.length", 3, 2),
        Difference("$.items[0].value", 1, 9, 8.0),
        Difference("$.items[1].nested.x", 2, None),
    )


def test_bool_values_do_not_receive_numeric_tolerance() -> None:
    expected = _expected("synthetic", {"$.flag": True})
    comparison = compare_reference(
        {"flag": 1.0000004},
        expected,
        abs_tol=1e-3,
        rel_tol=1e-3,
    )
    assert comparison.differences == (
        Difference("$.flag", True, 1.0000004),
    )
    assert comparison.differences[0].delta is None


def test_non_finite_numbers_fall_through_to_exact_equality() -> None:
    positive_inf = float("inf")
    assert compare_reference(
        {"value": positive_inf},
        _expected("synthetic", {"$.value": positive_inf}),
    ).passed

    mismatch = compare_reference(
        {"value": float("-inf")},
        _expected("synthetic", {"$.value": positive_inf}),
    )
    assert mismatch.differences == (
        Difference("$.value", positive_inf, float("-inf")),
    )
    assert mismatch.differences[0].delta is None

    nan_mismatch = compare_reference(
        {"value": float("nan")},
        _expected("synthetic", {"$.value": float("nan")}),
    )
    assert len(nan_mismatch.differences) == 1
    assert nan_mismatch.differences[0].path == "$.value"
    assert nan_mismatch.differences[0].delta is None


def test_negative_tolerance_error_precedes_expected_document_validation() -> None:
    with pytest.raises(ReferenceError) as exc_info:
        compare_reference({}, {}, abs_tol=-1.0)
    assert str(exc_info.value) == "comparison tolerances must be non-negative"

    with pytest.raises(ReferenceError) as exc_info:
        compare_reference({}, {}, rel_tol=-1.0)
    assert str(exc_info.value) == "comparison tolerances must be non-negative"


def test_json_path_reader_supports_objects_and_arrays() -> None:
    document = {"a": {"items": [{"value": 7}]}, "odd-key": {"x": True}}
    assert json_path_get(document, "$.a.items[0].value") == 7
    assert json_path_get(document, '$["odd-key"].x') is True
    assert json_path_get(document, "$.a.items[1].value") != 7
    assert json_path_get(document, "$.missing") != 7


def test_json_path_reader_preserves_unicode_and_json_escaped_keys() -> None:
    escaped_key = 'quote"slash\\'
    document = {
        "данные_1": {"value": 5},
        "ключ": {escaped_key: {"value": 7}},
    }
    escaped_path = f'$["ключ"][{json.dumps(escaped_key, ensure_ascii=False)}].value'
    assert json_path_get(document, "$.данные_1.value") == 5
    assert json_path_get(document, escaped_path) == 7


def test_array_indexes_and_non_array_sequences_keep_missing_behavior() -> None:
    assert json_path_get(["zero"], "$[0]") == "zero"

    expected = _expected(
        "synthetic",
        {
            "$.items[2]": "missing-index",
            "$.text[0]": "not-an-array",
            "$.bytes[0]": "not-an-array",
        },
    )
    comparison = compare_reference(
        {"items": ["zero"], "text": "abc", "bytes": b"abc"},
        expected,
    )
    assert comparison.differences == (
        Difference("$.items[2]", "missing-index", None),
        Difference("$.text[0]", "not-an-array", None),
        Difference("$.bytes[0]", "not-an-array", None),
    )


@pytest.mark.parametrize(
    "path",
    [
        "",
        "document.value",
        "$.",
        "$[",
        "$[-1]",
        "$[true]",
        '$["a]b"]',
    ],
)
def test_malformed_json_paths_raise_exact_reference_error(path: str) -> None:
    with pytest.raises(ReferenceError) as exc_info:
        json_path_get({}, path)
    assert str(exc_info.value) == f"invalid JSONPath: {path!r}"


def test_cli_returns_two_for_unapproved_cases_and_writes_only_actuals(tmp_path: Path) -> None:
    actual_dir = tmp_path / "actual"
    code = main(
        [
            "--manifest",
            str(MANIFEST),
            "--case",
            "case-01",
            "--actual-dir",
            str(actual_dir),
        ]
    )
    assert code == 2
    generated = actual_dir / "case-01.json"
    assert generated.exists()
    assert json.loads(generated.read_text(encoding="utf-8"))["case_id"] == "case-01"
    assert json.loads(
        (FIXTURE_DIR / "cases" / "case-01" / "expected.json").read_text(encoding="utf-8")
    )["approval"]["status"] == "pending"


def test_harness_does_not_open_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_socket(*args: object, **kwargs: object) -> None:
        raise AssertionError("reference harness attempted a socket")

    monkeypatch.setattr(socket, "socket", fail_socket)
    manifest_path, entries = load_manifest(MANIFEST)
    actual = run_reference_case(load_reference_case(manifest_path, entries[1]))
    assert actual["case_id"] == "case-02"
