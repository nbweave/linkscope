# -*- coding: utf-8 -*-
"""TZ 8 formulas and forecast acceptance invariants."""

from __future__ import annotations

import hashlib
import inspect
import json
import math
from copy import deepcopy
from pathlib import Path

import pytest

import linkscope.modules.forecast as forecast_facade

from linkscope.modules.forecast import (
    DEFAULT_GAMMA,
    DEFAULT_POTENTIAL_THRESHOLD,
    HORIZON,
    K_REALISTIC,
    OVERSHOOT_MULTIPLIER,
    SCENARIO_IDS,
    TARIFF_IDS,
    ForecastSettings,
    achievable,
    ceiling,
    compute_age_difference,
    k_age,
    k_assortment,
    k_links,
    reduced_assortment_ratio,
    run_forecast,
    scenario_coefficients,
    shift_coefficients,
    traffic_series,
)
from linkscope.pipeline.status import DiagnosticCode, ResultStatus

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "manual_example"
SCHEMA_PATH = (
    Path(__file__).resolve().parents[1] / "design" / "schemas" / "forecast.schema.json"
)

    # Client is near competitors: ceiling in (1.3 * current, 3 * current], full mode.
NEAR = {
    "client_organic_traffic": 8000.0,
    "average_competitor_organic_traffic": 16000.0,
    "age_difference_years": 0.0,
    "assortment_ratio": 1.0,
    "link_mass_ratio": 1.0,
    "client_donors": 500.0,
    "average_competitor_donors": 500.0,
}

FIXED_AT = "2026-08-17T00:00:00+00:00"


def _analysis(**overrides: object) -> dict:
    bag = dict(NEAR)
    bag.update(overrides)
    return {"forecast_inputs": bag, "run_id": "test"}


def _tariffs(ls: tuple[float, float, float, float] | None = None, k: float = 0.62) -> dict:
    values = ls if ls is not None else (10.0, 25.0, 50.0, 40.0)
    return {
        "volume": {"k": k, "D": values[3] * k, "L": values[3], "N": 12, "G": 0.0},
        "tariffs": {
            "starter": {"L": values[0]},
            "standard": {"L": values[1]},
            "growth": {"L": values[2]},
            "scale": {"L": values[3]},
        },
    }


def _run(analysis=None, tariffs=None, **settings_kw):
    settings_kw.setdefault("produced_at", FIXED_AT)
    settings_kw.setdefault("run_id", "test")
    return run_forecast(
        analysis if analysis is not None else _analysis(),
        tariffs if tariffs is not None else _tariffs(),
        ForecastSettings(**settings_kw),
    )


def _series(document: dict, tariff: str | None, scenario: str) -> list[float]:
    block = document["baseline"] if tariff is None else document["by_tariff"][tariff]
    return list(block[scenario]["monthly_organic_traffic"])


def _result_digest(result: object) -> str:
    """Hash the complete deterministic result, including versioned display policy."""
    payload = {
        "status": result.status.value,
        "document": result.document,
        "diagnostics": [
            (item.code.value, item.detail) for item in result.diagnostics
        ],
        "potential_ratio": result.potential_ratio,
        "forecast_mode": result.forecast_mode,
        "error": result.error,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def test_forecast_facade_preserves_historical_public_contract() -> None:
    direct_only = {
        "AchievableMode",
        "DiagnosticCode",
        "K_AGE_NUMERATOR",
        "K_LN_MULTIPLIER",
        "LN_OFFSET",
        "ResultStatus",
        "SCHEMA_VERSION",
        "TARIFF_ALIASES",
    }
    expected_star = [
        "DELTA_ASSORTMENT",
        "DEFAULT_GAMMA",
        "DEFAULT_PESSIMISTIC_SHIFT",
        "DEFAULT_POTENTIAL_THRESHOLD",
        "DEFAULT_VERY_PESSIMISTIC_SHIFT",
        "HORIZON",
        "K_REALISTIC",
        "OVERSHOOT_MULTIPLIER",
        "SCENARIO_IDS",
        "SCENARIO_WEIGHTS",
        "TARIFF_IDS",
        "AgeDifference",
        "Diagnostic",
        "ForecastFailed",
        "ForecastResult",
        "ForecastSettings",
        "achievable",
        "ceiling",
        "compute_age_difference",
        "donor_ratio_at_month",
        "donors_at_month",
        "k_age",
        "k_assortment",
        "k_links",
        "reduced_assortment_ratio",
        "run_forecast",
        "scenario_coefficients",
        "shift_coefficients",
        "traffic_series",
    ]
    assert forecast_facade.__all__ == expected_star
    assert all(hasattr(forecast_facade, name) for name in direct_only)
    assert hasattr(forecast_facade, "_document_scenario_order_diagnostics")
    assert str(inspect.signature(forecast_facade.run_forecast)) == (
        "(analysis: 'Mapping[str, Any]', tariffs: 'Mapping[str, Any] | None' = None, "
        "settings: 'ForecastSettings | None' = None) -> 'ForecastResult'"
    )


def test_forecast_v3_result_digests() -> None:
    """Freeze the explicitly migrated v3 envelopes.

    Version/display-policy metadata and the high-potential warning/visibility
    intentionally supersede the pre-split envelope. Numeric-projection hashes
    captured before this repair are checked in test_forecast_visibility_repair;
    the reference formulas below retain their original expectations.
    """
    cases = {
        "full": _run(),
        "missing": _run(
            _analysis(age_difference_years=None, assortment_ratio=None)
        ),
        "potential": _run(
            _analysis(
                client_organic_traffic=1000.0,
                average_competitor_organic_traffic=20000.0,
            )
        ),
        "custom": _run(
            gamma=0.25,
            delta=0.1,
            overshoot_multiplier=1.4,
            pessimistic_shift=1,
            very_pessimistic_shift=2,
            growing_denominator=True,
            k_retention=0.7,
            potential_threshold=100.0,
        ),
    }
    expected = {
        "full": "f2489a9d139222e78267eb34a56170debae48f306e6ace0b019c63cd8b8aa77e",
        "missing": "990d41492b957350bedfe3dc456f68f30d162d4f593a51b6cf5c28f8a50a9fd7",
        "potential": "fe1264d64eaebbf3f4469dfe00ac4909b2e5e9e09f2ff6aa5d406c24e5141bb3",
        "custom": "854cbbc5e86577753ed2e47053fe07e7bab863b0d1f75edfc0cac820d55dc62c",
    }
    assert {name: _result_digest(result) for name, result in cases.items()} == expected


# --- Sections 8.2 / 8.3 formulas ---------------------------------------------


def test_k_age_formula() -> None:
    assert k_age(0.0) == pytest.approx(0.7 / math.log(2.0))
    assert k_age(2.0) == pytest.approx(0.7 / math.log(4.0))
    with pytest.raises(ValueError):
        k_age(-0.1)


def test_k_assortment_matches_tz_gamma_one_examples() -> None:
    # TZ 8.3 with gamma=1 and delta=0.3.
    assert k_assortment(3.0, gamma=1.0) == pytest.approx(0.776742, abs=5e-7)
    assert k_assortment(1.0 / 3.0, gamma=1.0) == pytest.approx(0.762568, abs=5e-7)


def test_k_assortment_below_one_is_plain_ln() -> None:
    d = 0.4
    assert reduced_assortment_ratio(d) == d
    assert k_assortment(d) == pytest.approx(math.log(d + 2.0) * 0.9)


def test_k_assortment_delta_plateau() -> None:
    # The penalty does not apply until D = 1 + delta.
    assert reduced_assortment_ratio(1.0) == 1.0
    assert reduced_assortment_ratio(1.3) == 1.0
    assert reduced_assortment_ratio(1.3000001) < 1.0


def test_gamma_is_a_visible_parameter() -> None:
    # Keep the 0.5 default explicit.
    assert DEFAULT_GAMMA == 0.5
    hard = k_assortment(3.0, gamma=1.0)
    soft = k_assortment(3.0, gamma=0.5)
    none = k_assortment(3.0, gamma=0.0)
    assert none == pytest.approx(0.9 * math.log(3.0))
    assert soft > hard
    assert none > soft
    result = _run(gamma=0.25)
    assert result.document is not None
    assert result.document["model"]["gamma_assortment"] == 0.25


def test_k_links_formula() -> None:
    assert k_links(0.0) == pytest.approx(0.9 * math.log(2.0))
    assert k_links(1.0) == pytest.approx(0.9 * math.log(3.0))
    # client-gaming: 3700 / 6000; TZ reports 0.866.
    assert k_links(3700.0 / 6000.0) == pytest.approx(0.866, abs=5e-4)


def test_realistic_curve_is_thirteen_sums_to_one() -> None:
    assert len(K_REALISTIC) == HORIZON == 13
    assert K_REALISTIC[0] == 0.0
    assert K_REALISTIC[1] == 0.0
    assert K_REALISTIC[2] == 0.003
    assert sum(K_REALISTIC) == pytest.approx(1.0)


def test_optimistic_is_one_and_a_half() -> None:
    curves = scenario_coefficients()
    for left, right in zip(curves["optimistic"], K_REALISTIC):
        assert left == pytest.approx(right * 1.5)
    assert sum(curves["optimistic"]) == pytest.approx(1.5)


def test_shift_sums_match_tz() -> None:
    # Actual shift: +1 -> 0.97, +2 -> 0.94.
    assert sum(shift_coefficients(K_REALISTIC, 1)) == pytest.approx(0.97)
    assert sum(shift_coefficients(K_REALISTIC, 2)) == pytest.approx(0.94)
    assert sum(shift_coefficients(K_REALISTIC, 3)) == pytest.approx(0.82)
    assert shift_coefficients(K_REALISTIC, 2)[:2] == (0.0, 0.0)
    assert shift_coefficients(K_REALISTIC, 2)[2:4] == (0.0, 0.0)
    assert shift_coefficients(K_REALISTIC, 2)[4] == 0.003


def test_very_pessimistic_shift_is_parameter() -> None:
    default = scenario_coefficients()
    custom = scenario_coefficients(very_pessimistic_shift=1)
    assert default["very_pessimistic"] == shift_coefficients(K_REALISTIC, 3)
    assert custom["very_pessimistic"] == shift_coefficients(K_REALISTIC, 1)


def test_traffic_recurrence() -> None:
    current = 1000.0
    ach = [1800.0] * HORIZON
    series = traffic_series(current, ach, K_REALISTIC)
    assert series[0] == current
    for month in range(1, HORIZON):
        expected = ach[month] * K_REALISTIC[month] + series[month - 1] - current * K_REALISTIC[month]
        assert series[month] == pytest.approx(expected)
    # Closed form for a fixed ceiling.
    assert series[-1] == pytest.approx(current + (ach[-1] - current) * sum(K_REALISTIC))


def test_first_two_coefficients_hold_the_curve() -> None:
    series = traffic_series(5000.0, [9000.0] * HORIZON, K_REALISTIC)
    assert series[0] == series[1] == 5000.0
    assert series[2] > 5000.0


def test_achievable_inherited_if_is_default() -> None:
    current = 100.0
    potential = 110.0
    # Strict band: current < potential < current * 1.3 distinguishes IF from max.
    assert ForecastSettings().achievable_mode == "if"
    assert achievable(current, potential) == 110.0
    assert achievable(current, potential, mode="if") == 110.0
    assert achievable(current, potential, mode="template_if") == 110.0
    assert achievable(current, potential, mode="max") == 130.0
    # Same-result regions: IF and max coincide outside the strict band.
    assert achievable(current, 200.0, mode="if") == achievable(current, 200.0, mode="max") == 200.0
    assert achievable(200.0, 100.0, mode="if") == achievable(200.0, 100.0, mode="max") == 260.0
    with pytest.raises(ValueError, match="неизвестный achievable_mode"):
        achievable(current, potential, mode="nope")  # type: ignore[arg-type]


# --- Domain age and indexed pages ---------------------------------------------


def test_missing_domain_age_drops_from_mean_not_zero() -> None:
    honest = compute_age_difference(2.0, {"a.com": 10.0, "b.com": None, "c.com": 8.0})
    if_zero = compute_age_difference(2.0, {"a.com": 10.0, "b.com": 0.0, "c.com": 8.0})
    assert honest.years == pytest.approx(7.0)
    assert honest.excluded_domains == ("b.com",)
    assert if_zero.years == pytest.approx(4.0)
    assert honest.years != if_zero.years


def test_missing_client_age_does_not_invent_zero() -> None:
    result = compute_age_difference(None, {"a.com": 10.0, "b.com": 8.0})
    assert result.years is None
    assert result.client_age_missing
    assert result.usable is False


def test_forecast_emits_missing_domain_age() -> None:
    analysis = {
        "run_id": "age",
        "forecast_inputs": {
            **NEAR,
            "age_difference_years": None,
            "client_age_years": 2.0,
            "competitor_age_years": {"a.com": 10.0, "b.com": None, "c.com": 8.0},
        },
    }
    result = _run(analysis)
    assert result.document is not None
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in result.diagnostic_codes()
    assert result.document["model"]["k_age"] == pytest.approx(k_age(7.0))


def test_fractional_age_difference_reaches_formula_without_rounding() -> None:
    client_age = 1.24
    competitor_ages = {"a.com": 3.14, "b.com": 5.26, "c.com": 7.38}
    exact_difference = sum(competitor_ages.values()) / len(competitor_ages) - client_age
    analysis = {
        "run_id": "fractional-age",
        "forecast_inputs": {
            **NEAR,
            "age_difference_years": None,
            "client_age_years": client_age,
            "competitor_age_years": competitor_ages,
        },
    }

    result = _run(analysis)
    assert result.document is not None
    assert result.document["model"]["k_age"] == pytest.approx(
        0.7 / math.log(exact_difference + 2.0)
    )


def test_no_usable_age_excludes_k_age() -> None:
    result = _run(_analysis(age_difference_years=None))
    assert result.document is not None
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in result.diagnostic_codes()
    assert result.document["model"]["k_age"] is None
    # Product without K_age: ceiling = mean * 1 * K_assortment * K_links.
    k_a = k_assortment(1.0)
    k_l = k_links(1.0)
    expected = ceiling(16000.0, 1.0, k_a, k_l)
    assert result.document["achievable_organic_traffic"] == pytest.approx(
        max(expected, 8000.0 * 1.3)
    )


def test_missing_indexed_pages_sets_k_assortment_one() -> None:
    result = _run(_analysis(assortment_ratio=None))
    assert result.document is not None
    assert DiagnosticCode.MISSING_INDEXED_PAGES.value in result.diagnostic_codes()
    assert result.document["model"]["k_assortment"] == 1.0
    two_only = (
        16000.0
        * k_age(0.0)
        * 1.0
        * k_links(1.0)
    )
    assert result.document["achievable_organic_traffic"] == pytest.approx(
        max(two_only, 8000.0 * 1.3)
    )


def test_zero_competitor_mean_traffic_is_failed() -> None:
    result = _run(_analysis(average_competitor_organic_traffic=0.0))
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert result.error is not None
    assert "FAILED" in result.error


def test_zero_competitor_mean_donors_is_failed() -> None:
    result = _run(
        _analysis(
            average_competitor_donors=0.0,
            client_donors=10.0,
            link_mass_ratio=None,
        )
    )
    assert result.status is ResultStatus.FAILED
    assert result.document is None


# --- Section 15.2 acceptance invariants ---------------------------------------


def test_zero_purchase_reproduces_baseline_in_both_achievable_modes() -> None:
    zero = _tariffs((0.0, 0.0, 0.0, 0.0))
    for mode in ("max", "if"):
        result = _run(tariffs=zero, achievable_mode=mode)
        assert result.document is not None
        assert result.forecast_mode == "full"
        for tariff_id in TARIFF_IDS:
            for scenario_id in SCENARIO_IDS:
                assert _series(result.document, tariff_id, scenario_id) == pytest.approx(
                    _series(result.document, None, scenario_id)
                )


def test_zero_purchase_matches_closed_form_for_both_branches() -> None:
    """Zero purchase matches the template baseline for both H6 branches."""
    current = 8000.0
    mean = 16000.0
    k_a = k_age(0.0)
    k_s = k_assortment(1.0)
    k_l = k_links(1.0)
    ceil = ceiling(mean, k_a, k_s, k_l)
    zero = _tariffs((0.0, 0.0, 0.0, 0.0))
    for mode in ("max", "if"):
        ach = achievable(current, ceil, mode=mode, overshoot=OVERSHOOT_MULTIPLIER)
        result = _run(tariffs=zero, achievable_mode=mode)
        assert result.document is not None
        series = _series(result.document, None, "realistic")
        expected = traffic_series(current, [ach] * HORIZON, K_REALISTIC)
        assert series == pytest.approx(expected)
    # Second H6 branch: the client is already above the ceiling.
        ahead = _analysis(
            client_organic_traffic=30000.0,
            average_competitor_organic_traffic=10000.0,
        )
        result_ahead = _run(ahead, zero, achievable_mode=mode)
        assert result_ahead.document is not None
        ahead_series = _series(result_ahead.document, None, "realistic")
        ahead_ach = 30000.0 * 1.3
        assert ahead_series[-1] == pytest.approx(
            30000.0 + (ahead_ach - 30000.0) * sum(K_REALISTIC)
        )
        assert ahead_series == pytest.approx(
            _series(result_ahead.document, "starter", "realistic")
        )


def test_larger_purchase_does_not_reduce_forecast_in_max_mode() -> None:
    # Max-mode control: inherited IF is not globally monotone in the strict band.
    growths = (0.0, 5.0, 15.0, 40.0, 80.0)
    documents = []
    for growth in growths:
        tariffs = {
            "volume": {"k": 1.0, "D": growth, "L": growth, "N": 12, "G": 0.0},
            "tariffs": {
                "starter": {"D_monthly": growth},
                "standard": {"D_monthly": growth},
                "growth": {"D_monthly": growth},
                "scale": {"D_monthly": growth},
            },
        }
        result = _run(tariffs=tariffs, achievable_mode="max")
        assert result.document is not None
        assert result.forecast_mode == "full"
        documents.append(result.document)
    for smaller, larger in zip(documents, documents[1:]):
        for scenario_id in SCENARIO_IDS:
            left = _series(smaller, "growth", scenario_id)
            right = _series(larger, "growth", scenario_id)
            for month in range(HORIZON):
                assert right[month] >= left[month] - 1e-9


def test_tariffs_ordered_like_volume() -> None:
    result = _run()
    assert result.document is not None
    assert result.forecast_mode == "full"
    volumes = {
        "starter": 10.0, "standard": 25.0, "growth": 50.0, "scale": 40.0,
    }
    year_end = {
        tariff_id: _series(result.document, tariff_id, "realistic")[-1]
        for tariff_id in TARIFF_IDS
    }
    ordered = sorted(TARIFF_IDS, key=lambda name: (volumes[name], name))
    for prev, nxt in zip(ordered, ordered[1:]):
        if volumes[nxt] > volumes[prev]:
            assert year_end[nxt] >= year_end[prev] - 1e-9
        else:
            assert year_end[nxt] == pytest.approx(year_end[prev])
    assert year_end["starter"] <= year_end["standard"] <= year_end["growth"]
    assert year_end["standard"] <= year_end["scale"] <= year_end["growth"]


def test_scenarios_ordered_very_pessimistic_to_optimistic() -> None:
    result = _run()
    assert result.document is not None
    assert result.forecast_mode == "full"
    order = (
        "very_pessimistic",
        "pessimistic",
        "realistic",
        "optimistic",
    )
    for tariff_id in (None, *TARIFF_IDS):
        rows = [_series(result.document, tariff_id, name) for name in order]
        for month in range(HORIZON):
            column = [row[month] for row in rows]
            assert column[0] <= column[1] <= column[2] <= column[3] + 1e-9


def test_no_negatives_or_empty_cells() -> None:
    result = _run()
    assert result.document is not None
    assert result.forecast_mode == "full"
    for tariff_id in (None, *TARIFF_IDS):
        block = (
            result.document["baseline"]
            if tariff_id is None
            else result.document["by_tariff"][tariff_id]
        )
        for scenario_id in SCENARIO_IDS:
            series = block[scenario_id]["monthly_organic_traffic"]
            assert series is not None
            assert len(series) == HORIZON
            assert all(value is not None for value in series)
            assert all(math.isfinite(value) and value >= 0.0 for value in series)
            assert None not in series


def test_month_zero_is_current_traffic() -> None:
    result = _run()
    assert result.document is not None
    for tariff_id in (None, *TARIFF_IDS):
        for scenario_id in SCENARIO_IDS:
            assert _series(result.document, tariff_id, scenario_id)[0] == 8000.0


# --- Warning-only potential policy and historical client-gaming inputs ------------


def test_high_potential_warns_and_keeps_monthly_arrays() -> None:
    analysis = _analysis(
        client_organic_traffic=1000.0,
        average_competitor_organic_traffic=20000.0,
        link_mass_ratio=1.0,
        client_donors=100.0,
        average_competitor_donors=100.0,
    )
    result = _run(analysis)
    assert result.document is not None
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result.forecast_mode == "full"
    assert result.potential_ratio is not None
    assert result.potential_ratio > DEFAULT_POTENTIAL_THRESHOLD
    assert result.document["forecast_mode"] == "full"
    assert result.document["withheld_reason"] is None
    assert len(result.document["baseline"]["realistic"]["monthly_organic_traffic"]) == HORIZON
    for tariff_id in TARIFF_IDS:
        for scenario_id in SCENARIO_IDS:
            cell = result.document["by_tariff"][tariff_id][scenario_id]
            assert len(cell["monthly_organic_traffic"]) == HORIZON
            assert cell["achievable_organic_traffic"] >= 0
    codes = result.diagnostic_codes()
    assert DiagnosticCode.FORECAST_HIGH_POTENTIAL.value in codes
    assert DiagnosticCode.FORECAST_POTENTIAL_ONLY.value not in codes


def test_potential_threshold_is_parameter() -> None:
    analysis = _analysis(
        client_organic_traffic=1000.0,
        average_competitor_organic_traffic=20000.0,
    )
    tripped = _run(analysis, potential_threshold=3.0)
    held = _run(analysis, potential_threshold=100.0)
    assert tripped.forecast_mode == "full"
    assert held.forecast_mode == "full"
    assert held.document is not None and tripped.document is not None
    assert held.document["baseline"]["realistic"]["monthly_organic_traffic"]
    assert tripped.document["display_policy"]["high_potential"] is True
    assert held.document["display_policy"]["high_potential"] is False
    assert tripped.document["baseline"] == held.document["baseline"]
    assert tripped.document["by_tariff"] == held.document["by_tariff"]


def test_client_gaming_fixture_shows_calculated_series_with_potential_warning() -> None:
    analysis = json.loads((FIXTURE_DIR / "analysis.json").read_text(encoding="utf-8"))
    tariffs = json.loads((FIXTURE_DIR / "tariffs.json").read_text(encoding="utf-8"))
    result = _run(analysis, tariffs, k_retention=0.62, run_id="client-gaming")
    assert result.document is not None
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result.forecast_mode == "full"
    assert result.document["forecast_mode"] == "full"
    assert result.document["current_organic_traffic"] == pytest.approx(5900.0)
    assert result.document["potential_ratio"] > 3.0
    # 5900 versus about 304471 gives a ratio near 45 even without age or assortment.
    assert result.document["potential_ratio"] == pytest.approx(44.675, abs=0.05)
    assert result.document["withheld_reason"] is None
    assert len(result.document["baseline"]["realistic"]["monthly_organic_traffic"]) == HORIZON
    assert DiagnosticCode.FORECAST_HIGH_POTENTIAL.value in result.diagnostic_codes()
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in result.diagnostic_codes()
    assert DiagnosticCode.MISSING_INDEXED_PAGES.value in result.diagnostic_codes()
    # Its magnitude stays unchanged; owner authority changes warning semantics.
    assert DEFAULT_POTENTIAL_THRESHOLD == 3.0


def test_client_gaming_keeps_calculated_series_and_missing_input_disclosures() -> None:
    analysis = json.loads((FIXTURE_DIR / "analysis.json").read_text(encoding="utf-8"))
    result = _run(analysis, _tariffs(), k_retention=0.62)
    assert result.forecast_mode == "full"
    assert result.document is not None
    assert result.document["model"]["k_age"] is None
    assert result.document["model"]["k_assortment"] == 1.0
    for tariff in (None, *TARIFF_IDS):
        for scenario in SCENARIO_IDS:
            values = _series(result.document, tariff, scenario)
            assert len(values) == HORIZON
            assert all(math.isfinite(value) and value >= 0 for value in values)


# --- Purchase relationship and remaining decisions ----------------------------


def test_purchase_raises_k_links_over_months() -> None:
    result = _run()
    assert result.document is not None
    base = _series(result.document, None, "realistic")
    maximum = _series(result.document, "growth", "realistic")
    assert maximum[-1] > base[-1]
    assert maximum[0] == base[0] == 8000.0
    assert maximum[1] == base[1] == 8000.0


def test_denominator_is_still_by_default() -> None:
    # A growing denominator breaks baseline parity at zero purchase.
    zero = _tariffs((0.0, 0.0, 0.0, 0.0))
    analysis = _analysis()
    still = _run(
        analysis,
        {
            **zero,
            "volume": {**zero["volume"], "T_median": 20.0},
        },
        growing_denominator=False,
    )
    growing = _run(
        analysis,
        {
            **zero,
            "volume": {**zero["volume"], "T_median": 20.0},
        },
        growing_denominator=True,
    )
    assert still.document is not None
    assert growing.document is not None
    assert _series(still.document, None, "realistic") == pytest.approx(
        _series(still.document, "growth", "realistic")
    )
    assert _series(growing.document, None, "realistic")[-1] < _series(
        still.document, None, "realistic"
    )[-1]


def test_determinism() -> None:
    first = _run()
    second = _run()
    assert first.document is not None
    assert second.document is not None
    left = deepcopy(first.document)
    right = deepcopy(second.document)
    assert left == right


def test_contract_shape_full() -> None:
    result = _run()
    doc = result.document
    assert doc is not None
    assert doc["schema_version"] == "3.0.0"
    assert doc["forecast_mode"] == "full"
    assert set(doc["by_tariff"]) == set(TARIFF_IDS)
    assert set(doc["baseline"]) == set(SCENARIO_IDS)
    assert doc["withheld_reason"] is None
    assert len(doc["model"]["s_curve"]) == 13
    _assert_schema(doc)


def test_legacy_contract_shape_potential_only_remains_readable() -> None:
    result = _run(
        _analysis(
            client_organic_traffic=500.0,
            average_competitor_organic_traffic=20000.0,
        )
    )
    doc = result.document
    assert doc is not None
    doc["schema_version"] = "2.0.0"
    doc.pop("display_policy")
    doc["model"].pop("pessimistic_shift")
    doc["model"].pop("very_pessimistic_shift")
    doc["forecast_mode"] = "potential_only"
    doc["diagnostics"] = [{"code": "FORECAST_POTENTIAL_ONLY"}]
    doc["withheld_reason"] = "Historical potential-only artifact; monthly arrays were withheld."
    for block in (doc["baseline"], *doc["by_tariff"].values()):
        for scenario in block.values():
            scenario.pop("monthly_organic_traffic")
    assert doc["forecast_mode"] == "potential_only"
    assert isinstance(doc["withheld_reason"], str) and doc["withheld_reason"]
    _assert_schema(doc)


def test_metric_value_objects_are_accepted() -> None:
    analysis = {
        "run_id": "mv",
        "forecast_inputs": {
            "client_organic_traffic": {"available": True, "value": 8000.0},
            "average_competitor_organic_traffic": {"available": True, "value": 16000.0},
            "age_difference_years": {"available": True, "value": 0.0},
            "assortment_ratio": {"available": True, "value": 1.0},
            "link_mass_ratio": {"available": True, "value": 1.0},
            "client_donors": 500.0,
            "average_competitor_donors": 500.0,
        },
    }
    result = _run(analysis)
    assert result.status is not ResultStatus.FAILED
    assert result.document is not None
    assert result.document["current_organic_traffic"] == 8000.0


def _assert_schema(document: dict) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(document)


# --- Zero-traffic forecast honesty: potential_ratio is null, never a number ----


def test_potential_ratio_is_none_when_current_traffic_is_zero() -> None:
    """D2: a measured zero has no ratio, but its absolute recurrence is defined.

    The undefined relative ratio stays null on the wire. It must not withhold the
    monthly scenarios, whose recurrence never divides by the baseline.
    """
    result = _run(
        _analysis(
            client_organic_traffic=0.0,
            average_competitor_organic_traffic=20000.0,
        )
    )
    doc = result.document
    assert doc is not None
    assert doc["schema_version"] == "3.0.0"
    assert doc["forecast_mode"] == "full"
    assert result.forecast_mode == "full"
    assert doc["potential_ratio"] is None
    assert result.potential_ratio is None
    assert doc["withheld_reason"] is None
    assert "potential_ratio_undefined" not in doc
    assert doc["current_organic_traffic"] == 0.0
    assert doc["achievable_organic_traffic"] > 0
    assert not any(
        d.code == DiagnosticCode.FORECAST_POTENTIAL_ONLY.value for d in result.diagnostics
    )
    for detail in (doc["withheld_reason"], *(d.detail for d in result.diagnostics)):
        low = (detail or "").lower()
        assert "втрое" not in low
        assert "в 3 раза" not in low
        assert "в три раза" not in low
        assert "гарант" not in low
    _assert_schema(doc)


def test_zero_current_traffic_keeps_absolute_monthly_scenarios() -> None:
    """Anti-regression for D2: the full-mode series exist and start at the measured zero."""
    result = _run(
        _analysis(
            client_organic_traffic=0.0,
            average_competitor_organic_traffic=20000.0,
        )
    )
    doc = result.document
    assert doc is not None
    blocks = [doc["baseline"], *(doc["by_tariff"][tariff_id] for tariff_id in TARIFF_IDS)]
    for block in blocks:
        for scenario_id in SCENARIO_IDS:
            series = block[scenario_id]["monthly_organic_traffic"]
            assert len(series) == HORIZON
            assert series[0] == 0.0
            assert all(math.isfinite(value) and value >= 0 for value in series)
            assert series == sorted(series)
        # A zero start must not flatten the whole horizon into zeros.
        assert block["realistic"]["monthly_organic_traffic"][-1] > 0
    _assert_schema(doc)


@pytest.mark.parametrize("current", [1.0, 8000.0])
def test_positive_current_traffic_keeps_its_ratio_and_mode(current: float) -> None:
    """Anti-regression: the measured-zero shortcut must not touch a positive baseline."""
    result = _run(
        _analysis(
            client_organic_traffic=current,
            average_competitor_organic_traffic=16000.0,
        )
    )
    doc = result.document
    assert doc is not None
    assert doc["forecast_mode"] == "full"
    assert isinstance(doc["potential_ratio"], float)
    assert doc["potential_ratio"] > 0
    assert doc["withheld_reason"] is None
    _assert_schema(doc)


@pytest.mark.parametrize("current", [None, -1.0])
def test_missing_and_negative_current_traffic_still_fail_closed(current: object) -> None:
    """Anti-regression: the shortcut compares to a measured zero, not to absent data."""
    result = _run(_analysis(client_organic_traffic=current))
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert result.forecast_mode is None


def test_potential_ratio_zero_traffic_json_round_trip_keeps_null(tmp_path: Path) -> None:
    result = _run(
        _analysis(
            client_organic_traffic=0.0,
            average_competitor_organic_traffic=20000.0,
        )
    )
    doc = result.document
    assert doc is not None
    path = tmp_path / "forecast.json"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    reloaded = json.loads(path.read_text(encoding="utf-8"))
    assert reloaded["potential_ratio"] is None
    _assert_schema(reloaded)


def test_potential_ratio_stays_a_positive_float_for_an_ordinary_finite_case() -> None:
    result = _run()
    doc = result.document
    assert doc is not None
    assert isinstance(doc["potential_ratio"], float)
    assert doc["potential_ratio"] > 0
    assert isinstance(result.potential_ratio, float)
    assert result.potential_ratio > 0
    _assert_schema(doc)


def test_high_potential_warning_can_coexist_with_a_base_ratio_below_threshold() -> None:
    """The warning observes intermediate achievable traffic across months/tariffs.

    potential_ratio remains achievable_m0/current and is never mislabeled as a
    displayed maximum or as the value that crossed the warning threshold.
    """
    from linkscope.modules._client_numbers import display_numbers
    from linkscope.reporting.delivery import _potential_only_text

    result = _run(
        _analysis(
            client_organic_traffic=8000.0,
            average_competitor_organic_traffic=24000.0,
        )
    )
    document = result.document
    assert document is not None
    assert document["forecast_mode"] == "full"
    assert document["display_policy"]["high_potential"] is True
    ratio = document["potential_ratio"]
    assert ratio is not None and ratio < DEFAULT_POTENTIAL_THRESHOLD

    text = _potential_only_text(document)
    assert "втрое" not in text.lower()
    assert "гарант" not in text.lower()

    # The legacy explanation helper still labels the base quantity truthfully.
    shown_ratio = display_numbers({"ratio": ratio}, anchors=(0, 1))["ratio"]
    assert f"{shown_ratio} превышает порог" not in text
    assert "порог" not in text
    assert shown_ratio in text

    assert document["withheld_reason"] is None
    detail = next(
        item.detail for item in result.diagnostics
        if item.code is DiagnosticCode.FORECAST_HIGH_POTENTIAL
    )
    assert "intermediate achievable traffic" in detail
    assert "monthly scenarios are shown in full" in detail
    assert f"{shown_ratio} превышает порог" not in detail
    assert "максималь" not in detail


def test_evaluate_potential_never_states_a_cause_or_excess_it_cannot_support() -> None:
    """The three narrow branches where the old wording contradicted its own numbers."""
    from linkscope.forecast.engine import _evaluate_potential
    from linkscope.forecast.models import ForecastFailed

    _ratio, high, diag = _evaluate_potential(100.0, 250.0, 300.00001, 3.0)
    assert high is True and diag is not None
    assert "3 превышает порог 3" not in diag.detail
    assert "не выводится" not in diag.detail

    ratio, high, diag = _evaluate_potential(1e-320, 500.0, 500.0, 3.0)
    assert ratio is None and high is True and diag is not None
    assert "zero" not in diag.detail
    assert "not finite" in diag.detail
    assert "inf" not in diag.detail

    # A measured zero with a finite recurrence is no longer withheld at all: it
    # has no ratio, and the absolute scenarios do not need one.
    assert _evaluate_potential(0.0, 500.0, 500.0, 3.0) == (None, False, None)

    # Actual nonfinite model quantities are failed calculations, never a
    # fabricated potential-only document with missing invalid monthly data.
    for current, base, maximum in (
        (100.0, float("inf"), float("inf")),
        (100.0, 250.0, float("inf")),
        (0.0, float("inf"), float("inf")),
    ):
        with pytest.raises(ForecastFailed, match="non-finite"):
            _evaluate_potential(current, base, maximum, 3.0)
