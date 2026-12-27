# -*- coding: utf-8 -*-
"""Tests for scalar and mapping evidence validation for domain_age and indexed_pages."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from linkscope.collect.engine import _apply_domain_age, _apply_indexed_pages
from linkscope.collect.models import Scratch
from linkscope.modules.collect import collect
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "design" / "schemas" / "raw.schema.json"
RAW_SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
RAW_VALIDATOR = Draft202012Validator(RAW_SCHEMA, format_checker=FormatChecker())

CLIENT = "client.example"
RIVALS3 = ["rival-a.example", "rival-b.example", "rival-c.example"]
AHREFS_DAY = date(2026, 8, 17)
CAPTURED_AT = "2026-08-17T12:00:00Z"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _settings(**overrides: object) -> dict[str, Any]:
    base: dict[str, Any] = {
        "run_id": "test-evidence-normalization",
        "geography": {"country_code": "US", "price_geo": "tier1"},
        "currency": "USD",
        "vertical": "standard",
        "horizon_months": 12,
        "monotonicity": True,
    }
    base.update(overrides)
    return base


def _profile(domain: str = "example.com") -> dict[str, Any]:
    return {
        "domain": domain,
        "domain_age": {"available": False, "registration_date": None, "age_years": None},
        "indexed_pages": {"available": False, "count": None},
    }


def _verify_domain_age(
    injected: Any,
    expected_available: bool,
    expected_age: float | None = None,
    expected_reg: str | None = None,
    expected_source: str | None = None,
    emits_diag: bool = False,
) -> None:
    profile = _profile()
    scratch = Scratch()
    _apply_domain_age(profile, injected, AHREFS_DAY, scratch)
    da = profile["domain_age"]
    assert da["available"] is expected_available
    assert da["registration_date"] == expected_reg
    if expected_age is None:
        assert da["age_years"] is None
    elif isinstance(expected_age, float):
        assert da["age_years"] == pytest.approx(expected_age, rel=1e-2)
    else:
        assert da["age_years"] == expected_age
    if expected_source is not None:
        assert da["source"] == expected_source
    codes = [d["code"] for d in scratch.diagnostics]
    assert (DiagnosticCode.MISSING_DOMAIN_AGE.value in codes) is emits_diag


def _verify_indexed_pages(
    injected: Any,
    expected_available: bool,
    expected_count: int | None = None,
    expected_source: str | None = None,
    expected_captured_at: str | None = CAPTURED_AT,
    emits_diag: bool = False,
) -> None:
    profile = _profile()
    scratch = Scratch()
    _apply_indexed_pages(profile, injected, CAPTURED_AT, scratch)
    ip = profile["indexed_pages"]
    assert ip["available"] is expected_available
    assert ip["count"] == expected_count
    if expected_source is not None:
        assert ip["source"] == expected_source
        assert ip["captured_at"] == expected_captured_at
    codes = [d["code"] for d in scratch.diagnostics]
    assert (DiagnosticCode.MISSING_INDEXED_PAGES.value in codes) is emits_diag


# ===========================================================================
# 1. Equivalence-class parametrization: Domain Age
# ===========================================================================


@pytest.mark.parametrize(
    ("injected", "expected_available", "expected_age", "expected_reg", "expected_source", "emits_diag"),
    [
        # Valid scalar numbers and dates
        (5, True, 5.0, None, "unknown", False),
        (0, True, 0.0, None, "unknown", False),
        (5.5, True, 5.5, None, "unknown", False),
        ("2020-01-01", True, 6.63, "2020-01-01", "rdap", False),
        ("2020-01-01T00:00:00Z", True, 6.63, "2020-01-01", "rdap", False),
        # Valid mapping numbers, dates, Decimals, Fractions, and sources
        ({"age_years": 5}, True, 5.0, None, "unknown", False),
        ({"age_years": 0}, True, 0.0, None, "unknown", False),
        ({"age_years": 5.5}, True, 5.5, None, "unknown", False),
        ({"age_years": "12.5"}, True, 12.5, None, "unknown", False),
        ({"age_years": Decimal("12.5")}, True, 12.5, None, "unknown", False),
        ({"age_years": Fraction(13, 2)}, True, 6.5, None, "unknown", False),
        ({"registration_date": "2020-01-01"}, True, 6.63, "2020-01-01", "rdap", False),
        ({"registration_date": "2020-01-01", "source": "wayback"}, True, 6.63, "2020-01-01", "wayback", False),
        ({"registration_date": "2020-01-01", "age_years": 5.0}, True, 5.0, "2020-01-01", "rdap", False),
        ({"age_years": 5.0, "source": "custom_bad_source"}, True, 5.0, None, "unknown", False),
        # Fallback precedence: invalid age with valid date recovers date-calculated age
        ({"registration_date": "2020-01-01", "age_years": -5.0}, True, 6.63, "2020-01-01", "rdap", False),
        ({"registration_date": "2020-01-01", "age_years": float("nan")}, True, 6.63, "2020-01-01", "rdap", False),
        # Invalid / nonfinite / negative scalar forms (fail closed)
        (None, False, None, None, None, True),
        (-5, False, None, None, None, True),
        (-5.5, False, None, None, None, True),
        (float("nan"), False, None, None, None, True),
        (float("inf"), False, None, None, None, True),
        (float("-inf"), False, None, None, None, True),
        (True, False, None, None, None, True),
        (False, False, None, None, None, True),
        ("invalid-date", False, None, None, None, True),
        ("123", False, None, None, None, True),
        ("", False, None, None, None, True),
        ([], False, None, None, None, True),
        # Invalid / nonfinite / negative mapping forms (fail closed)
        ({}, False, None, None, None, True),
        ({"available": False, "age_years": 5}, False, None, None, None, True),
        ({"available": True}, False, None, None, None, True),
        ({"age_years": -5}, False, None, None, None, True),
        ({"age_years": "-10"}, False, None, None, None, True),
        ({"age_years": float("nan")}, False, None, None, None, True),
        ({"age_years": float("inf")}, False, None, None, None, True),
        ({"age_years": float("-inf")}, False, None, None, None, True),
        ({"age_years": Decimal("-10")}, False, None, None, None, True),
        ({"age_years": Decimal("NaN")}, False, None, None, None, True),
        ({"age_years": Decimal("Infinity")}, False, None, None, None, True),
        ({"age_years": Fraction(-13, 2)}, False, None, None, None, True),
        ({"age_years": "invalid"}, False, None, None, None, True),
        ({"age_years": []}, False, None, None, None, True),
        ({"registration_date": "invalid-date"}, False, None, None, None, True),
        ({"registration_date": 12345}, False, None, None, None, True),
    ],
)
def test_apply_domain_age_equivalence_classes(
    injected: Any,
    expected_available: bool,
    expected_age: float | None,
    expected_reg: str | None,
    expected_source: str | None,
    emits_diag: bool,
) -> None:
    _verify_domain_age(injected, expected_available, expected_age, expected_reg, expected_source, emits_diag)


# ===========================================================================
# 2. Equivalence-class parametrization: Indexed Pages
# ===========================================================================


@pytest.mark.parametrize(
    ("injected", "expected_available", "expected_count", "expected_source", "expected_captured_at", "emits_diag"),
    [
        # Valid scalar numbers
        (100, True, 100, "google_cse", CAPTURED_AT, False),
        (0, True, 0, "google_cse", CAPTURED_AT, False),
        (100.5, True, 100, "google_cse", CAPTURED_AT, False),
        # Valid mapping numbers, strings, Decimals, Fractions, and dialect keys
        ({"count": 100}, True, 100, "google_cse", CAPTURED_AT, False),
        ({"count": 0}, True, 0, "google_cse", CAPTURED_AT, False),
        ({"count": 100.5}, True, 100, "google_cse", CAPTURED_AT, False),
        ({"count": "100"}, True, 100, "google_cse", CAPTURED_AT, False),
        ({"count": Decimal(12)}, True, 12, "google_cse", CAPTURED_AT, False),
        ({"count": Decimal("12.5")}, True, 12, "google_cse", CAPTURED_AT, False),
        ({"count": Fraction(13, 2)}, True, 6, "google_cse", CAPTURED_AT, False),
        ({"value": 250}, True, 250, "google_cse", CAPTURED_AT, False),
        ({"count": 100, "source": "serper"}, True, 100, "serper", CAPTURED_AT, False),
        ({"count": 100, "source": "custom_bad_source"}, True, 100, "google_cse", CAPTURED_AT, False),
        ({"count": 100, "captured_at": "2026-08-17T10:00:00Z"}, True, 100, "google_cse", "2026-08-17T10:00:00Z", False),
        ({"count": 100, "captured_at": ""}, True, 100, "google_cse", CAPTURED_AT, False),
        ({"count": 100, "captured_at": 12345}, True, 100, "google_cse", CAPTURED_AT, False),
        # Invalid / nonfinite / negative scalar forms (fail closed)
        (None, False, None, None, None, True),
        (-10, False, None, None, None, True),
        (-10.5, False, None, None, None, True),
        (float("nan"), False, None, None, None, True),
        (float("inf"), False, None, None, None, True),
        (float("-inf"), False, None, None, None, True),
        (True, False, None, None, None, True),
        (False, False, None, None, None, True),
        ("100", False, None, None, None, True),
        ("invalid", False, None, None, None, True),
        ([], False, None, None, None, True),
        # Invalid / nonfinite / negative mapping forms (fail closed)
        ({}, False, None, None, None, True),
        ({"available": False, "count": 100}, False, None, None, None, True),
        ({"available": True}, False, None, None, None, True),
        ({"count": -10}, False, None, None, None, True),
        ({"count": "-10"}, False, None, None, None, True),
        ({"count": "12.5"}, False, None, None, None, True),
        ({"count": float("nan")}, False, None, None, None, True),
        ({"count": float("inf")}, False, None, None, None, True),
        ({"count": float("-inf")}, False, None, None, None, True),
        ({"count": Decimal("-10")}, False, None, None, None, True),
        ({"count": Decimal("NaN")}, False, None, None, None, True),
        ({"count": Decimal("Infinity")}, False, None, None, None, True),
        ({"count": Fraction(-13, 2)}, False, None, None, None, True),
        ({"count": "invalid"}, False, None, None, None, True),
        ({"count": []}, False, None, None, None, True),
        ({"value": -50}, False, None, None, None, True),
    ],
)
def test_apply_indexed_pages_equivalence_classes(
    injected: Any,
    expected_available: bool,
    expected_count: int | None,
    expected_source: str | None,
    expected_captured_at: str | None,
    emits_diag: bool,
) -> None:
    _verify_indexed_pages(injected, expected_available, expected_count, expected_source, expected_captured_at, emits_diag)


# ===========================================================================
# 3. End-to-End Collection with Schema Validation & Diagnostics Coalescing
# ===========================================================================


def test_collect_with_negative_mapping_evidence_fails_closed_and_validates_schema() -> None:
    source = FixtureSource()
    domain_ages_injected = {
        CLIENT: {"age_years": -5.0},
        "rival-a.example": {"age_years": float("nan")},
        "rival-b.example": {"age_years": float("inf")},
        "rival-c.example": {"age_years": "invalid"},
    }
    indexed_pages_injected = {
        CLIENT: {"count": -100},
        "rival-a.example": {"count": float("nan")},
        "rival-b.example": {"count": float("inf")},
        "rival-c.example": {"count": "invalid"},
    }

    result = collect(
        CLIENT,
        RIVALS3,
        _settings(),
        source=source,
        ahrefs_date=AHREFS_DAY,
        domain_ages=domain_ages_injected,
        indexed_pages=indexed_pages_injected,
    )

    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result.document is not None
    doc = result.document

    # Schema validity and standard JSON roundtrip (no NaN / Infinity)
    RAW_VALIDATOR.validate(doc)
    serialized = json.dumps(doc, allow_nan=False)
    assert "NaN" not in serialized and "Infinity" not in serialized

    # Diagnostics emitted for all failing subjects
    codes = {d["code"] for d in result.diagnostics}
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in codes
    assert DiagnosticCode.MISSING_INDEXED_PAGES.value in codes

    for profile in [doc["client"], *doc["competitors"]]:
        assert profile["domain_age"]["available"] is False
        assert profile["domain_age"]["age_years"] is None
        assert profile["domain_age"]["registration_date"] is None
        assert profile["indexed_pages"]["available"] is False
        assert profile["indexed_pages"]["count"] is None


def test_collect_with_valid_mixed_mapping_evidence_and_coalescing() -> None:
    source = FixtureSource()
    domain_ages_map = {
        CLIENT: {"age_years": Decimal("4.5")},
        "rival-a.example": {"registration_date": "2020-01-01"},
        "rival-b.example": {"age_years": Fraction(13, 2)},
        "rival-c.example": {"age_years": 0},
    }
    indexed_pages_map = {
        CLIENT: {"count": Decimal(1000)},
        "rival-a.example": {"count": "500"},
        "rival-b.example": {"value": Fraction(250, 1)},
        "rival-c.example": {"count": 0},
    }

    result = collect(
        CLIENT,
        RIVALS3,
        _settings(),
        source=source,
        ahrefs_date=AHREFS_DAY,
        domain_ages=domain_ages_map,
        indexed_pages=indexed_pages_map,
    )

    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result.document is not None
    doc = result.document
    RAW_VALIDATOR.validate(doc)

    # Client (Decimal)
    assert doc["client"]["domain_age"]["available"] is True
    assert doc["client"]["domain_age"]["age_years"] == 4.5
    assert doc["client"]["indexed_pages"]["available"] is True
    assert doc["client"]["indexed_pages"]["count"] == 1000

    # Rival A (Registration Date + String count)
    assert doc["competitors"][0]["domain_age"]["available"] is True
    assert doc["competitors"][0]["domain_age"]["registration_date"] == "2020-01-01"
    assert doc["competitors"][0]["domain_age"]["age_years"] == pytest.approx(6.63, rel=1e-2)
    assert doc["competitors"][0]["indexed_pages"]["available"] is True
    assert doc["competitors"][0]["indexed_pages"]["count"] == 500

    # Rival B (Fraction + Value dialect)
    assert doc["competitors"][1]["domain_age"]["available"] is True
    assert doc["competitors"][1]["domain_age"]["age_years"] == 6.5
    assert doc["competitors"][1]["indexed_pages"]["available"] is True
    assert doc["competitors"][1]["indexed_pages"]["count"] == 250

    # Rival C (Zero)
    assert doc["competitors"][2]["domain_age"]["available"] is True
    assert doc["competitors"][2]["domain_age"]["age_years"] == 0.0
    assert doc["competitors"][2]["indexed_pages"]["available"] is True
    assert doc["competitors"][2]["indexed_pages"]["count"] == 0


def test_collect_partial_mapping_subjects_coalesce_diagnostics_properly() -> None:
    source = FixtureSource()
    domain_ages_map = {CLIENT: {"age_years": 4.5}}
    indexed_pages_map = {"rival-a.example": {"count": 500}}

    result = collect(
        CLIENT,
        RIVALS3,
        _settings(),
        source=source,
        ahrefs_date=AHREFS_DAY,
        domain_ages=domain_ages_map,
        indexed_pages=indexed_pages_map,
    )

    assert result.document is not None
    RAW_VALIDATOR.validate(result.document)

    da_diag = next(d for d in result.diagnostics if d["code"] == DiagnosticCode.MISSING_DOMAIN_AGE.value)
    assert CLIENT not in da_diag.get("subjects", [])
    for rival in RIVALS3:
        assert rival in da_diag.get("subjects", [])

    ip_diag = next(d for d in result.diagnostics if d["code"] == DiagnosticCode.MISSING_INDEXED_PAGES.value)
    assert CLIENT in ip_diag.get("subjects", [])
    assert "rival-a.example" not in ip_diag.get("subjects", [])
    assert "rival-b.example" in ip_diag.get("subjects", [])
    assert "rival-c.example" in ip_diag.get("subjects", [])
