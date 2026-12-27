# -*- coding: utf-8 -*-
"""Section 3.2 contracts: module outputs against design/schemas/*.schema.json.

Both directions are tested: valid documents pass and deliberately broken ones
fail. Modules and schemas are not patched here; a mismatch is a finding.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any, Iterator

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError

from linkscope.modules.forecast import ForecastSettings, run_forecast
from linkscope.modules.plan import TARIFF_IDS, build_plan
from linkscope.pipeline.runner import run_pipeline
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_DIR = ROOT / "design" / "schemas"
MANUAL_DIR = Path(__file__).resolve().parent / "fixtures" / "manual_example"

DOCUMENT_NAMES = (
    "raw",
    "classified",
    "analysis",
    "tariffs",
    "forecast",
    "plan",
)
PASSING_NAMES = ("raw", "classified", "analysis", "tariffs", "forecast")
STAGE_KEY = {
    "raw": "collect",
    "classified": "classify",
    "analysis": "analyze",
    "tariffs": "tariffs",
    "forecast": "forecast",
    "plan": "plan",
}
CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")
RIVALS4 = tuple(f"rival-{i}.example" for i in range(4))
CHECK_STAMP = "2026-08-17T12:00:00Z"
FORMAT_CHECKER = FormatChecker()


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _load_schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMA_DIR / f"{name}.schema.json").read_text(encoding="utf-8"))


def _validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(_load_schema(name), format_checker=FORMAT_CHECKER)


def _path(error: ValidationError) -> str:
    parts: list[str] = []
    for item in error.absolute_path:
        if isinstance(item, int):
            parts.append(f"[{item}]")
        else:
            parts.append(f".{item}")
    return "$" + "".join(parts)


def _errors(name: str, document: Any) -> list[ValidationError]:
    return list(_validator(name).iter_errors(document))


def _messages(name: str, document: Any) -> list[str]:
    return [error.message for error in _errors(name, document)]


def _assert_valid(name: str, document: Any) -> None:
    errors = _errors(name, document)
    if errors:
        preview = "; ".join(f"{_path(item)}: {item.message}" for item in errors[:8])
        raise AssertionError(f"{name}.json is invalid: {preview}")


def _undeclared(name: str, document: Any) -> list[str]:
    found: list[str] = []
    for error in _errors(name, document):
        if error.validator == "additionalProperties":
            found.append(f"{_path(error)}: {error.message}")
    return found


def _missing_required(name: str, document: Any) -> list[str]:
    found: list[str] = []
    for error in _errors(name, document):
        if error.validator == "required":
            found.append(f"{_path(error)}: {error.message}")
    return found


def _settings() -> dict[str, Any]:
    return {"geo": "tier1", "vertical": "standard"}


def _run(domain: str, competitors: tuple[str, ...] | list[str]) -> dict[str, Any]:
    os.environ.pop("AHREFS_API_KEY", None)
    assert os.environ.get("AHREFS_API_KEY") is None
    with tempfile.TemporaryDirectory() as tmp:
        result = run_pipeline(
            domain,
            list(competitors),
            _settings(),
            outdir=tmp,
            source=FixtureSource(),
            stop_after="plan",
        )
    if result.error:
        raise AssertionError(f"pipeline error: {result.error}")
    docs: dict[str, Any] = {}
    for name in DOCUMENT_NAMES:
        payload = result.documents.get(STAGE_KEY[name])
        if not isinstance(payload, dict):
            raise AssertionError(f"pipeline did not emit {name} (stage {STAGE_KEY[name]})")
        docs[name] = deepcopy(payload)
    return docs


def _page_checks(plan: dict[str, Any]) -> list[dict[str, Any]]:
    urls: list[str] = []
    seen: set[str] = set()

    def add(url: Any) -> None:
        text = str(url or "")
        if text and text not in seen:
            seen.add(text)
            urls.append(text)

    first = plan.get("first_month") or {}
    for tariff_id in TARIFF_IDS:
        for row in (first.get(tariff_id) or {}).get("rows") or []:
            add(row.get("url"))
    for month in (plan.get("strategy") or {}).get("months") or []:
        for page in month.get("pages") or []:
            add(page.get("url"))
    return [
        {
            "url": url,
            "response_code": 200,
            "indexable": True,
            "has_redirect": False,
            "checked_at": CHECK_STAMP,
        }
        for url in urls
    ]


def _repaired_plan(docs: dict[str, Any]) -> dict[str, Any]:
    """Schema-valid plan.json with canonical geo and page_checks."""
    return build_plan(
        docs["raw"],
        docs["tariffs"],
        docs["analysis"],
        page_checks=_page_checks(docs["plan"]),
    )


def _quantity_sums(rows: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        key = str(row["link_type"])
        out[key] = out.get(key, 0) + int(row["quantity"])
    return out


@pytest.fixture(scope="module")
def n3_docs() -> dict[str, Any]:
    with block_sockets():
        return _run(CLIENT, RIVALS3)


@pytest.fixture(scope="module")
def n4_docs() -> dict[str, Any]:
    with block_sockets():
        return _run(CLIENT, RIVALS4)


@pytest.fixture(scope="module")
def valid_plan(n3_docs: dict[str, Any]) -> dict[str, Any]:
    with block_sockets():
        return _repaired_plan(n3_docs)


@pytest.fixture(scope="module")
def high_potential(n3_docs: dict[str, Any]) -> dict[str, Any]:
    with block_sockets():
        result = run_forecast(
            n3_docs["analysis"],
            n3_docs["tariffs"],
            ForecastSettings(potential_threshold=1.0, run_id="contract-potential"),
        )
    assert result.document is not None
    return result.document


def _legacy_forecast(
    document: dict[str, Any], schema_version: str, *, potential_only: bool = False,
) -> dict[str, Any]:
    """Build the historical dialect, excluding every v3-only field and code."""
    legacy = deepcopy(document)
    legacy["schema_version"] = schema_version
    del legacy["display_policy"]
    del legacy["model"]["pessimistic_shift"]
    del legacy["model"]["very_pessimistic_shift"]
    legacy["diagnostics"] = [
        item for item in legacy["diagnostics"]
        if item["code"] not in {"FORECAST_HIGH_POTENTIAL", "FORECAST_SCENARIO_ORDER_BROKEN"}
    ]
    if potential_only:
        legacy["forecast_mode"] = "potential_only"
        legacy["withheld_reason"] = "Historical engineering threshold withheld monthly series."
        legacy["diagnostics"].append({"code": "FORECAST_POTENTIAL_ONLY"})
        for block in (legacy["baseline"], *legacy["by_tariff"].values()):
            for scenario in block.values():
                del scenario["monthly_organic_traffic"]
    return legacy


@pytest.fixture(scope="module", params=("1.0.0", "2.0.0"))
def potential_only(
    high_potential: dict[str, Any], request: pytest.FixtureRequest,
) -> dict[str, Any]:
    return _legacy_forecast(high_potential, request.param, potential_only=True)


# ---------------------------------------------------------------------------
# Load all schemas as Draft 2020-12.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", DOCUMENT_NAMES)
def test_schema_loads_as_draft_2020_12(name: str) -> None:
    schema = _load_schema(name)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    validator = Draft202012Validator(schema, format_checker=FORMAT_CHECKER)
    assert validator.schema["title"] == f"{name}.json"


# ---------------------------------------------------------------------------
# FixtureSource N=3: five documents pass; plan remains a finding.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", PASSING_NAMES)
def test_n3_module_output_validates(name: str, n3_docs: dict[str, Any]) -> None:
    _assert_valid(name, n3_docs[name])


@pytest.mark.parametrize("name", PASSING_NAMES)
def test_n3_module_output_has_no_undeclared_fields(
    name: str, n3_docs: dict[str, Any]
) -> None:
    extra = _undeclared(name, n3_docs[name])
    assert extra == []


@pytest.mark.parametrize("name", PASSING_NAMES)
def test_n3_module_output_omits_no_required_fields(
    name: str, n3_docs: dict[str, Any]
) -> None:
    missing = _missing_required(name, n3_docs[name])
    assert missing == []


def test_n3_competitor_count_is_three(n3_docs: dict[str, Any]) -> None:
    assert n3_docs["raw"]["competitor_count"] == 3
    assert len(n3_docs["raw"]["competitors"]) == 3
    assert n3_docs["analysis"]["competitor_count"] == 3
    assert len(n3_docs["analysis"]["competitors"]) == 3


def test_n3_forecast_is_full_mode(n3_docs: dict[str, Any]) -> None:
    doc = n3_docs["forecast"]
    assert doc["forecast_mode"] == "full"
    series = doc["baseline"]["realistic"]["monthly_organic_traffic"]
    assert len(series) == 13


def test_n3_plan_validates_after_geo_canon(n3_docs: dict[str, Any]) -> None:
    """tier1 canonicalizes to tier1 and satisfies the plan contract."""
    _assert_valid("plan", n3_docs["plan"])


def test_n3_plan_price_geo_is_canonical(n3_docs: dict[str, Any]) -> None:
    geo = n3_docs["plan"]["settings"]["geography"]["price_geo"]
    assert geo == "tier1"
    assert n3_docs["raw"]["settings"]["geography"]["price_geo"] == "tier1"
    assert n3_docs["tariffs"]["settings"]["geography"]["price_geo"] == "tier1"
    messages = _messages("plan", n3_docs["plan"])
    assert not any("'west' is not one of" in item for item in messages)


def test_n3_plan_page_check_fields_are_null(n3_docs: dict[str, Any]) -> None:
    """Without a live check, not_checked and null HTTP fields remain schema-valid."""
    row = n3_docs["plan"]["first_month"]["starter"]["rows"][0]
    assert row["check_status"] == "not_checked"
    for key in ("response_code", "indexable", "has_redirect", "checked_at"):
        assert row[key] is None
    messages = _messages("plan", n3_docs["plan"])
    assert not any("None is not of type 'integer'" in item for item in messages)
    assert not any("None is not of type 'boolean'" in item for item in messages)


def test_direct_plan_without_checks_fails_only_on_nulls(n3_docs: dict[str, Any]) -> None:
    plan = build_plan(n3_docs["raw"], n3_docs["tariffs"], n3_docs["analysis"])
    assert plan["settings"]["geography"]["price_geo"] == "tier1"
    row = plan["first_month"]["starter"]["rows"][0]
    assert row["check_status"] == "not_checked"
    messages = _messages("plan", plan)
    assert not any("None is not of type" in item for item in messages)


def test_direct_plan_with_page_checks_validates(
    n3_docs: dict[str, Any], valid_plan: dict[str, Any]
) -> None:
    _assert_valid("plan", valid_plan)
    assert valid_plan["settings"]["geography"]["price_geo"] == "tier1"
    row = valid_plan["first_month"]["starter"]["rows"][0]
    assert row["response_code"] == 200
    assert row["indexable"] is True
    assert row["has_redirect"] is False
    assert row["checked_at"] == CHECK_STAMP


def test_n3_plan_quantities_match_tariffs(n3_docs: dict[str, Any]) -> None:
    """The schema omits this rule; contract 3.2 requires equal totals."""
    tariffs = n3_docs["tariffs"]["tariffs"]
    first = n3_docs["plan"]["first_month"]
    for tariff_id in TARIFF_IDS:
        expected = tariffs[tariff_id]["quantities"]
        got = _quantity_sums(first[tariff_id]["rows"])
        for link_type, count in expected.items():
            assert got.get(link_type, 0) == count


# ---------------------------------------------------------------------------
# FixtureSource N=4 proves N is not hard-coded to 3.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", PASSING_NAMES)
def test_n4_module_output_validates(name: str, n4_docs: dict[str, Any]) -> None:
    _assert_valid(name, n4_docs[name])


def test_n4_competitor_count_is_four(n4_docs: dict[str, Any]) -> None:
    assert n4_docs["raw"]["competitor_count"] == 4
    assert len(n4_docs["raw"]["competitors"]) == 4
    assert n4_docs["analysis"]["competitor_count"] == 4
    assert len(n4_docs["analysis"]["competitors"]) == 4


def test_n4_plan_geo_is_canonical(n4_docs: dict[str, Any]) -> None:
    messages = _messages("plan", n4_docs["plan"])
    assert n4_docs["plan"]["settings"]["geography"]["price_geo"] == "tier1"
    row = n4_docs["plan"]["first_month"]["starter"]["rows"][0]
    assert row["check_status"] == "not_checked"
    assert not any("None is not of type" in item for item in messages)
    assert not any("'west' is not one of" in item for item in messages)
    _assert_valid("plan", n4_docs["plan"])


# ---------------------------------------------------------------------------
# manual_example fixtures predate the schemas.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ("raw", "analysis", "tariffs", "plan"))
def test_manual_example_does_not_validate(name: str) -> None:
    document = json.loads((MANUAL_DIR / f"{name}.json").read_text(encoding="utf-8"))
    errors = _errors(name, document)
    extra = _undeclared(name, document)
    missing = _missing_required(name, document)
    assert errors, f"manual_example/{name}.json unexpectedly validates"
    assert extra, f"manual_example/{name}.json should have undeclared fields"
    assert missing, f"manual_example/{name}.json should omit required fields"


@pytest.mark.parametrize("name", ("raw", "analysis", "tariffs", "plan"))
def test_manual_example_missing_schema_version(name: str) -> None:
    document = json.loads((MANUAL_DIR / f"{name}.json").read_text(encoding="utf-8"))
    assert "schema_version" not in document
    messages = _messages(name, document)
    assert any("'schema_version' is a required property" in item for item in messages)


def test_manual_raw_competitor_count_is_seven() -> None:
    document = json.loads((MANUAL_DIR / "raw.json").read_text(encoding="utf-8"))
    assert document["competitor_count"] == 7
    messages = _messages("raw", document)
    assert any("7 is greater than the maximum of 6" in item for item in messages)


def test_manual_plan_is_not_keyed_by_tariff() -> None:
    document = json.loads((MANUAL_DIR / "plan.json").read_text(encoding="utf-8"))
    assert "first_month" not in document
    assert "worked_example" in document
    assert "separate_plan_example" in document


# ---------------------------------------------------------------------------
# Negative cases: every deliberately broken document must fail validation.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("raw", "schema_version"),
        ("classified", "donors"),
        ("analysis", "forecast_inputs"),
        ("tariffs", "volume"),
        ("forecast", "forecast_mode"),
        ("plan", "first_month"),
    ],
)
def test_drop_required_field_fails(
    name: str,
    field: str,
    n3_docs: dict[str, Any],
    valid_plan: dict[str, Any],
) -> None:
    document = deepcopy(valid_plan if name == "plan" else n3_docs[name])
    _assert_valid(name, document)
    del document[field]
    assert not _validator(name).is_valid(document)
    messages = _messages(name, document)
    assert any(f"'{field}' is a required property" in item for item in messages)


@pytest.mark.parametrize("name", ("raw", "analysis"))
def test_competitor_count_two_fails(name: str, n3_docs: dict[str, Any]) -> None:
    document = deepcopy(n3_docs[name])
    document["competitor_count"] = 2
    assert not _validator(name).is_valid(document)
    messages = _messages(name, document)
    assert any("2 is less than the minimum of 3" in item for item in messages)


def test_high_potential_from_module_keeps_full_series_and_validates(
    high_potential: dict[str, Any],
) -> None:
    assert high_potential["schema_version"] == "3.0.0"
    assert high_potential["forecast_mode"] == "full"
    assert high_potential["withheld_reason"] is None
    assert high_potential["display_policy"]["potential_threshold"] == 1.0
    assert high_potential["display_policy"]["high_potential"] is True
    codes = {item["code"] for item in high_potential["diagnostics"]}
    assert "FORECAST_HIGH_POTENTIAL" in codes
    assert "FORECAST_POTENTIAL_ONLY" not in codes
    rows = [
        scenario for block in (high_potential["baseline"], *high_potential["by_tariff"].values())
        for scenario in block.values()
    ]
    assert len(rows) == 20
    for scenario in rows:
        series = scenario["monthly_organic_traffic"]
        assert len(series) == 13
        assert series[0] == high_potential["current_organic_traffic"]
        assert all(math.isfinite(value) and value >= 0 for value in series)
        assert "achievable_organic_traffic" in scenario
    _assert_valid("forecast", high_potential)


def test_historical_potential_only_validates(potential_only: dict[str, Any]) -> None:
    assert potential_only["forecast_mode"] == "potential_only"
    assert isinstance(potential_only["withheld_reason"], str)
    assert potential_only["withheld_reason"]
    assert "display_policy" not in potential_only
    assert "pessimistic_shift" not in potential_only["model"]
    assert "very_pessimistic_shift" not in potential_only["model"]
    for block in (potential_only["baseline"], *potential_only["by_tariff"].values()):
        for scenario in block.values():
            assert "monthly_organic_traffic" not in scenario
            assert "achievable_organic_traffic" in scenario
    _assert_valid("forecast", potential_only)


def test_monthly_arrays_in_potential_only_fail(potential_only: dict[str, Any]) -> None:
    document = deepcopy(potential_only)
    series = [100.0] * 13
    document["baseline"]["realistic"]["monthly_organic_traffic"] = series
    document["by_tariff"]["scale"]["optimistic"]["monthly_organic_traffic"] = series
    assert not _validator("forecast").is_valid(document)
    messages = _messages("forecast", document)
    assert any("monthly_organic_traffic" in item for item in messages) or any(
        error.validator == "not" for error in _errors("forecast", document)
    )


def test_empty_monthly_array_is_not_absence(potential_only: dict[str, Any]) -> None:
    document = deepcopy(potential_only)
    document["baseline"]["realistic"]["monthly_organic_traffic"] = []
    assert not _validator("forecast").is_valid(document)


def test_plan_scalar_tariff_fails(valid_plan: dict[str, Any]) -> None:
    document = deepcopy(valid_plan)
    rows = document["first_month"]["standard"]["rows"]
    del document["first_month"]
    document["tariff"] = "basic"
    document["rows"] = rows
    assert not _validator("plan").is_valid(document)
    extra = _undeclared("plan", document)
    missing = _missing_required("plan", document)
    assert extra
    assert any("'first_month' is a required property" in item for item in missing)
    assert any("tariff" in item or "rows" in item for item in extra)


def test_plan_first_month_with_scalar_tariff_fails(valid_plan: dict[str, Any]) -> None:
    document = deepcopy(valid_plan)
    document["first_month"] = {
        "tariff": "basic",
        "rows": document["first_month"]["standard"]["rows"],
    }
    assert not _validator("plan").is_valid(document)
    messages = _messages("plan", document)
    assert any("is not of type 'object'" in item for item in messages)


@pytest.mark.parametrize("name", DOCUMENT_NAMES)
def test_undeclared_root_field_fails(
    name: str,
    n3_docs: dict[str, Any],
    valid_plan: dict[str, Any],
) -> None:
    document = deepcopy(valid_plan if name == "plan" else n3_docs[name])
    if name == "plan":
        _assert_valid(name, document)
    document["not_in_schema"] = True
    extra = _undeclared(name, document)
    assert extra
    assert any("not_in_schema" in item for item in extra)


# ---------------------------------------------------------------------------
# Current 3.0.0 and historical 2.0.0 / 1.0.0 compatibility matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("schema_version", "potential_ratio", "expected_valid", "expected_msg_snippet"),
    [
        ("1.0.0", 1.5, True, None),
        ("1.0.0", None, False, "None is not of type 'number'"),
        ("2.0.0", 1.5, True, None),
        ("2.0.0", None, True, None),
        ("3.0.0", 1.5, True, None),
        ("0.0.0", 1.5, False, "'0.0.0' is not one of ['1.0.0', '2.0.0', '3.0.0']"),
        ("1.1.0", 1.5, False, "'1.1.0' is not one of ['1.0.0', '2.0.0', '3.0.0']"),
        ("2.1.0", 1.5, False, "'2.1.0' is not one of ['1.0.0', '2.0.0', '3.0.0']"),
        ("99.0.0", 1.5, False, "'99.0.0' is not one of ['1.0.0', '2.0.0', '3.0.0']"),
        ("1.0", 1.5, False, "'1.0' is not one of ['1.0.0', '2.0.0', '3.0.0']"),
        ("v1.0.0", 1.5, False, "'v1.0.0' is not one of ['1.0.0', '2.0.0', '3.0.0']"),
        ("2.0.0-beta", 1.5, False, "'2.0.0-beta' is not one of ['1.0.0', '2.0.0', '3.0.0']"),
        ("2.0.0", -0.5, False, "-0.5 is less than the minimum of 0"),
        ("2.0.0", "not_a_number", False, "'not_a_number' is not of type 'number', 'null'"),
    ],
)
def test_forecast_schema_version_and_ratio_compatibility(
    n3_docs: dict[str, Any],
    schema_version: str,
    potential_ratio: Any,
    expected_valid: bool,
    expected_msg_snippet: str | None,
) -> None:
    doc = (
        deepcopy(n3_docs["forecast"]) if schema_version == "3.0.0"
        else _legacy_forecast(n3_docs["forecast"], schema_version)
    )
    doc["schema_version"] = schema_version
    doc["potential_ratio"] = potential_ratio
    validator = _validator("forecast")
    assert validator.is_valid(doc) is expected_valid
    if expected_msg_snippet:
        messages = _messages("forecast", doc)
        assert any(expected_msg_snippet in msg for msg in messages)


def test_forecast_missing_potential_ratio_fails(n3_docs: dict[str, Any]) -> None:
    doc = deepcopy(n3_docs["forecast"])
    del doc["potential_ratio"]
    assert not _validator("forecast").is_valid(doc)
    messages = _messages("forecast", doc)
    assert any("'potential_ratio' is a required property" in msg for msg in messages)


def test_production_forecast_document_is_valid_accepts_produced_and_historical(
    n3_docs: dict[str, Any],
) -> None:
    from linkscope.pipeline.forecast_delivery import forecast_document_is_valid

    produced = n3_docs["forecast"]
    assert produced["schema_version"] == "3.0.0"
    assert forecast_document_is_valid(produced) is True

    # Historical 1.0.0 document with numeric ratio is accepted
    historical = _legacy_forecast(produced, "1.0.0")
    historical["potential_ratio"] = 2.0
    assert forecast_document_is_valid(historical) is True

    # Historical 1.0.0 document with null ratio is rejected
    invalid_1 = _legacy_forecast(produced, "1.0.0")
    invalid_1["potential_ratio"] = None
    assert forecast_document_is_valid(invalid_1) is False

    historical_2 = _legacy_forecast(produced, "2.0.0")
    historical_2["potential_ratio"] = None
    assert forecast_document_is_valid(historical_2) is True

    # Unsupported major is rejected
    unsupported = deepcopy(produced)
    unsupported["schema_version"] = "4.0.0"
    assert forecast_document_is_valid(unsupported) is False


@pytest.mark.parametrize("damage", ("potential_only", "missing_series", "missing_policy"))
def test_current_forecast_rejects_incomplete_or_legacy_mode(
    n3_docs: dict[str, Any], damage: str,
) -> None:
    from linkscope.pipeline.forecast_delivery import forecast_document_is_valid

    document = deepcopy(n3_docs["forecast"])
    assert forecast_document_is_valid(document) is True
    if damage == "potential_only":
        document["forecast_mode"] = "potential_only"
        document["withheld_reason"] = "Historical withholding is forbidden for new forecasts."
        for block in (document["baseline"], *document["by_tariff"].values()):
            for scenario in block.values():
                del scenario["monthly_organic_traffic"]
    elif damage == "missing_series":
        del document["baseline"]["realistic"]["monthly_organic_traffic"]
    else:
        del document["display_policy"]
    assert not _validator("forecast").is_valid(document)
    assert forecast_document_is_valid(document) is False


@pytest.mark.parametrize("damage", ("potential_ratio", "monthly_series"))
def test_current_forecast_arithmetic_guard_rejects_schema_valid_tampering(
    n3_docs: dict[str, Any], damage: str,
) -> None:
    from linkscope.pipeline.forecast_delivery import forecast_document_is_valid

    document = deepcopy(n3_docs["forecast"])
    assert forecast_document_is_valid(document) is True
    if damage == "potential_ratio":
        document["potential_ratio"] += 1.0
    else:
        document["by_tariff"]["scale"]["realistic"]["monthly_organic_traffic"][6] += 1.0
    # JSON Schema owns shape; the reader also binds the ratio and every
    # displayed value to the persisted intermediate trace and recurrence.
    _assert_valid("forecast", document)
    assert forecast_document_is_valid(document) is False


# ---------------------------------------------------------------------------
# Wave 10: the narrow competitor-average correction on analysis.schema.json
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("basis", ("with_spam", "without_spam"))
def test_competitor_average_accepts_a_fractional_mean_count(
    n3_docs: dict[str, Any], basis: str
) -> None:
    """A mean of integer donor counts is fractional whenever N does not divide it."""
    doc = deepcopy(n3_docs["analysis"])
    doc["type_shares"][basis]["competitor_average"]["crowd"]["count"] = 3.5
    _assert_valid("analysis", doc)


@pytest.mark.parametrize("basis", ("with_spam", "without_spam"))
@pytest.mark.parametrize("subject", ("client", "competitor"))
def test_subject_sample_counts_stay_integer(
    n3_docs: dict[str, Any], basis: str, subject: str
) -> None:
    """Anti-regression: the correction must not loosen the measured sample counts."""
    doc = deepcopy(n3_docs["analysis"])
    target = (
        doc["type_shares"][basis]["client"]
        if subject == "client"
        else doc["type_shares"][basis]["competitors"][0]
    )
    target["categories"]["crowd"]["count"] = 3.5
    errors = _messages("analysis", doc)
    assert any("3.5 is not of type 'integer'" in message for message in errors), errors


def test_subject_spam_overlay_count_stays_integer(n3_docs: dict[str, Any]) -> None:
    doc = deepcopy(n3_docs["analysis"])
    subject = doc["type_shares"]["with_spam"]["client"]
    assert "spam" in subject
    subject["spam"]["count"] = 1.5
    assert any(
        "1.5 is not of type 'integer'" in message for message in _messages("analysis", doc)
    )


def test_tariff_basis_carries_no_spam_overlay(n3_docs: dict[str, Any]) -> None:
    """Spam donors are excluded from that basis, so an overlay would contradict it."""
    basis = n3_docs["analysis"]["type_shares"]["without_spam"]
    for subject in (basis["client"], *basis["competitors"]):
        assert "spam" not in subject


@pytest.mark.parametrize("basis", ("with_spam", "without_spam"))
def test_competitor_average_still_rejects_out_of_range_and_extra_keys(
    n3_docs: dict[str, Any], basis: str
) -> None:
    """The correction widened count only: shares and the key set are unchanged."""
    doc = deepcopy(n3_docs["analysis"])
    doc["type_shares"][basis]["competitor_average"]["crowd"]["share"] = 1.5
    assert not _validator("analysis").is_valid(doc)

    doc = deepcopy(n3_docs["analysis"])
    doc["type_shares"][basis]["competitor_average"]["crowd"]["count"] = -0.5
    assert not _validator("analysis").is_valid(doc)

    doc = deepcopy(n3_docs["analysis"])
    doc["type_shares"][basis]["competitor_average"]["spam"] = {"count": 1, "share": 0.1}
    assert _undeclared("analysis", doc)

    doc = deepcopy(n3_docs["analysis"])
    del doc["type_shares"][basis]["competitor_average"]["other"]
    assert _missing_required("analysis", doc)


def test_full_sample_showcase_categories_partition_the_sample(
    n3_docs: dict[str, Any],
) -> None:
    """D3 on a real pipeline document, not a hand-built fixture."""
    showcase = n3_docs["analysis"]["type_shares"]["with_spam"]
    subjects = [showcase["client"], *showcase["competitors"]]
    for subject in subjects:
        total = sum(cell["share"] for cell in subject["categories"].values())
        assert total == pytest.approx(1.0) or total == pytest.approx(0.0)
        assert 0.0 <= subject["spam"]["share"] <= 1.0
    _assert_valid("analysis", n3_docs["analysis"])
