"""Load and compare offline control-project evidence without running the pipeline."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from jsonschema import Draft202012Validator

from linkscope.forecast.reference import ReferenceError as ForecastReferenceError
from linkscope.forecast.reference import compare_reference

from .automatic import automatic_checks
from .classifier_metrics import (
    ClassifierEvidence,
    bundle_classifier_checks,
)
from .models import BundleResult, CaseResult, OverallStatus
from .validation import FORMAT_CHECKER


ROOT = Path(__file__).resolve().parents[2]
CONTROL_SCHEMA = ROOT / "design" / "schemas" / "control-project.schema.json"
ORACLE_SCHEMA = ROOT / "design" / "schemas" / "acceptance-oracle.schema.json"
FORMAL_PROJECT_COUNT = 10
EXACT_ABS_TOL = 1e-6
EXACT_REL_TOL = 1e-9
DOCUMENT_FILES = {
    "raw": "raw.json",
    "classified": "classified.json",
    "analysis": "analysis.json",
    "tariffs": "tariffs.json",
    "forecast": "forecast.json",
    "plan": "plan.json",
    "manifest": "run-manifest.json",
}


class AcceptanceBundleError(ValueError):
    """Invalid control bundle or unsafe path."""


def _reject_nonfinite_json(token: str) -> None:
    raise ValueError(f"non-finite JSON number is forbidden: {token}")


def _read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=_reject_nonfinite_json,
        )
    except (OSError, UnicodeError, ValueError) as exc:
        raise AcceptanceBundleError(f"cannot read JSON object {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise AcceptanceBundleError(f"JSON root must be an object: {path}")
    return value


def _resolve_child(base: Path, reference: str) -> Path:
    resolved = (base / reference).resolve()
    try:
        resolved.relative_to(base.resolve())
    except ValueError as exc:
        raise AcceptanceBundleError(f"bundle path escapes its directory: {reference}") from exc
    return resolved


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise AcceptanceBundleError(f"cannot hash {path}: {exc}") from exc
    return digest.hexdigest()


def load_bundle(path: str | Path) -> tuple[Path, dict[str, Any]]:
    """Load the versioned manifest and validate its published schema."""

    manifest_path = Path(path).resolve()
    payload = _read_object(manifest_path)
    schema = _read_object(CONTROL_SCHEMA)
    errors = sorted(
        Draft202012Validator(schema, format_checker=FORMAT_CHECKER).iter_errors(payload),
        key=lambda item: list(item.absolute_path),
    )
    if errors:
        first = errors[0]
        location = ".".join(str(part) for part in first.absolute_path) or "$"
        raise AcceptanceBundleError(f"manifest schema error at {location}: {first.message}")
    seen_projects: set[str] = set()
    seen_clients: set[str] = set()
    for case in payload["cases"]:
        project_id = case["project_id"]
        client = case["client_domain"].lower()
        competitors = [str(value).lower() for value in case["competitors_used"]]
        if project_id in seen_projects:
            raise AcceptanceBundleError(f"duplicate project_id: {project_id}")
        if client in seen_clients:
            raise AcceptanceBundleError(f"duplicate client_domain: {client}")
        if len(competitors) != len(set(competitors)):
            raise AcceptanceBundleError(f"{project_id}: duplicate competitor domain")
        if client in competitors:
            raise AcceptanceBundleError(f"{project_id}: client appears among competitors")
        seen_projects.add(project_id)
        seen_clients.add(client)
        for component in ("inputs", "oracle"):
            _resolve_child(manifest_path.parent, case[component]["path"])
    return manifest_path, payload


def _load_oracle(path: Path) -> dict[str, Any]:
    payload = _read_object(path)
    schema = _read_object(ORACLE_SCHEMA)
    errors = sorted(
        Draft202012Validator(schema, format_checker=FORMAT_CHECKER).iter_errors(payload),
        key=lambda item: list(item.absolute_path),
    )
    if errors:
        first = errors[0]
        location = ".".join(str(part) for part in first.absolute_path) or "$"
        raise AcceptanceBundleError(f"oracle schema error at {location}: {first.message}")
    return payload


def _integrity(
    base: Path,
    case: Mapping[str, Any],
) -> tuple[dict[str, Path], list[str], list[str]]:
    paths: dict[str, Path] = {}
    missing: list[str] = []
    errors: list[str] = []
    for component in ("inputs", "oracle"):
        item = case[component]
        path = _resolve_child(base, item["path"])
        paths[component] = path
        if not path.is_file():
            missing.append(component)
            continue
        if _sha256(path) != item["sha256"]:
            errors.append(f"{component} sha256 mismatch")
    return paths, missing, errors


def _actual_documents(actual_root: Path, project_id: str) -> dict[str, Any]:
    project_root = _actual_project_root(actual_root, project_id)
    documents: dict[str, Any] = {}
    for name, filename in DOCUMENT_FILES.items():
        path = project_root / filename
        if path.is_file():
            documents[name] = _read_object(path)
    return documents


def _actual_project_root(actual_root: Path, project_id: str) -> Path:
    project_root = (actual_root / project_id).resolve()
    try:
        project_root.relative_to(actual_root.resolve())
    except ValueError as exc:
        raise AcceptanceBundleError(f"actual project path escapes root: {project_id}") from exc
    return project_root


def _tolerance(check: Mapping[str, Any]) -> tuple[float, float, dict[str, Any], bool]:
    tolerance_class = check.get("comparison_class", "exact")
    if tolerance_class == "exact":
        return (
            EXACT_ABS_TOL,
            EXACT_REL_TOL,
            {
                "class": "deterministic_exact",
                "value": 0,
                "authority": "contract",
                "decision": None,
            },
            True,
        )
    supplied = check.get("tolerance")
    if not isinstance(supplied, Mapping):
        return (
            EXACT_ABS_TOL,
            EXACT_REL_TOL,
            {
                "class": tolerance_class,
                "value": None,
                "authority": "none",
                "decision": None,
            },
            False,
        )
    value = supplied.get("value")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        raise AcceptanceBundleError(f"invalid tolerance value for {check.get('id')}")
    authority = str(supplied.get("authority") or "none")
    return (
        EXACT_ABS_TOL,
        float(value),
        {
            "class": tolerance_class,
            "value": float(value),
            "authority": authority,
            "decision": supplied.get("decision"),
        },
        False,
    )


def _difference_dict(item: Any, *, document: str) -> dict[str, Any]:
    return {
        "path": f"{document}:{item.path}",
        "expected": item.expected,
        "actual": item.actual,
        "delta": item.delta,
    }


@dataclass(frozen=True)
class _CheckComparison:
    check: dict[str, Any]
    missing_expected: str | None
    differences: tuple[dict[str, Any], ...]
    tolerance: dict[str, Any]
    unapproved: bool


def _actual_differences(
    *,
    document_name: str,
    path: str,
    check_id: str,
    expected: Any,
    documents: Mapping[str, Any],
    abs_tol: float,
    rel_tol: float,
) -> tuple[dict[str, Any], ...]:
    actual_document = documents.get(document_name)
    if actual_document is None:
        return (
            {
                "path": f"{document_name}:{path}",
                "expected": expected,
                "actual": None,
                "delta": None,
            },
        )
    synthetic_expected = {
        "case_id": check_id,
        "approval": {
            "status": "approved",
            "source": "acceptance-comparison",
            "approved_by": "comparison-engine",
            "approved_at": "1970-01-01T00:00:00Z",
        },
        "assertions": {path: expected},
    }
    try:
        comparison = compare_reference(
            {"case_id": check_id, **dict(actual_document)},
            synthetic_expected,
            abs_tol=abs_tol,
            rel_tol=rel_tol,
        )
    except (ForecastReferenceError, ArithmeticError, ValueError) as exc:
        raise AcceptanceBundleError(f"invalid oracle check {check_id}: {exc}") from exc
    return tuple(_difference_dict(item, document=document_name) for item in comparison.differences)


def _compare_one_check(
    check: Mapping[str, Any],
    documents: Mapping[str, Any],
) -> _CheckComparison:
    check_id = str(check.get("id") or "")
    document_name = str(check.get("document") or "")
    path = str(check.get("path") or "")
    if not check_id or document_name not in DOCUMENT_FILES or not path:
        raise AcceptanceBundleError("oracle check id, document and path are required")
    expected = check.get("expected")
    abs_tol, rel_tol, tolerance, tolerance_approved = _tolerance(check)
    approved = (
        check.get("approval_status", "pending") == "approved"
        and tolerance_approved
        and expected is not None
    )
    differences = _actual_differences(
        document_name=document_name,
        path=path,
        check_id=check_id,
        expected=expected,
        documents=documents,
        abs_tol=abs_tol,
        rel_tol=rel_tol,
    )
    status = "FAIL" if differences and approved else "PASS" if approved else "UNAPPROVED"
    return _CheckComparison(
        check={
            "id": check_id,
            "group": str(check.get("group") or "unspecified"),
            "status": status,
            "blocking": True,
        },
        missing_expected=check_id if expected is None else None,
        differences=differences,
        tolerance=tolerance,
        unapproved=not approved,
    )


def _expert_check(review: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    if not review.get("id"):
        raise AcceptanceBundleError("expert review id is required")
    state = str(review.get("status") or "pending")
    status = "FAIL" if state == "rejected" else "PASS" if state == "approved" else "UNAPPROVED"
    return {
        "id": str(review["id"]),
        "group": "expert",
        "status": status,
        "blocking": True,
    }, status == "UNAPPROVED"


def _compare_checks(
    oracle: Mapping[str, Any],
    documents: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]], list[dict[str, Any]], bool]:
    checks_out: list[dict[str, Any]] = []
    missing_expected: list[str] = []
    differences: list[dict[str, Any]] = []
    tolerances: list[dict[str, Any]] = []
    has_unapproved = False
    checks = oracle.get("checks")
    if not isinstance(checks, list):
        raise AcceptanceBundleError("oracle.checks must be an array")
    for check in checks:
        if not isinstance(check, Mapping):
            raise AcceptanceBundleError("oracle check must be an object")
        result = _compare_one_check(check, documents)
        checks_out.append(result.check)
        differences.extend(result.differences)
        tolerances.append(result.tolerance)
        has_unapproved = has_unapproved or result.unapproved
        if result.missing_expected is not None:
            missing_expected.append(result.missing_expected)
    for review in oracle.get("expert_reviews", []):
        if not isinstance(review, Mapping):
            raise AcceptanceBundleError("expert review must be an object")
        result, unapproved = _expert_check(review)
        checks_out.append(result)
        has_unapproved = has_unapproved or unapproved
    return checks_out, missing_expected, differences, tolerances, has_unapproved


def _competitor_overlap(case: Mapping[str, Any], documents: Mapping[str, Any]) -> float | None:
    manifest = documents.get("manifest")
    if not isinstance(manifest, Mapping):
        return None
    actual = manifest.get("competitors")
    if not isinstance(actual, Sequence) or isinstance(actual, (str, bytes)):
        return None
    expected_set = {str(value).lower() for value in case["competitors_used"]}
    actual_set = {str(value).lower() for value in actual}
    union = expected_set | actual_set
    return len(expected_set & actual_set) / len(union) if union else 1.0


def _fixed_input_check(input_path: Path, project_root: Path) -> dict[str, Any]:
    actual_raw = project_root / "raw.json"
    matches = actual_raw.is_file() and _sha256(actual_raw) == _sha256(input_path)
    return {
        "id": "evidence:fixed-raw-binding",
        "group": "evidence",
        "status": "PASS" if matches else "FAIL",
        "blocking": True,
    }


def _case_result(case: Mapping[str, Any], base: Path, actual_root: Path) -> CaseResult:
    project_id = str(case["project_id"])
    try:
        paths, missing, integrity_errors = _integrity(base, case)
        if integrity_errors:
            return CaseResult(
                project_id=project_id,
                status=OverallStatus.ERROR,
                missing_components=tuple(missing),
                error="; ".join(integrity_errors),
            )
        if missing:
            return CaseResult(
                project_id=project_id,
                status=OverallStatus.UNAPPROVED,
                missing_components=tuple(missing),
            )
        oracle = _load_oracle(paths["oracle"])
        documents = _actual_documents(actual_root, project_id)
        project_root = _actual_project_root(actual_root, project_id)
        checks = [_fixed_input_check(paths["inputs"], project_root)]
        manual_checks, missing_expected, differences, tolerances, unapproved = _compare_checks(
            oracle, documents
        )
        checks.extend(manual_checks)
        checks.extend(
            automatic_checks(
                project_root,
                documents,
            )
        )
        unapproved = unapproved or any(
            item.get("blocking", True) and item["status"] in {"UNAPPROVED", "NOT_MEASURED"}
            for item in checks
        )
        manifest_approval = case["oracle"]["approval"]["status"]
        if manifest_approval != "approved":
            unapproved = True
        has_fail = any(item.get("blocking", True) and item["status"] == "FAIL" for item in checks)
        status = (
            OverallStatus.FAIL
            if has_fail
            else OverallStatus.UNAPPROVED
            if unapproved or missing_expected
            else OverallStatus.PASS
        )
        return CaseResult(
            project_id=project_id,
            status=status,
            missing_expected=tuple(missing_expected),
            differences=tuple(differences),
            tolerances=tuple(tolerances),
            competitor_overlap_ratio=_competitor_overlap(case, documents),
            checks=tuple(checks),
        )
    except AcceptanceBundleError as exc:
        return CaseResult(project_id=project_id, status=OverallStatus.ERROR, error=str(exc))


def _classifier_evidence(
    manifest: Mapping[str, Any],
    base: Path,
    actual_root: Path,
) -> tuple[ClassifierEvidence, ...]:
    evidence: list[ClassifierEvidence] = []
    for case in manifest["cases"]:
        try:
            paths, missing, errors = _integrity(base, case)
            if missing or errors:
                continue
            oracle = _load_oracle(paths["oracle"])
            documents = _actual_documents(actual_root, str(case["project_id"]))
            classified = documents.get("classified")
            if isinstance(classified, Mapping):
                evidence.append(
                    ClassifierEvidence(
                        project_id=str(case["project_id"]),
                        document=classified,
                        oracle=oracle,
                    )
                )
        except AcceptanceBundleError:
            continue
    return tuple(evidence)


def _overall(
    cases: Sequence[CaseResult],
    checks: Sequence[Mapping[str, Any]],
    *,
    intent: str,
    manifest: Mapping[str, Any],
) -> OverallStatus:
    if any(case.status is OverallStatus.ERROR for case in cases):
        return OverallStatus.ERROR
    if any(case.status is OverallStatus.FAIL for case in cases):
        return OverallStatus.FAIL
    if any(check.get("blocking", True) and check.get("status") == "FAIL" for check in checks):
        return OverallStatus.FAIL
    formal_shape = len(cases) == FORMAL_PROJECT_COUNT and all(
        case.get("mode") == "client" for case in manifest["cases"]
    )
    if (
        intent != "formal"
        or not formal_shape
        or any(case.status is OverallStatus.UNAPPROVED for case in cases)
        or any(
            check.get("blocking", True) and check.get("status") in {"UNAPPROVED", "NOT_MEASURED"}
            for check in checks
        )
    ):
        return OverallStatus.UNAPPROVED
    return OverallStatus.PASS


def verify_bundle(
    manifest_path: str | Path,
    actual_root: str | Path,
    *,
    intent: str,
) -> BundleResult:
    """Verify stage documents against supplied manual evidence without side effects."""

    if intent not in {"provisional", "formal"}:
        raise AcceptanceBundleError("intent must be provisional or formal")
    path, manifest = load_bundle(manifest_path)
    actual = Path(actual_root).resolve()
    cases = tuple(_case_result(case, path.parent, actual) for case in manifest["cases"])
    checks = tuple(bundle_classifier_checks(_classifier_evidence(manifest, path.parent, actual)))
    status = _overall(cases, checks, intent=intent, manifest=manifest)
    return BundleResult(
        manifest=str(path),
        manifest_sha256=_sha256(path),
        intent=intent,
        status=status,
        cases=cases,
        checks=checks,
    )
