"""Offline harness for customer-supplied forecast reference calculations.

This module deliberately keeps reference expectations outside the forecast
producer.  A generated result is evidence for review, never an acceptance
oracle.  The five checked-in cases are pending slots until the customer
supplies the inputs and approves the expected values.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from linkscope.modules.forecast import ForecastSettings, ForecastResult, run_forecast


DEFAULT_ABS_TOL = 1e-6
DEFAULT_REL_TOL = 1e-9
EXPECTED_NULL_MARKER = "expected_null"
PENDING_STATUS = "pending"
APPROVED_STATUS = "approved"
REQUIRED_CASE_COUNT = 5
_MISSING = object()


class ReferenceError(ValueError):
    """Invalid manifest, case, or expected-result document."""


class ReferenceInputPending(ReferenceError):
    """The customer has not supplied the input for a pending case slot."""


@dataclass(frozen=True)
class ReferenceCase:
    """One deterministic forecast invocation and its separate expectation."""

    case_id: str
    input_path: Path
    expected_path: Path
    analysis: Mapping[str, Any]
    tariffs: Mapping[str, Any]
    settings: Mapping[str, Any]
    expected: Mapping[str, Any]


@dataclass(frozen=True)
class Difference:
    """A single JSONPath mismatch in a reference comparison."""

    path: str
    expected: Any
    actual: Any
    delta: float | None = None


@dataclass(frozen=True)
class ReferenceComparison:
    """Comparison result; pending approval is never a passing result."""

    approved: bool
    passed: bool
    missing_expected: tuple[str, ...] = ()
    differences: tuple[Difference, ...] = ()

    @property
    def unapproved(self) -> bool:
        return not self.approved


def load_manifest(path: str | Path) -> tuple[Path, tuple[dict[str, Any], ...]]:
    """Load the five-slot manifest and resolve paths relative to it."""
    manifest_path = Path(path).resolve()
    payload = _read_object(manifest_path)
    if payload.get("schema_version") != "1.0":
        raise ReferenceError("manifest schema_version must be 1.0")
    entries = payload.get("cases")
    if not isinstance(entries, list) or len(entries) != REQUIRED_CASE_COUNT:
        raise ReferenceError(f"manifest must contain exactly {REQUIRED_CASE_COUNT} cases")
    resolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ReferenceError("manifest cases must be objects")
        case_id = _nonempty_text(entry.get("case_id"), "case_id")
        if case_id in seen:
            raise ReferenceError(f"duplicate case_id: {case_id}")
        seen.add(case_id)
        input_ref = _nonempty_text(entry.get("input"), f"{case_id}.input")
        expected_ref = _nonempty_text(entry.get("expected"), f"{case_id}.expected")
        resolved.append(
            {
                "case_id": case_id,
                "input": _resolve_child(manifest_path.parent, input_ref),
                "expected": _resolve_child(manifest_path.parent, expected_ref),
            }
        )
    return manifest_path, tuple(resolved)


def load_reference_case(
    manifest_path: str | Path,
    entry: Mapping[str, Any],
) -> ReferenceCase:
    """Load one case without filling any missing expected value."""
    case_id = _nonempty_text(entry.get("case_id"), "case_id")
    input_path = Path(entry["input"])
    expected_path = Path(entry["expected"])
    input_payload = _read_object(input_path)
    if input_payload.get("case_id") != case_id:
        raise ReferenceError(f"{case_id}: input case_id does not match manifest")
    if input_payload.get("status") == "pending_customer_input":
        raise ReferenceInputPending(f"{case_id}: customer input is still pending")
    analysis = input_payload.get("analysis")
    tariffs = input_payload.get("tariffs")
    settings = input_payload.get("settings")
    if not isinstance(analysis, Mapping):
        raise ReferenceError(f"{case_id}: analysis must be an object")
    if not isinstance(tariffs, Mapping):
        raise ReferenceError(f"{case_id}: tariffs must be an object")
    if not isinstance(settings, Mapping):
        raise ReferenceError(f"{case_id}: settings must be an object")
    expected = _read_object(expected_path)
    if expected.get("case_id") != case_id:
        raise ReferenceError(f"{case_id}: expected case_id does not match manifest")
    _validate_expected(expected, case_id)
    return ReferenceCase(
        case_id=case_id,
        input_path=input_path,
        expected_path=expected_path,
        analysis=analysis,
        tariffs=tariffs,
        settings=settings,
        expected=expected,
    )


def run_reference_case(case: ReferenceCase) -> dict[str, Any]:
    """Run a case and capture public result fields in a comparison document."""
    try:
        settings = ForecastSettings(**dict(case.settings))
    except TypeError as exc:
        raise ReferenceError(f"{case.case_id}: invalid ForecastSettings: {exc}") from exc
    result = run_forecast(case.analysis, case.tariffs, settings)
    return capture_result(case.case_id, result)


def capture_result(case_id: str, result: ForecastResult) -> dict[str, Any]:
    """Serialize a ForecastResult without changing forecast.json."""
    return {
        "case_id": case_id,
        "status": result.status.value,
        "forecast_mode": result.forecast_mode,
        "potential_ratio": result.potential_ratio,
        "diagnostics": [item.as_dict() for item in result.diagnostics],
        "error": result.error,
        "document": result.document,
    }


def compare_reference(
    actual: Mapping[str, Any],
    expected: Mapping[str, Any],
    *,
    abs_tol: float = DEFAULT_ABS_TOL,
    rel_tol: float = DEFAULT_REL_TOL,
) -> ReferenceComparison:
    """Compare approved JSONPath assertions and reject blank expectations."""
    if abs_tol < 0 or rel_tol < 0:
        raise ReferenceError("comparison tolerances must be non-negative")
    _validate_expected(expected, str(expected.get("case_id") or "case"))
    approval = expected["approval"]
    approved = approval.get("status") == APPROVED_STATUS
    assertions = expected["assertions"]
    missing = tuple(
        path for path, value in assertions.items() if _is_blank_expected(value)
    )
    if not approved:
        return ReferenceComparison(
            approved=False,
            passed=False,
            missing_expected=missing or ("$.approval.status",),
        )
    if missing:
        return ReferenceComparison(
            approved=False,
            passed=False,
            missing_expected=missing,
        )
    differences: list[Difference] = []
    for path, expected_value in assertions.items():
        actual_value = json_path_get(actual, path)
        if actual_value is _MISSING:
            differences.append(Difference(path, expected_value, None))
            continue
        differences.extend(
            _compare_value(path, expected_value, actual_value, abs_tol, rel_tol)
        )
    return ReferenceComparison(
        approved=True,
        passed=not differences,
        differences=tuple(differences),
    )


def json_path_get(document: Any, path: str) -> Any:
    """Read a small deterministic JSONPath subset rooted at ``$``."""
    tokens = _parse_json_path(path)
    current = document
    for token in tokens:
        if isinstance(token, int):
            if not isinstance(current, Sequence) or isinstance(current, (str, bytes)):
                return _MISSING
            if token < 0 or token >= len(current):
                return _MISSING
            current = current[token]
        else:
            if not isinstance(current, Mapping) or token not in current:
                return _MISSING
            current = current[token]
    return current


def _compare_value(
    path: str,
    expected: Any,
    actual: Any,
    abs_tol: float,
    rel_tol: float,
) -> list[Difference]:
    if isinstance(expected, Mapping) and expected.get(EXPECTED_NULL_MARKER) is True:
        return [] if actual is None else [Difference(path, None, actual)]
    if _is_number(expected) and _is_number(actual):
        numeric = _compare_numbers(path, expected, actual, abs_tol, rel_tol)
        if numeric is not None:
            return numeric
    if isinstance(expected, Mapping):
        return _compare_mapping(path, expected, actual, abs_tol, rel_tol)
    if isinstance(expected, list):
        return _compare_sequence(path, expected, actual, abs_tol, rel_tol)
    return [] if expected == actual else [Difference(path, expected, actual)]


def _compare_numbers(
    path: str,
    expected: int | float,
    actual: int | float,
    abs_tol: float,
    rel_tol: float,
) -> list[Difference] | None:
    expected_number = float(expected)
    actual_number = float(actual)
    if not math.isfinite(expected_number) or not math.isfinite(actual_number):
        return None
    if math.isclose(actual_number, expected_number, rel_tol=rel_tol, abs_tol=abs_tol):
        return []
    return [Difference(path, expected, actual, actual_number - expected_number)]


def _compare_mapping(
    path: str,
    expected: Mapping[Any, Any],
    actual: Any,
    abs_tol: float,
    rel_tol: float,
) -> list[Difference]:
    if not isinstance(actual, Mapping):
        return [Difference(path, expected, actual)]
    differences: list[Difference] = []
    for key, child in expected.items():
        child_path = _append_key(path, str(key))
        if key not in actual:
            differences.append(Difference(child_path, child, None))
        else:
            differences.extend(
                _compare_value(child_path, child, actual[key], abs_tol, rel_tol)
            )
    return differences


def _compare_sequence(
    path: str,
    expected: list[Any],
    actual: Any,
    abs_tol: float,
    rel_tol: float,
) -> list[Difference]:
    if not isinstance(actual, Sequence) or isinstance(actual, (str, bytes)):
        return [Difference(path, expected, actual)]
    differences: list[Difference] = []
    if len(expected) != len(actual):
        differences.append(Difference(path + ".length", len(expected), len(actual)))
    for index, child in enumerate(expected[: len(actual)]):
        differences.extend(
            _compare_value(f"{path}[{index}]", child, actual[index], abs_tol, rel_tol)
        )
    return differences


def _validate_expected(expected: Mapping[str, Any], case_id: str) -> None:
    if expected.get("case_id") != case_id:
        raise ReferenceError(f"{case_id}: expected case_id is invalid")
    approval = expected.get("approval")
    if not isinstance(approval, Mapping) or approval.get("status") not in {
        PENDING_STATUS,
        APPROVED_STATUS,
    }:
        raise ReferenceError(f"{case_id}: approval.status must be pending or approved")
    assertions = expected.get("assertions")
    if not isinstance(assertions, Mapping) or not assertions:
        raise ReferenceError(f"{case_id}: assertions must be a non-empty object")
    for path in assertions:
        _parse_json_path(str(path))


def _is_blank_expected(value: Any) -> bool:
    return value is None


def _read_object(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ReferenceError(f"cannot read JSON: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ReferenceError(f"invalid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise ReferenceError(f"JSON object required: {path}")
    return payload


def _resolve_child(base: Path, reference: str) -> Path:
    resolved = (base / reference).resolve()
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise ReferenceError(f"manifest path escapes its directory: {reference}") from exc
    return resolved


def _nonempty_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReferenceError(f"{field} must be a non-empty string")
    return value.strip()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _append_key(path: str, key: str) -> str:
    if key.isidentifier():
        return f"{path}.{key}"
    return f"{path}[{json.dumps(key, ensure_ascii=False)}]"


def _parse_json_path(path: str) -> tuple[str | int, ...]:
    if not isinstance(path, str) or not path.startswith("$"):
        raise ReferenceError(f"invalid JSONPath: {path!r}")
    tokens: list[str | int] = []
    index = 1
    while index < len(path):
        if path[index] == ".":
            token, index = _read_dot_token(path, index)
        elif path[index] == "[":
            token, index = _read_bracket_token(path, index)
        else:
            raise ReferenceError(f"invalid JSONPath: {path!r}")
        tokens.append(token)
    return tuple(tokens)


def _read_dot_token(path: str, index: int) -> tuple[str, int]:
    start = index + 1
    end = start
    while end < len(path) and (path[end].isalnum() or path[end] == "_"):
        end += 1
    if end == start:
        raise ReferenceError(f"invalid JSONPath: {path!r}")
    return path[start:end], end


def _read_bracket_token(path: str, index: int) -> tuple[str | int, int]:
    end = path.find("]", index + 1)
    if end < 0:
        raise ReferenceError(f"invalid JSONPath: {path!r}")
    raw = path[index + 1 : end]
    if raw.isdigit():
        return int(raw), end + 1
    try:
        key = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReferenceError(f"invalid JSONPath: {path!r}") from exc
    if not isinstance(key, str):
        raise ReferenceError(f"invalid JSONPath: {path!r}")
    return key, end + 1


def _format_difference(item: Difference) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": item.path,
        "expected": item.expected,
        "actual": item.actual,
    }
    if item.delta is not None:
        result["delta"] = item.delta
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m linkscope.forecast.reference",
        description="Compare offline forecast runs with approved customer references.",
    )
    parser.add_argument("--manifest", required=True, help="Five-case reference manifest")
    parser.add_argument("--case", default="all", help="Case id or all")
    parser.add_argument("--actual-dir", default=None, help="Optional directory for generated output")
    parser.add_argument("--abs-tol", type=float, default=DEFAULT_ABS_TOL)
    parser.add_argument("--rel-tol", type=float, default=DEFAULT_REL_TOL)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        manifest_path, entries = load_manifest(args.manifest)
        selected = entries if args.case == "all" else tuple(
            entry for entry in entries if entry["case_id"] == args.case
        )
        if not selected:
            raise ReferenceError(f"unknown case: {args.case}")
        actual_dir = Path(args.actual_dir).resolve() if args.actual_dir else None
        if actual_dir is not None:
            actual_dir.mkdir(parents=True, exist_ok=True)
        summaries: list[dict[str, Any]] = []
        exit_code = 0
        for entry in selected:
            try:
                case = load_reference_case(manifest_path, entry)
                actual = run_reference_case(case)
                if actual_dir is not None:
                    output_path = actual_dir / f"{case.case_id}.json"
                    output_path.write_text(
                        json.dumps(actual, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )
                comparison = compare_reference(
                    actual,
                    case.expected,
                    abs_tol=args.abs_tol,
                    rel_tol=args.rel_tol,
                )
                summary = {
                    "case_id": case.case_id,
                    "status": "PASS" if comparison.passed else (
                        "UNAPPROVED" if comparison.unapproved else "FAIL"
                    ),
                    "missing_expected": list(comparison.missing_expected),
                    "differences": [_format_difference(item) for item in comparison.differences],
                }
                if comparison.unapproved:
                    exit_code = max(exit_code, 2)
                elif not comparison.passed:
                    exit_code = max(exit_code, 1)
            except ReferenceInputPending as exc:
                summary = {"case_id": entry["case_id"], "status": "UNAPPROVED", "error": str(exc)}
                exit_code = max(exit_code, 2)
            except ReferenceError as exc:
                summary = {"case_id": entry["case_id"], "status": "ERROR", "error": str(exc)}
                exit_code = max(exit_code, 1)
            summaries.append(summary)
        payload = {"manifest": str(manifest_path), "cases": summaries}
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return exit_code
    except ReferenceError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "APPROVED_STATUS",
    "DEFAULT_ABS_TOL",
    "DEFAULT_REL_TOL",
    "Difference",
    "ReferenceCase",
    "ReferenceComparison",
    "ReferenceError",
    "ReferenceInputPending",
    "capture_result",
    "compare_reference",
    "json_path_get",
    "load_manifest",
    "load_reference_case",
    "main",
    "run_reference_case",
]
