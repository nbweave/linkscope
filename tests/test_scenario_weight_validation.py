# -*- coding: utf-8 -*-
"""Direct tests for scenario weight validation and renderer error paths."""

from __future__ import annotations

from typing import Any

import openpyxl
import pytest

from linkscope.reporting.contracts import DEFAULT_SCENARIO_WEIGHTS, TARIFF_IDS
from linkscope.reporting.delivery import (
    _scenario_weights,
    render_forecast,
    render_forecast_links,
)
from linkscope.reporting.errors import ReportError


def _full_forecast(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "forecast_mode": "full",
        "baseline": {
            "very_pessimistic": {"monthly_organic_traffic": [100.0] * 13},
            "pessimistic": {"monthly_organic_traffic": [200.0] * 13},
            "realistic": {"monthly_organic_traffic": [300.0] * 13},
            "optimistic": {"monthly_organic_traffic": [400.0] * 13},
        },
        "by_tariff": {
            tid: {
                "very_pessimistic": {"monthly_organic_traffic": [110.0] * 13},
                "pessimistic": {"monthly_organic_traffic": [220.0] * 13},
                "realistic": {"monthly_organic_traffic": [330.0] * 13},
                "optimistic": {"monthly_organic_traffic": [440.0] * 13},
            }
            for tid in TARIFF_IDS
        },
    }
    doc.update(overrides)
    return doc


def _potential_only_forecast(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "forecast_mode": "potential_only",
        "potential_ratio": 3.8,
        "withheld_reason": "ceiling exceeds 3x current",
        "current_organic_traffic": 1000.0,
        "achievable_organic_traffic": 5000.0,
        "baseline": {
            "very_pessimistic": {"achievable_organic_traffic": 4000.0},
            "pessimistic": {"achievable_organic_traffic": 4500.0},
            "realistic": {"achievable_organic_traffic": 5000.0},
            "optimistic": {"achievable_organic_traffic": 5500.0},
        },
        "by_tariff": {
            tid: {
                "very_pessimistic": {"achievable_organic_traffic": 4000.0},
                "pessimistic": {"achievable_organic_traffic": 4500.0},
                "realistic": {"achievable_organic_traffic": 5000.0},
                "optimistic": {"achievable_organic_traffic": 5500.0},
            }
            for tid in TARIFF_IDS
        },
    }
    doc.update(overrides)
    return doc


MALFORMED_WEIGHT_CASES = [
    # null / None
    None,
    # non-mapping types
    [0.05, 0.20, 0.55, 0.20],
    (0.05, 0.20, 0.55, 0.20),
    "0.05,0.20,0.55,0.20",
    123,
    True,
    False,
    # missing scenario keys
    {},
    {"very_pessimistic": 0.05, "pessimistic": 0.20, "realistic": 0.55},
    {"very_pessimistic": 0.05, "pessimistic": 0.20, "optimistic": 0.20},
    {"pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": 0.05, "realistic": 0.55, "optimistic": 0.20},
    # extra / unknown scenario keys
    {
        "very_pessimistic": 0.05,
        "pessimistic": 0.20,
        "realistic": 0.55,
        "optimistic": 0.20,
        "unexpected": 0.10,
    },
    {
        "very_pessimistic": 0.05,
        "pessimistic": 0.20,
        "realistic": 0.55,
        "optimistic": 0.20,
        "extra_a": 0.10,
        "extra_b": 0.20,
    },
    # boolean values inside mapping
    {"very_pessimistic": True, "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": 0.05, "pessimistic": False, "realistic": 0.55, "optimistic": 0.20},
    # nonnumeric / invalid types inside mapping
    {"very_pessimistic": "0.05", "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": None, "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": [0.05], "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": {}, "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    # nonfinite values
    {"very_pessimistic": float("nan"), "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": float("inf"), "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": float("-inf"), "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    # outside 0..1 range
    {"very_pessimistic": -0.1, "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": -0.0001, "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": 1.0001, "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": 1.1, "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": 5.0, "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
    {"very_pessimistic": -5.0, "pessimistic": 0.20, "realistic": 0.55, "optimistic": 0.20},
]


# ---------------------------------------------------------------------------
# Direct _scenario_weights unit tests
# ---------------------------------------------------------------------------


def test_scenario_weights_absent_uses_defaults() -> None:
    assert _scenario_weights({}) == dict(DEFAULT_SCENARIO_WEIGHTS)
    assert _scenario_weights({"forecast_mode": "full"}) == dict(DEFAULT_SCENARIO_WEIGHTS)


def test_scenario_weights_valid_custom_and_boundary_values() -> None:
    custom = {
        "very_pessimistic": 0.10,
        "pessimistic": 0.30,
        "realistic": 0.40,
        "optimistic": 0.20,
    }
    assert _scenario_weights({"scenario_weights": custom}) == custom

    zero_one_boundary = {
        "very_pessimistic": 0.0,
        "pessimistic": 0.0,
        "realistic": 1.0,
        "optimistic": 0.0,
    }
    assert _scenario_weights({"scenario_weights": zero_one_boundary}) == zero_one_boundary

    int_boundary = {
        "very_pessimistic": 0,
        "pessimistic": 0,
        "realistic": 1,
        "optimistic": 0,
    }
    assert _scenario_weights({"scenario_weights": int_boundary}) == {
        "very_pessimistic": 0.0,
        "pessimistic": 0.0,
        "realistic": 1.0,
        "optimistic": 0.0,
    }


def test_scenario_weights_extra_key_raises_report_error_with_key_name() -> None:
    weights = {
        "very_pessimistic": 0.05,
        "pessimistic": 0.20,
        "realistic": 0.55,
        "optimistic": 0.20,
        "unexpected_key": 0.10,
    }
    with pytest.raises(ReportError, match="unexpected_key"):
        _scenario_weights({"scenario_weights": weights})


def test_scenario_weights_multiple_extra_keys_raise_report_error_with_key_names() -> None:
    weights = {
        "very_pessimistic": 0.05,
        "pessimistic": 0.20,
        "realistic": 0.55,
        "optimistic": 0.20,
        "alpha_extra": 0.01,
        "beta_extra": 0.02,
    }
    with pytest.raises(ReportError) as exc_info:
        _scenario_weights({"scenario_weights": weights})
    msg = str(exc_info.value)
    assert "alpha_extra" in msg
    assert "beta_extra" in msg


def test_scenario_weights_missing_key_raises_report_error_with_missing_name() -> None:
    weights = {
        "very_pessimistic": 0.05,
        "pessimistic": 0.20,
        "realistic": 0.55,
    }
    with pytest.raises(ReportError, match="optimistic"):
        _scenario_weights({"scenario_weights": weights})


@pytest.mark.parametrize("malformed", MALFORMED_WEIGHT_CASES)
def test_scenario_weights_malformed_raises_report_error(malformed: Any) -> None:
    with pytest.raises(ReportError):
        _scenario_weights({"scenario_weights": malformed})


# ---------------------------------------------------------------------------
# render_forecast tests
# ---------------------------------------------------------------------------


def test_render_forecast_absent_weights_renders_defaults() -> None:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    ws = render_forecast(wb, _full_forecast())
    headers = [ws.cell(row=2, column=col).value for col in range(2, 6)]
    assert headers == [
        "Очень пессимистичный (доля сценария 5%)",
        "Пессимистичный (доля сценария 20%)",
        "Реалистичный (доля сценария 55%)",
        "Оптимистичный (доля сценария 20%)",
    ]


def test_render_forecast_potential_only_absent_weights_succeeds() -> None:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    ws = render_forecast(wb, _potential_only_forecast())
    assert ws.title == "Прогноз"
    assert ws.cell(row=1, column=1).value == "Прогноз (только потенциал)"


def test_render_forecast_valid_custom_and_boundary_weights() -> None:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    forecast = _full_forecast(
        scenario_weights={
            "very_pessimistic": 0.0,
            "pessimistic": 0.0,
            "realistic": 1.0,
            "optimistic": 0.0,
        }
    )
    ws = render_forecast(wb, forecast)
    headers = [ws.cell(row=2, column=col).value for col in range(2, 6)]
    assert headers == [
        "Очень пессимистичный (доля сценария 0%)",
        "Пессимистичный (доля сценария 0%)",
        "Реалистичный (доля сценария 100%)",
        "Оптимистичный (доля сценария 0%)",
    ]


def test_render_forecast_full_mode_extra_keys_raise_report_error() -> None:
    wb = openpyxl.Workbook()
    forecast = _full_forecast(
        scenario_weights={
            "very_pessimistic": 0.05,
            "pessimistic": 0.20,
            "realistic": 0.55,
            "optimistic": 0.20,
            "extra_key": 0.10,
        }
    )
    with pytest.raises(ReportError, match="extra_key"):
        render_forecast(wb, forecast)


def test_render_forecast_potential_only_mode_extra_keys_raise_report_error() -> None:
    wb = openpyxl.Workbook()
    forecast = _potential_only_forecast(
        scenario_weights={
            "very_pessimistic": 0.05,
            "pessimistic": 0.20,
            "realistic": 0.55,
            "optimistic": 0.20,
            "extra_key": 0.10,
        }
    )
    with pytest.raises(ReportError, match="extra_key"):
        render_forecast(wb, forecast)


@pytest.mark.parametrize("malformed", MALFORMED_WEIGHT_CASES)
def test_render_forecast_full_mode_malformed_weights_raise_report_error(
    malformed: Any,
) -> None:
    wb = openpyxl.Workbook()
    forecast = _full_forecast(scenario_weights=malformed)
    with pytest.raises(ReportError):
        render_forecast(wb, forecast)


@pytest.mark.parametrize("malformed", MALFORMED_WEIGHT_CASES)
def test_render_forecast_potential_only_mode_malformed_weights_raise_report_error(
    malformed: Any,
) -> None:
    wb = openpyxl.Workbook()
    forecast = _potential_only_forecast(scenario_weights=malformed)
    with pytest.raises(ReportError):
        render_forecast(wb, forecast)


# ---------------------------------------------------------------------------
# render_forecast_links tests
# ---------------------------------------------------------------------------


def test_render_forecast_links_absent_weights_renders_defaults() -> None:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    ws = render_forecast_links(wb, _full_forecast())
    headers = [ws.cell(row=2, column=col).value for col in range(2, 6)]
    assert headers == [
        "Очень пессимистичный (доля сценария 5%)",
        "Пессимистичный (доля сценария 20%)",
        "Реалистичный (доля сценария 55%)",
        "Оптимистичный (доля сценария 20%)",
    ]


def test_render_forecast_links_potential_only_absent_weights_succeeds() -> None:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    ws = render_forecast_links(wb, _potential_only_forecast())
    assert ws.title == "Прогноз с учётом ссылок"
    assert ws.cell(row=1, column=1).value == "Прогноз с учётом ссылок (только потенциал)"


def test_render_forecast_links_valid_custom_and_boundary_weights() -> None:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    forecast = _full_forecast(
        scenario_weights={
            "very_pessimistic": 0.0,
            "pessimistic": 0.0,
            "realistic": 1.0,
            "optimistic": 0.0,
        }
    )
    ws = render_forecast_links(wb, forecast)
    headers = [ws.cell(row=2, column=col).value for col in range(2, 6)]
    assert headers == [
        "Очень пессимистичный (доля сценария 0%)",
        "Пессимистичный (доля сценария 0%)",
        "Реалистичный (доля сценария 100%)",
        "Оптимистичный (доля сценария 0%)",
    ]


def test_render_forecast_links_full_mode_extra_keys_raise_report_error() -> None:
    wb = openpyxl.Workbook()
    forecast = _full_forecast(
        scenario_weights={
            "very_pessimistic": 0.05,
            "pessimistic": 0.20,
            "realistic": 0.55,
            "optimistic": 0.20,
            "extra_key": 0.10,
        }
    )
    with pytest.raises(ReportError, match="extra_key"):
        render_forecast_links(wb, forecast)


def test_render_forecast_links_potential_only_mode_extra_keys_raise_report_error() -> None:
    wb = openpyxl.Workbook()
    forecast = _potential_only_forecast(
        scenario_weights={
            "very_pessimistic": 0.05,
            "pessimistic": 0.20,
            "realistic": 0.55,
            "optimistic": 0.20,
            "extra_key": 0.10,
        }
    )
    with pytest.raises(ReportError, match="extra_key"):
        render_forecast_links(wb, forecast)


@pytest.mark.parametrize("malformed", MALFORMED_WEIGHT_CASES)
def test_render_forecast_links_full_mode_malformed_weights_raise_report_error(
    malformed: Any,
) -> None:
    wb = openpyxl.Workbook()
    forecast = _full_forecast(scenario_weights=malformed)
    with pytest.raises(ReportError):
        render_forecast_links(wb, forecast)


@pytest.mark.parametrize("malformed", MALFORMED_WEIGHT_CASES)
def test_render_forecast_links_potential_only_mode_malformed_weights_raise_report_error(
    malformed: Any,
) -> None:
    wb = openpyxl.Workbook()
    forecast = _potential_only_forecast(scenario_weights=malformed)
    with pytest.raises(ReportError):
        render_forecast_links(wb, forecast)
