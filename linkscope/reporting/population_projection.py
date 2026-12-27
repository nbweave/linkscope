"""Pure, exact apportionment of a clean sample to an independently known total."""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class PopulationProjection:
    population: int | None
    sample: int | None
    coefficient: Fraction | None = None
    counts: Mapping[str, int] | None = None
    shares: Mapping[str, float] | None = None
    total: int | None = None
    reason: str | None = None


def _whole_number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    return None


def project_nonspam_counts(
    counts: Mapping[str, Any], population: Any, category_keys: Sequence[str]
) -> PopulationProjection:
    """Use only primary clean counts; tied remainders follow canonical category order.

    No total is inferred from sample size or ordinary referring domains. Integer
    division avoids floating-point rounding drift, including at exact ties.
    """
    whole = _whole_number(population)
    observed = {key: _whole_number(counts.get(key)) for key in category_keys}
    sample = None if any(value is None for value in observed.values()) else sum(observed.values())
    if whole is None:
        return PopulationProjection(None, sample, reason="population_unavailable")
    if sample is None:
        return PopulationProjection(whole, None, reason="sample_unavailable")
    if whole < sample:
        return PopulationProjection(whole, sample, reason="population_below_sample")
    if sample == 0:
        return PopulationProjection(whole, 0, total=0 if whole == 0 else None, reason="empty_sample")
    quotients = {key: divmod(observed[key] * whole, sample) for key in category_keys}
    projected = {key: quotient for key, (quotient, _remainder) in quotients.items()}
    remaining = whole - sum(projected.values())
    # Python's stable sort makes the explicit category order the tie breaker.
    ranked = sorted(category_keys, key=lambda key: -quotients[key][1])
    for key in ranked[:remaining]:
        projected[key] += 1
    return PopulationProjection(
        whole, sample, Fraction(whole, sample), projected,
        {key: observed[key] / sample for key in category_keys}, whole,
    )
