# -*- coding: utf-8 -*-
"""Independent formula-core regressions for inherited IF versus explicit max.

These cases reconstruct source parity from the recovered spreadsheet IF and
the strict band current < potential < current * 1.3. They keep the band open
or treat the below-potential legacy series as an IF-versus-max falsifier.
"""

from __future__ import annotations

import pytest

from linkscope.modules.forecast import (
    HORIZON,
    K_REALISTIC,
    OVERSHOOT_MULTIPLIER,
    ForecastSettings,
    achievable,
    ceiling,
    k_age,
    k_assortment,
    k_links,
    run_forecast,
    traffic_series,
)

STRICT_CURRENT = 100.0
STRICT_POTENTIAL = 110.0
LEGACY_CURRENT = 30.0
LEGACY_POTENTIAL = 411.6240601
LEGACY_ROUNDED = [30, 30, 31, 34, 41, 57, 103, 171, 274, 343, 389, 400, 412]


def _inherited_if(current: float, potential: float) -> float:
    if current < potential:
        return potential
    return current * OVERSHOOT_MULTIPLIER


def _explicit_max(current: float, potential: float) -> float:
    return max(potential, current * OVERSHOOT_MULTIPLIER)


def _strict_band_analysis() -> dict:
    """Build real inputs whose month-zero ceiling is 110 for current=100."""
    age_diff = 0.0
    assortment_ratio = 1.0
    donor_ratio = 1.0
    mean_traffic = STRICT_POTENTIAL / (
        k_age(age_diff) * k_assortment(assortment_ratio) * k_links(donor_ratio)
    )
    return {
        "run_id": "sa07-strict-band",
        "forecast_inputs": {
            "client_organic_traffic": STRICT_CURRENT,
            "average_competitor_organic_traffic": mean_traffic,
            "age_difference_years": age_diff,
            "assortment_ratio": assortment_ratio,
            "client_donors": 40.0,
            "average_competitor_donors": 40.0,
        },
    }


def test_strict_band_inherited_if_versus_explicit_max() -> None:
    current = STRICT_CURRENT
    potential = STRICT_POTENTIAL
    assert current < potential < current * OVERSHOOT_MULTIPLIER
    assert current * OVERSHOOT_MULTIPLIER == pytest.approx(130.0)
    observed = {
        "default": achievable(current, potential),
        "if": achievable(current, potential, mode="if"),
        "template_if": achievable(current, potential, mode="template_if"),
        "max": achievable(current, potential, mode="max"),
    }
    assert observed == {
        "default": pytest.approx(110.0),
        "if": pytest.approx(110.0),
        "template_if": pytest.approx(110.0),
        "max": pytest.approx(130.0),
    }


def test_forecast_settings_default_mode_is_inherited_if() -> None:
    assert ForecastSettings().achievable_mode == "if"


def test_run_forecast_settings_none_persists_strict_band_if() -> None:
    analysis = _strict_band_analysis()
    mean_traffic = analysis["forecast_inputs"]["average_competitor_organic_traffic"]
    constructed = ceiling(
        mean_traffic,
        k_age(0.0),
        k_assortment(1.0),
        k_links(1.0),
    )
    assert constructed == pytest.approx(STRICT_POTENTIAL)
    assert STRICT_CURRENT < constructed < STRICT_CURRENT * OVERSHOOT_MULTIPLIER

    result = run_forecast(analysis, settings=None)
    document = result.document
    assert document is not None
    persisted_ceiling = ceiling(
        mean_traffic,
        document["model"]["k_age"],
        document["model"]["k_assortment"],
        document["model"]["k_links_month0"],
    )
    assert persisted_ceiling == pytest.approx(STRICT_POTENTIAL)
    assert STRICT_CURRENT < persisted_ceiling < STRICT_CURRENT * OVERSHOOT_MULTIPLIER
    assert document["current_organic_traffic"] == pytest.approx(STRICT_CURRENT)
    assert document["achievable_organic_traffic"] == pytest.approx(STRICT_POTENTIAL)


def test_normal_legacy_path_uses_achievable_without_mode() -> None:
    # Below-potential: IF and max both select potential. Control, not a falsifier.
    assert LEGACY_POTENTIAL >= LEGACY_CURRENT * OVERSHOOT_MULTIPLIER
    selected = achievable(LEGACY_CURRENT, LEGACY_POTENTIAL)
    series = traffic_series(
        LEGACY_CURRENT,
        [selected] * HORIZON,
        K_REALISTIC,
    )
    assert [round(value) for value in series] == LEGACY_ROUNDED


@pytest.mark.parametrize(
    ("current", "potential"),
    [
        (100.0, 200.0),
        (100.0, 130.0),
        (100.0, 90.0),
        (100.0, 100.0),
        (LEGACY_CURRENT, LEGACY_POTENTIAL),
    ],
    ids=[
        "potential_above_overshoot",
        "potential_equals_overshoot",
        "client_above_potential",
        "current_equals_potential",
        "legacy_below_potential",
    ],
)
def test_same_result_regions_if_and_max_coincide(
    current: float,
    potential: float,
) -> None:
    overshoot = current * OVERSHOOT_MULTIPLIER
    assert potential >= overshoot or current >= potential
    expected = _inherited_if(current, potential)
    assert expected == pytest.approx(_explicit_max(current, potential))
    assert achievable(current, potential, mode="if") == pytest.approx(expected)
    assert achievable(current, potential, mode="max") == pytest.approx(expected)
    assert achievable(current, potential, mode="template_if") == pytest.approx(expected)


@pytest.mark.parametrize(
    ("current", "potential"),
    [
        (STRICT_CURRENT, STRICT_POTENTIAL),
        (LEGACY_CURRENT, LEGACY_POTENTIAL),
        (200.0, 100.0),
    ],
    ids=["strict_band", "below_potential", "client_above_potential"],
)
def test_compatibility_alias_template_if_matches_if(
    current: float,
    potential: float,
) -> None:
    assert achievable(current, potential, mode="template_if") == pytest.approx(
        achievable(current, potential, mode="if")
    )


def test_invalid_mode_raises_value_error() -> None:
    with pytest.raises(ValueError):
        achievable(STRICT_CURRENT, STRICT_POTENTIAL, mode="not-a-formula")
