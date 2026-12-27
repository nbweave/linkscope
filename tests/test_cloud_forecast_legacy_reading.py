"""Historical signed monthly output stays readable without gaining readiness."""

from __future__ import annotations

import io
import json
import math
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from openpyxl import Workbook, load_workbook

from linkscope.forecast.constants import SCENARIO_IDS, TARIFF_IDS
from linkscope.forecast.diagnostics import document_scenario_order_diagnostics
from linkscope.forecast.engine import run_forecast
from linkscope.forecast.models import ForecastSettings
from linkscope.pipeline.forecast_delivery import (
    client_forecast_delivery_ready,
    forecast_document_is_valid,
)
from linkscope.pipeline.manifest import build_run_manifest, verify_stored_manifest_identity
from linkscope.pipeline.settings import PipelineSettings
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.reporting.delivery import render_forecast, render_forecast_links
from linkscope.reporting.errors import ReportError

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "design/schemas/forecast.schema.json").read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=FormatChecker())

# Exact old-engine output reproduced from Git base 22008bd4e916ece9f08ef52ac0ce0c25b906f835:
# current=100, competitor traffic=1, age difference=0, assortment=1,
# donors=100:100, no purchases, inherited IF, overshoot_multiplier=0.1.
# Keep the signed values as evidence, independent of the current producer.
LEGACY_SERIES = {
    "very_pessimistic": [
        100.0, 100.0, 100.0, 100.0, 100.0, 99.73, 99.1, 97.3, 93.7,
        82.9, 66.7, 42.400000000000006, 26.200000000000003,
    ],
    "pessimistic": [
        100.0, 100.0, 100.0, 100.0, 99.73, 99.1, 97.3, 93.7, 82.9,
        66.7, 42.400000000000006, 26.200000000000003, 15.400000000000002,
    ],
    "realistic": [
        100.0, 100.0, 99.73, 99.1, 97.3, 93.7, 82.9, 66.7,
        42.400000000000006, 26.200000000000003, 15.400000000000002,
        12.700000000000003, 10.000000000000004,
    ],
    "optimistic": [
        100.0, 100.0, 99.595, 98.65, 95.95, 90.55, 74.35, 50.05,
        13.599999999999994, -10.700000000000006, -26.900000000000006,
        -30.950000000000006, -35.00000000000001,
    ],
}


def _legacy_negative(version: str) -> dict:
    block = {
        scenario: {"monthly_organic_traffic": list(values), "achievable_organic_traffic": 10.0}
        for scenario, values in LEGACY_SERIES.items()
    }
    return {
        "schema_version": version,
        "run_id": "legacy-negative-base",
        "produced_at": "2026-10-07T00:00:00+00:00",
        "diagnostics": [],
        "forecast_mode": "full",
        "potential_ratio": 0.1,
        "withheld_reason": None,
        "current_organic_traffic": 100.0,
        "achievable_organic_traffic": 10.0,
        "model": {"overshoot_multiplier": 0.1},
        "baseline": deepcopy(block),
        "by_tariff": {tariff: deepcopy(block) for tariff in TARIFF_IDS},
    }


def _analysis(mean_traffic: float = 1.0) -> dict:
    return {
        "run_id": "legacy-negative-base",
        "forecast_inputs": {
            "client_organic_traffic": 100.0,
            "average_competitor_organic_traffic": mean_traffic,
            "age_difference_years": 0.0,
            "assortment_ratio": 1.0,
            "client_donors": 100.0,
            "average_competitor_donors": 100.0,
        },
    }


@pytest.fixture(scope="module")
def manifest() -> dict:
    evidence = build_run_manifest(
        domain="client.example",
        competitors=["rival.example"],
        source="fixture",
        settings=PipelineSettings(geo="tier1", vertical="standard", achievable_mode="if"),
        page_checks=None,
        reference_mode=False,
        run_id="legacy-negative-base",
    )
    assert verify_stored_manifest_identity(evidence)
    return evidence


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
def test_exact_legacy_signed_arrays_validate_and_render_unchanged(version: str) -> None:
    document = _legacy_negative(version)
    before = deepcopy(document)
    VALIDATOR.validate(document)
    assert forecast_document_is_valid(document)
    assert json.loads(json.dumps(document, allow_nan=False)) == document
    assert LEGACY_SERIES["optimistic"][-1] == -35.00000000000001
    workbook = Workbook()
    for render, names in (
        (render_forecast, ["baseline"]),
        (render_forecast_links, list(TARIFF_IDS)),
    ):
        sheet = render(workbook, document)
        starts = [row for row in range(1, sheet.max_row + 1)
                  if sheet.cell(row, 1).value == "0 (текущее)"]
        assert len(starts) == len(names)
        for start in starts:
            for column, scenario in enumerate(SCENARIO_IDS, start=2):
                assert [sheet.cell(start + month, column).value for month in range(13)] == (
                    LEGACY_SERIES[scenario]
                )
    assert document == before
    stream = io.BytesIO()
    workbook.save(stream)
    stream.seek(0)
    restored = load_workbook(stream)
    for sheet in workbook:
        for row in sheet:
            for cell in row:
                actual = restored[sheet.title][cell.coordinate].value
                if isinstance(cell.value, float):
                    assert math.isclose(actual, cell.value, rel_tol=1e-14)
                else:
                    assert actual == cell.value


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
def test_readable_legacy_inversions_remain_delivery_blockers(version: str, manifest: dict) -> None:
    document = _legacy_negative(version)
    assert forecast_document_is_valid(document)
    observed = document_scenario_order_diagnostics(document)
    assert len(observed) == 10
    assert all(item.code is DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN for item in observed)
    assert not client_forecast_delivery_ready(document, manifest)


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
@pytest.mark.parametrize("bad", [None, True, math.nan, math.inf, "-1", "short", "long", "missing"])
def test_legacy_reader_still_requires_complete_finite_numeric_arrays(version: str, bad) -> None:
    document = _legacy_negative(version)
    for block in (document["baseline"], document["by_tariff"]["scale"]):
        row = block["optimistic"]
        if bad == "missing":
            row.pop("monthly_organic_traffic")
        elif bad == "short":
            row["monthly_organic_traffic"].pop()
        elif bad == "long":
            row["monthly_organic_traffic"].append(0.0)
        else:
            row["monthly_organic_traffic"][12] = bad
    assert not forecast_document_is_valid(document)
    for render in (render_forecast, render_forecast_links):
        with pytest.raises(ReportError):
            render(Workbook(), document)


def test_current_producer_refuses_exact_historical_negative_result() -> None:
    result = run_forecast(_analysis(), {}, ForecastSettings(overshoot_multiplier=0.1))
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert result.forecast_mode is None
    assert "baseline/optimistic" in result.error


@pytest.mark.parametrize("negative", [-35.00000000000001, math.nextafter(0.0, -math.inf)])
def test_v3_schema_and_both_renderers_refuse_signed_monthly_output(negative: float) -> None:
    document = run_forecast(_analysis(200.0), {}).document
    assert document is not None and forecast_document_is_valid(document)
    for block in (document["baseline"], document["by_tariff"]["scale"]):
        block["optimistic"]["monthly_organic_traffic"][12] = negative
    assert not VALIDATOR.is_valid(document)
    assert not forecast_document_is_valid(document)
    for render in (render_forecast, render_forecast_links):
        with pytest.raises(ReportError):
            render(Workbook(), document)


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
def test_ordered_legacy_full_control_retains_readiness(version: str, manifest: dict) -> None:
    document = run_forecast(_analysis(200.0), {}).document
    assert document is not None
    document["schema_version"] = version
    document.pop("display_policy")
    document["model"].pop("pessimistic_shift")
    document["model"].pop("very_pessimistic_shift")
    VALIDATOR.validate(document)
    assert not document_scenario_order_diagnostics(document)
    assert client_forecast_delivery_ready(document, manifest)
