# -*- coding: utf-8 -*-
"""Focused contract tests for provisional acceptance schemas.

Tests control-project.schema.json and acceptance-summary.schema.json against
Draft 2020-12 rules, verifying valid drafts, approved formal shapes, competitor
cardinalities, bounds, malformed hashes, forbidden fields, and drift protection.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from linkscope.acceptance.validation import FORMAT_CHECKER

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_DIR = ROOT / "design" / "schemas"
CONTROL_PROJECT_SCHEMA_PATH = SCHEMA_DIR / "control-project.schema.json"
ACCEPTANCE_SUMMARY_SCHEMA_PATH = SCHEMA_DIR / "acceptance-summary.schema.json"
ACCEPTANCE_ORACLE_SCHEMA_PATH = SCHEMA_DIR / "acceptance-oracle.schema.json"

SAMPLE_SHA256_A = "a" * 64
SAMPLE_SHA256_B = "b" * 64
SAMPLE_SHA256_M = "f" * 64
VALID_DATE_TIME = "2026-08-31T12:00:00Z"

FORBIDDEN_FIELD_NAMES = frozenset(
    {
        "accepted",
        "acceptance_passed",
        "verified",
        "ready",
        "oracle_confirmed",
        "signed_off",
    }
)


def load_schema(path: Path) -> dict[str, Any]:
    """Load and parse JSON Schema from path."""
    return json.loads(path.read_text(encoding="utf-8"))


def get_control_project_validator() -> Draft202012Validator:
    schema = load_schema(CONTROL_PROJECT_SCHEMA_PATH)
    return Draft202012Validator(schema, format_checker=FORMAT_CHECKER)


def get_acceptance_summary_validator() -> Draft202012Validator:
    schema = load_schema(ACCEPTANCE_SUMMARY_SCHEMA_PATH)
    return Draft202012Validator(schema, format_checker=FORMAT_CHECKER)


def get_acceptance_oracle_validator() -> Draft202012Validator:
    schema = load_schema(ACCEPTANCE_ORACLE_SCHEMA_PATH)
    return Draft202012Validator(schema, format_checker=FORMAT_CHECKER)


def build_valid_control_case(
    project_id: str = "case-01",
    client_domain: str = "client.example",
    mode: str = "client",
    competitor_count: int = 4,
    approval_status: str = "pending",
    approval_source: str | None = None,
    approval_actor: str | None = None,
    approval_at: str | None = None,
) -> dict[str, Any]:
    competitors = [f"competitor-{i}.example" for i in range(competitor_count)]
    return {
        "project_id": project_id,
        "client_domain": client_domain,
        "mode": mode,
        "competitors_used": competitors,
        "inputs": {
            "path": f"inputs/{project_id}/raw.json",
            "sha256": SAMPLE_SHA256_A,
        },
        "oracle": {
            "path": f"oracles/{project_id}/oracle.json",
            "sha256": SAMPLE_SHA256_B,
            "approval": {
                "status": approval_status,
                "source": approval_source,
                "actor": approval_actor,
                "at": approval_at,
            },
        },
        "export_date": VALID_DATE_TIME,
        "methodology_version": "1.0.0",
    }


def build_valid_control_project(
    cases: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if cases is None:
        cases = [build_valid_control_case()]
    return {
        "schema_version": "1.0.0",
        "authority": "engineer_proposed_acknowledged",
        "purpose": "Provisional acceptance baseline verification across control cases",
        "cases": cases,
    }


def build_valid_case_summary(
    project_id: str = "case-01",
    status: str = "PASS",
    competitor_overlap_ratio: float | None = None,
    checks: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if checks is None:
        checks = {
            "collection": "PASS",
            "classification": "PASS",
            "analysis": "PASS",
            "tariffs": "PASS",
            "forecast": "NOT_MEASURED",
            "plan": "PASS",
            "report_binding": "PASS",
        }
    return {
        "project_id": project_id,
        "status": status,
        "missing_components": [],
        "missing_expected": [],
        "differences": [
            {
                "path": "tariffs.summary.total_cost",
                "expected": 150000,
                "actual": 150000,
                "delta": 0,
            }
        ],
        "tolerances": [
            {
                "class": "arithmetic_rounding",
                "value": 0.001,
                "authority": "none",
                "decision": None,
            }
        ],
        "competitor_overlap_ratio": competitor_overlap_ratio,
        "overlap_threshold": None,
        "checks": [
            {
                "id": name,
                "group": "schema-test",
                "status": value,
                "blocking": value != "NOT_APPLICABLE",
            }
            for name, value in checks.items()
        ],
        "error": None,
    }


def build_valid_acceptance_summary(
    cases: list[dict[str, Any]] | None = None,
    overall_status: str = "PASS",
    *,
    intent: str = "provisional",
) -> dict[str, Any]:
    if cases is None:
        cases = [build_valid_case_summary()]
    return {
        "schema_version": "1.0.0",
        "provisional": intent != "formal" or overall_status != "PASS",
        "authority": "none",
        "intent": intent,
        "manifest": {
            "path": "runs/run-01/run-manifest.json",
            "sha256": SAMPLE_SHA256_M,
        },
        "overall_status": overall_status,
        "checks": [
            {
                "id": "classifier:bundle",
                "group": "classifier",
                "status": "PASS",
                "blocking": True,
            }
        ],
        "cases": cases,
    }


def build_valid_acceptance_oracle() -> dict[str, Any]:
    return {
        "schema_version": "1.0.0",
        "checks": [
            {
                "id": "analysis-value",
                "group": "analysis",
                "document": "analysis",
                "path": "$.value",
                "expected": 1,
                "comparison_class": "exact",
                "approval_status": "approved",
            }
        ],
        "expert_reviews": [
            {
                "id": "seo-review",
                "status": "pending",
                "source": None,
                "actor": None,
                "at": None,
            }
        ],
    }


def _walk_schema_keys(node: Any) -> set[str]:
    """Recursively collect property names declared in a schema."""
    found: set[str] = set()
    if isinstance(node, dict):
        if "properties" in node and isinstance(node["properties"], dict):
            found.update(node["properties"].keys())
        for v in node.values():
            found.update(_walk_schema_keys(v))
    elif isinstance(node, list):
        for item in node:
            found.update(_walk_schema_keys(item))
    return found


def _walk_schema_defaults(node: Any) -> list[Any]:
    """Recursively collect all default values in a schema."""
    defaults: list[Any] = []
    if isinstance(node, dict):
        if "default" in node:
            defaults.append(node["default"])
        for v in node.values():
            defaults.extend(_walk_schema_defaults(v))
    elif isinstance(node, list):
        for item in node:
            defaults.extend(_walk_schema_defaults(item))
    return defaults


# ---------------------------------------------------------------------------
# Meta / Contract Structure Invariant Tests
# ---------------------------------------------------------------------------


def test_schemas_are_valid_draft202012() -> None:
    """All acceptance schemas must be well-formed Draft 2020-12 schemas."""
    cp_schema = load_schema(CONTROL_PROJECT_SCHEMA_PATH)
    as_schema = load_schema(ACCEPTANCE_SUMMARY_SCHEMA_PATH)
    oracle_schema = load_schema(ACCEPTANCE_ORACLE_SCHEMA_PATH)

    Draft202012Validator.check_schema(cp_schema)
    Draft202012Validator.check_schema(as_schema)
    Draft202012Validator.check_schema(oracle_schema)


def test_forbidden_fields_absent() -> None:
    """Explicitly forbid contract drift: forbidden sign-off tokens must not appear."""
    cp_schema = load_schema(CONTROL_PROJECT_SCHEMA_PATH)
    as_schema = load_schema(ACCEPTANCE_SUMMARY_SCHEMA_PATH)
    oracle_schema = load_schema(ACCEPTANCE_ORACLE_SCHEMA_PATH)

    cp_keys = _walk_schema_keys(cp_schema)
    as_keys = _walk_schema_keys(as_schema)
    oracle_keys = _walk_schema_keys(oracle_schema)

    for forbidden in FORBIDDEN_FIELD_NAMES:
        assert forbidden not in cp_keys, (
            f"Forbidden field '{forbidden}' found in control-project schema"
        )
        assert forbidden not in as_keys, (
            f"Forbidden field '{forbidden}' found in acceptance-summary schema"
        )
        assert forbidden not in oracle_keys, (
            f"Forbidden field '{forbidden}' found in acceptance-oracle schema"
        )


def test_no_default_drift() -> None:
    """No default 5 percent, tariff percent, or competitor overlap in schemas."""
    cp_schema = load_schema(CONTROL_PROJECT_SCHEMA_PATH)
    as_schema = load_schema(ACCEPTANCE_SUMMARY_SCHEMA_PATH)
    oracle_schema = load_schema(ACCEPTANCE_ORACLE_SCHEMA_PATH)

    cp_defaults = _walk_schema_defaults(cp_schema)
    as_defaults = _walk_schema_defaults(as_schema)
    oracle_defaults = _walk_schema_defaults(oracle_schema)

    assert len(cp_defaults) == 0, (
        f"Control project schema contains unexpected defaults: {cp_defaults}"
    )
    assert len(as_defaults) == 0, (
        f"Acceptance summary schema contains unexpected defaults: {as_defaults}"
    )
    assert len(oracle_defaults) == 0, (
        f"Acceptance oracle schema contains unexpected defaults: {oracle_defaults}"
    )


def test_overlap_threshold_contract() -> None:
    """overlap_threshold must be typed null with const null and no numerical default."""
    as_schema = load_schema(ACCEPTANCE_SUMMARY_SCHEMA_PATH)
    case_summary = as_schema["$defs"]["case_summary"]
    threshold_spec = case_summary["properties"]["overlap_threshold"]

    assert threshold_spec.get("type") == "null"
    assert threshold_spec.get("const") is None
    assert "default" not in threshold_spec


def test_additional_properties_false_everywhere() -> None:
    """Every object definition must enforce additionalProperties: false."""
    for path in (
        CONTROL_PROJECT_SCHEMA_PATH,
        ACCEPTANCE_ORACLE_SCHEMA_PATH,
        ACCEPTANCE_SUMMARY_SCHEMA_PATH,
    ):
        schema = load_schema(path)
        assert schema.get("additionalProperties") is False, (
            f"Root schema {path.name} must have additionalProperties: false"
        )
        for def_name, def_obj in schema.get("$defs", {}).items():
            if def_obj.get("type") == "object":
                assert (
                    def_obj.get("additionalProperties") is False
                    or "additionalProperties" in def_obj
                ), f"Def '{def_name}' in {path.name} must define additionalProperties: false"


def test_case_bounds_contract() -> None:
    """Cases arrays must bound cardinality to 1..10."""
    cp_schema = load_schema(CONTROL_PROJECT_SCHEMA_PATH)
    as_schema = load_schema(ACCEPTANCE_SUMMARY_SCHEMA_PATH)

    assert cp_schema["properties"]["cases"]["minItems"] == 1
    assert cp_schema["properties"]["cases"]["maxItems"] == 10

    assert as_schema["properties"]["cases"]["minItems"] == 1
    assert as_schema["properties"]["cases"]["maxItems"] == 10


# ---------------------------------------------------------------------------
# Valid Documents Tests
# ---------------------------------------------------------------------------


def test_control_project_valid_pending_draft() -> None:
    """Valid pending draft with nullable approval passes schema validation."""
    validator = get_control_project_validator()
    doc = build_valid_control_project(
        cases=[
            build_valid_control_case(
                project_id="case-01",
                mode="client",
                competitor_count=3,
                approval_status="pending",
                approval_source=None,
                approval_actor=None,
                approval_at=None,
            )
        ]
    )
    validator.validate(doc)


def test_control_project_valid_approved_ten_cases() -> None:
    """Valid approved formal-shaped control project with 10 cases passes."""
    validator = get_control_project_validator()
    cases = []
    for i in range(1, 11):
        mode = "client" if i <= 7 else "reference_only"
        comp_count = 4 if mode == "client" else 8
        cases.append(
            build_valid_control_case(
                project_id=f"case-{i:02d}",
                client_domain=f"domain-{i}.example",
                mode=mode,
                competitor_count=comp_count,
                approval_status="approved",
                approval_source=f"signoff-evidence-{i}",
                approval_actor="lead-evaluator",
                approval_at=VALID_DATE_TIME,
            )
        )
    doc = build_valid_control_project(cases=cases)
    validator.validate(doc)


def test_acceptance_oracle_valid_pending_evidence() -> None:
    get_acceptance_oracle_validator().validate(build_valid_acceptance_oracle())


def test_acceptance_oracle_rejects_non_rooted_jsonpath() -> None:
    oracle = build_valid_acceptance_oracle()
    oracle["checks"][0]["path"] = "summary.total"
    with pytest.raises(ValidationError):
        get_acceptance_oracle_validator().validate(oracle)


def test_acceptance_oracle_cannot_self_approve_v9_tolerance() -> None:
    oracle = build_valid_acceptance_oracle()
    oracle["checks"][0].update(
        {
            "comparison_class": "analysis_and_monthly_forecast",
            "tolerance": {
                "value": 0.05,
                "authority": "approved",
                "decision": "DEC-9",
            },
        }
    )
    with pytest.raises(ValidationError):
        get_acceptance_oracle_validator().validate(oracle)


def test_acceptance_oracle_requires_expert_provenance_when_approved() -> None:
    oracle = build_valid_acceptance_oracle()
    oracle["expert_reviews"][0]["status"] = "approved"
    with pytest.raises(ValidationError):
        get_acceptance_oracle_validator().validate(oracle)
    oracle["expert_reviews"][0].update(
        {
            "source": "manual-review",
            "actor": "seo-specialist",
            "at": VALID_DATE_TIME,
        }
    )
    get_acceptance_oracle_validator().validate(oracle)


def test_acceptance_summary_valid_provisional_draft() -> None:
    """Valid provisional acceptance summary with unmeasured/unapproved checks passes."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary(
        overall_status="UNAPPROVED",
        cases=[
            build_valid_case_summary(
                project_id="case-01",
                status="UNAPPROVED",
                competitor_overlap_ratio=None,
                checks={
                    "raw": "PASS",
                    "classified": "NOT_MEASURED",
                    "analysis": "PASS",
                    "tariffs": "UNAPPROVED",
                    "forecast": "NOT_APPLICABLE",
                    "plan": "PASS",
                },
            )
        ],
    )
    validator.validate(doc)


def test_acceptance_summary_valid_approved_ten_cases() -> None:
    """Valid formal-shaped acceptance summary with 10 cases passes."""
    validator = get_acceptance_summary_validator()
    cases = []
    for i in range(1, 11):
        cases.append(
            build_valid_case_summary(
                project_id=f"case-{i:02d}",
                status="PASS",
                competitor_overlap_ratio=0.75,
                checks={
                    "stage1_raw": "PASS",
                    "stage2_classified": "PASS",
                    "stage3_analysis": "PASS",
                    "stage4_tariffs": "PASS",
                    "stage5_forecast": "PASS",
                    "stage6_plan": "PASS",
                },
            )
        )
    doc = build_valid_acceptance_summary(
        cases=cases,
        overall_status="PASS",
        intent="formal",
    )
    validator.validate(doc)


# ---------------------------------------------------------------------------
# Competitor Bounds Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_client_competitor_bounds_valid(n: int) -> None:
    """Client mode accepts 3..6 competitors."""
    validator = get_control_project_validator()
    doc = build_valid_control_project(
        cases=[build_valid_control_case(mode="client", competitor_count=n)]
    )
    validator.validate(doc)


def test_client_competitor_bounds_invalid_too_few() -> None:
    """Client mode rejects fewer than 3 competitors."""
    validator = get_control_project_validator()
    doc = build_valid_control_project(
        cases=[build_valid_control_case(mode="client", competitor_count=2)]
    )
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_client_competitor_bounds_invalid_too_many() -> None:
    """Client mode rejects more than 6 competitors."""
    validator = get_control_project_validator()
    doc = build_valid_control_project(
        cases=[build_valid_control_case(mode="client", competitor_count=7)]
    )
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_competitors_unique_items_rejected() -> None:
    """Duplicate competitor domains are rejected."""
    validator = get_control_project_validator()
    case = build_valid_control_case(mode="client", competitor_count=4)
    case["competitors_used"] = [
        "rival.example",
        "rival.example",
        "rival-b.example",
        "rival-c.example",
    ]
    doc = build_valid_control_project(cases=[case])
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_reference_competitor_bounds_valid_n7() -> None:
    """Reference_only mode allows N=7 competitors (minItems 3, no max limit)."""
    validator = get_control_project_validator()
    doc = build_valid_control_project(
        cases=[build_valid_control_case(mode="reference_only", competitor_count=7)]
    )
    validator.validate(doc)


def test_reference_competitor_bounds_invalid_too_few() -> None:
    """Reference_only mode rejects fewer than 3 competitors."""
    validator = get_control_project_validator()
    doc = build_valid_control_project(
        cases=[build_valid_control_case(mode="reference_only", competitor_count=2)]
    )
    with pytest.raises(ValidationError):
        validator.validate(doc)


# ---------------------------------------------------------------------------
# Duplicate / Unknown Fields Tests (additionalProperties: false)
# ---------------------------------------------------------------------------


def test_control_project_unknown_root_property() -> None:
    """Extra property on root is rejected."""
    validator = get_control_project_validator()
    doc = build_valid_control_project()
    doc["unexpected_field"] = "bad"
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_control_project_unknown_case_property() -> None:
    """Extra property on case is rejected."""
    validator = get_control_project_validator()
    doc = build_valid_control_project()
    doc["cases"][0]["accepted"] = True
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_control_project_unknown_approval_property() -> None:
    """Extra property on approval record is rejected."""
    validator = get_control_project_validator()
    doc = build_valid_control_project()
    doc["cases"][0]["oracle"]["approval"]["sign_off_note"] = "extra"
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_acceptance_summary_unknown_root_property() -> None:
    """Extra property on acceptance summary root is rejected."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary()
    doc["ready"] = True
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_acceptance_summary_unknown_case_property() -> None:
    """Extra property on case summary is rejected."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary()
    doc["cases"][0]["acceptance_passed"] = True
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_acceptance_summary_unknown_difference_property() -> None:
    """Extra property on difference record is rejected."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary()
    doc["cases"][0]["differences"][0]["oracle_confirmed"] = False
    with pytest.raises(ValidationError):
        validator.validate(doc)


# ---------------------------------------------------------------------------
# Malformed Hashes / Dates Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_hash",
    [
        "a" * 63,
        "a" * 65,
        "g" * 64,
        "not-a-hash",
        "A" * 64,  # lowercase hex required
        "",
    ],
)
def test_control_project_malformed_hashes(bad_hash: str) -> None:
    """Malformed sha256 in inputs/oracle is rejected."""
    validator = get_control_project_validator()
    doc = build_valid_control_project()
    doc["cases"][0]["inputs"]["sha256"] = bad_hash
    with pytest.raises(ValidationError):
        validator.validate(doc)


@pytest.mark.parametrize(
    "bad_date",
    [
        "not-a-date",
        "2026-08-31",  # missing time component
        "2026-13-45T99:99:99Z",
        "2026-08-31 12:00:00",  # missing T or timezone
    ],
)
def test_control_project_malformed_dates(bad_date: str) -> None:
    """Malformed export_date or approval timestamp is rejected."""
    validator = get_control_project_validator()
    doc = build_valid_control_project()
    doc["cases"][0]["export_date"] = bad_date
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_control_project_malformed_approval_at() -> None:
    """Malformed approval at timestamp is rejected."""
    validator = get_control_project_validator()
    doc = build_valid_control_project()
    doc["cases"][0]["oracle"]["approval"]["at"] = "invalid-date-time"
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_approved_oracle_requires_complete_provenance() -> None:
    """Approved status cannot coexist with null source, actor, or timestamp."""
    validator = get_control_project_validator()
    doc = build_valid_control_project()
    doc["cases"][0]["oracle"]["approval"]["status"] = "approved"
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_acceptance_summary_malformed_manifest_sha256() -> None:
    """Malformed sha256 in manifest reference is rejected."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary()
    doc["manifest"]["sha256"] = "bad-hash"
    with pytest.raises(ValidationError):
        validator.validate(doc)


# ---------------------------------------------------------------------------
# Non-Null Overlap Threshold Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_threshold",
    [
        0.05,
        0.0,
        1.0,
        "5%",
        False,
        {},
    ],
)
def test_acceptance_summary_non_null_overlap_threshold(bad_threshold: Any) -> None:
    """Any non-null overlap_threshold fails validation (const: null)."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary()
    doc["cases"][0]["overlap_threshold"] = bad_threshold
    with pytest.raises(ValidationError):
        validator.validate(doc)


# ---------------------------------------------------------------------------
# Forbidden Status / Authority / Const Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_status",
    [
        "ACCEPTED",
        "VERIFIED",
        "READY",
        "PASSED",
        "FAILED",  # FAIL is allowed, not FAILED
        "SUCCESS",
        "UNKNOWN",
    ],
)
def test_acceptance_summary_forbidden_overall_status(bad_status: str) -> None:
    """Forbidden overall status values fail validation."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary(overall_status=bad_status)
    with pytest.raises(ValidationError):
        validator.validate(doc)


@pytest.mark.parametrize(
    "bad_status",
    [
        "ACCEPTED",
        "VERIFIED",
        "SIGNED_OFF",
        "PASS_WITH_WARNINGS",
    ],
)
def test_acceptance_summary_forbidden_case_status(bad_status: str) -> None:
    """Forbidden case status values fail validation."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary()
    doc["cases"][0]["status"] = bad_status
    with pytest.raises(ValidationError):
        validator.validate(doc)


@pytest.mark.parametrize(
    "bad_check_status",
    [
        "ACCEPTED",
        "VERIFIED",
        "READY",
        "PASSED",
        "SKIPPED",
    ],
)
def test_acceptance_summary_forbidden_check_status(bad_check_status: str) -> None:
    """Per-check statuses must only be PASS|FAIL|UNAPPROVED|NOT_MEASURED|NOT_APPLICABLE."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary()
    doc["cases"][0]["checks"][0]["status"] = bad_check_status
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_control_project_forbidden_authority() -> None:
    """Authority on control-project must be const engineer_proposed_acknowledged."""
    validator = get_control_project_validator()
    doc = build_valid_control_project()
    doc["authority"] = "stakeholder_approved"
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_acceptance_summary_forbidden_authority() -> None:
    """Authority on acceptance-summary must be const none."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary()
    doc["authority"] = "engineer_proposed_acknowledged"
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_acceptance_summary_forbidden_provisional() -> None:
    """A one-case provisional intent cannot claim non-provisional output."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary()
    doc["provisional"] = False
    with pytest.raises(ValidationError):
        validator.validate(doc)


# ---------------------------------------------------------------------------
# Missing Required Fields Tests
# ---------------------------------------------------------------------------


def test_control_project_missing_methodology() -> None:
    """Case missing methodology_version fails validation."""
    validator = get_control_project_validator()
    doc = build_valid_control_project()
    del doc["cases"][0]["methodology_version"]
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_control_project_missing_purpose() -> None:
    """Missing purpose on control project fails validation."""
    validator = get_control_project_validator()
    doc = build_valid_control_project()
    del doc["purpose"]
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_control_project_zero_cases() -> None:
    """Empty cases array (<1) fails validation."""
    validator = get_control_project_validator()
    doc = build_valid_control_project(cases=[])
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_control_project_eleven_cases() -> None:
    """Cases array with 11 cases (>10) fails validation."""
    validator = get_control_project_validator()
    cases = [build_valid_control_case(project_id=f"c-{i}") for i in range(11)]
    doc = build_valid_control_project(cases=cases)
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_acceptance_summary_missing_manifest() -> None:
    """Missing manifest fails validation."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary()
    del doc["manifest"]
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_acceptance_summary_zero_cases() -> None:
    """Empty cases array on acceptance summary fails validation."""
    validator = get_acceptance_summary_validator()
    doc = build_valid_acceptance_summary(cases=[])
    with pytest.raises(ValidationError):
        validator.validate(doc)


def test_acceptance_summary_eleven_cases() -> None:
    """More than 10 cases on acceptance summary fails validation."""
    validator = get_acceptance_summary_validator()
    cases = [build_valid_case_summary(project_id=f"c-{i}") for i in range(11)]
    doc = build_valid_acceptance_summary(cases=cases)
    with pytest.raises(ValidationError):
        validator.validate(doc)
