"""Pure formula primitives for forecast construction."""

from __future__ import annotations

import math
from typing import Iterable, Mapping, Sequence

from linkscope.forecast.constants import (
    AchievableMode,
    DEFAULT_GAMMA,
    DEFAULT_PESSIMISTIC_SHIFT,
    DEFAULT_VERY_PESSIMISTIC_SHIFT,
    DELTA_ASSORTMENT,
    HORIZON,
    K_AGE_NUMERATOR,
    K_LN_MULTIPLIER,
    K_REALISTIC,
    LN_OFFSET,
    OVERSHOOT_MULTIPLIER,
)
from linkscope.forecast.models import AgeDifference, ForecastFailed


def k_age(age_diff_years: float) -> float:
    """K_age = 0.7 / LN(age_diff_years + 2)."""
    if age_diff_years < 0:
        raise ValueError("age_diff_years уже max(0, mean - client), отрицательное нельзя")
    return K_AGE_NUMERATOR / math.log(age_diff_years + LN_OFFSET)


def reduced_assortment_ratio(
    pages_ratio: float,
    *,
    delta: float = DELTA_ASSORTMENT,
    gamma: float = DEFAULT_GAMMA,
) -> float:
    """R from 8.3.02. D here is pages_client / mean_pages_comp."""
    if pages_ratio < 0:
        raise ValueError("соотношение страниц не может быть отрицательным")
    if pages_ratio < 1.0:
        return pages_ratio
    return 1.0 / (1.0 + gamma * max(0.0, pages_ratio - 1.0 - delta))


def k_assortment(
    pages_ratio: float,
    *,
    delta: float = DELTA_ASSORTMENT,
    gamma: float = DEFAULT_GAMMA,
) -> float:
    """K_assortment = LN(R + 2) * 0.9."""
    reduced = reduced_assortment_ratio(pages_ratio, delta=delta, gamma=gamma)
    return math.log(reduced + LN_OFFSET) * K_LN_MULTIPLIER


def k_links(donor_ratio: float) -> float:
    """K_links = LN(donor_ratio + 2) * 0.9."""
    if donor_ratio < 0:
        raise ValueError("соотношение доноров не может быть отрицательным")
    return math.log(donor_ratio + LN_OFFSET) * K_LN_MULTIPLIER


def compute_age_difference(
    client_age: float | None,
    competitor_ages: Mapping[str, float | None] | Sequence[tuple[str, float | None]],
) -> AgeDifference:
    """Mean age without substituting zero for a missing domain (3.6.03)."""
    if isinstance(competitor_ages, Mapping):
        items: Iterable[tuple[str, float | None]] = competitor_ages.items()
    else:
        items = competitor_ages
    used: list[float] = []
    excluded: list[str] = []
    for domain, age in items:
        parsed = _optional_number(age)
        if parsed is None:
            if domain:
                excluded.append(str(domain))
            continue
        used.append(parsed)
    client = _optional_number(client_age)
    if client is None or not used:
        return AgeDifference(
            years=None,
            excluded_domains=tuple(excluded),
            client_age_missing=client is None,
        )
    mean_comp = sum(used) / len(used)
    return AgeDifference(
        years=max(0.0, mean_comp - client),
        excluded_domains=tuple(excluded),
        client_age_missing=False,
    )


def shift_coefficients(coefficients: Sequence[float], months: int) -> tuple[float, ...]:
    """Shift right by months: zeros in front, tail dropped."""
    values = tuple(float(item) for item in coefficients)
    if months == 0:
        return values
    if months < 0:
        raise ValueError("сдвиг сценария не может быть отрицательным")
    if months >= len(values):
        return tuple(0.0 for _ in values)
    return tuple(0.0 for _ in range(months)) + values[:-months]


def scenario_coefficients(
    *,
    pessimistic_shift: int = DEFAULT_PESSIMISTIC_SHIFT,
    very_pessimistic_shift: int = DEFAULT_VERY_PESSIMISTIC_SHIFT,
    realistic: Sequence[float] = K_REALISTIC,
) -> dict[str, tuple[float, ...]]:
    base = tuple(float(item) for item in realistic)
    if len(base) != HORIZON:
        raise ValueError(f"кривая k(m) должна быть длины {HORIZON}")
    return {
        "very_pessimistic": shift_coefficients(base, very_pessimistic_shift),
        "pessimistic": shift_coefficients(base, pessimistic_shift),
        "realistic": base,
        "optimistic": tuple(item * 1.5 for item in base),
    }


def ceiling(
    mean_comp_traffic: float,
    k_age_value: float,
    k_assortment_value: float,
    k_links_value: float,
) -> float:
    """ceiling(m) = mean_traffic * K_age * K_assortment * K_links(m)."""
    return mean_comp_traffic * k_age_value * k_assortment_value * k_links_value


def achievable(
    current: float,
    ceiling_value: float,
    *,
    mode: AchievableMode = "if",
    overshoot: float = OVERSHOOT_MULTIPLIER,
) -> float:
    """Return the configured achievable traffic value."""
    overshoot_branch = current * overshoot
    if mode == "max":
        return max(ceiling_value, overshoot_branch)
    if mode in {"if", "template_if"}:
        if current < ceiling_value:
            return ceiling_value
        return overshoot_branch
    raise ValueError(f"неизвестный achievable_mode: {mode!r}")


def traffic_series(
    current: float,
    achievable_by_month: Sequence[float],
    coefficients: Sequence[float],
) -> list[float]:
    """Apply the monthly traffic recurrence from TZ 8.2."""
    if len(achievable_by_month) != HORIZON or len(coefficients) != HORIZON:
        raise ValueError(f"ожидается {HORIZON} месяцев")
    series = [float(current)]
    previous = float(current)
    for month in range(1, HORIZON):
        coeff = float(coefficients[month])
        value = (
            float(achievable_by_month[month]) * coeff
            + previous
            - float(current) * coeff
        )
        series.append(value)
        previous = value
    return series


def donors_at_month(client_donors: float, month: int, d_growth: float) -> float:
    """our_donors(m) = D_client + m * D_growth."""
    return client_donors + month * d_growth


def donor_ratio_at_month(
    client_donors: float,
    mean_comp_donors: float,
    month: int,
    d_growth: float,
    *,
    t_median: float = 0.0,
    growing_denominator: bool = False,
) -> float:
    """Return the donor ratio, with a fixed denominator by default."""
    if mean_comp_donors < 0:
        raise ValueError("среднее доноров конкурентов не может быть отрицательным")
    denominator = mean_comp_donors
    if growing_denominator:
        denominator = mean_comp_donors + month * t_median
    if denominator <= 0:
        raise ForecastFailed(
            "знаменатель соотношения доноров неположителен, сравнение бессмысленно",
        )
    return donors_at_month(client_donors, month, d_growth) / denominator


def _optional_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return None if math.isnan(number) else number
