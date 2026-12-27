"""Tariff domain models and typed input failures."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Mapping

from linkscope.pipeline.status import ResultStatus
from linkscope.tariffs.assembly import Geo, StrongCompetitorPolicy, TariffSet, Vertical
from linkscope.tariffs.constants import (
    DEFAULT_K,
    G_BASIS_AUTO,
    NATURE_CAP_RATE,
    TARIFF_TO_SCHEMA,
)
from linkscope.tariffs.profiles import TierProfile


class TariffsInputError(ValueError):
    """Not enough input to compute volume demand D; stage status FAILED."""

    def __init__(self, message: str, code: str = "FAILED") -> None:
        super().__init__(message)
        self.code = code


class CurrencyMismatchError(ValueError):
    """Launch budget or currency did not match the configured market currency."""


@dataclass(frozen=True)
class Diagnostic:
    code: str
    detail: str | None = None
    tariff: str | None = None

    def as_dict(self) -> dict[str, str]:
        out: dict[str, str] = {"code": self.code}
        if self.tariff is not None:
            out["tariff"] = self.tariff
        if self.detail is not None:
            out["detail"] = self.detail
        return out


def _json_number(value: Decimal) -> int | float:
    integral = value.to_integral_value()
    if value == integral:
        return int(integral)
    return float(value)


@dataclass(frozen=True)
class Volume:
    """Volume demand intermediates used to derive tariff budgets and forecasts."""

    T_median: Decimal | None
    T_max: Decimal | None
    G: Decimal
    G_basis: str
    N: int
    N_requested: int
    D: Decimal
    k: Decimal
    L: Decimal
    nature_cap_applied: bool
    horizon_unreachable: bool
    actual_horizon: Decimal | None
    client_rd: Decimal
    n_competitors: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "T_median": _json_number(self.T_median) if self.T_median is not None else None,
            "T_max": _json_number(self.T_max) if self.T_max is not None else None,
            "G": _json_number(self.G),
            "G_basis": self.G_basis,
            "N": self.N,
            "N_requested": self.N_requested,
            "D": _json_number(self.D),
            "k": _json_number(self.k),
            "L": _json_number(self.L),
            "nature_cap_applied": self.nature_cap_applied,
        }


@dataclass(frozen=True)
class MoneyTargets:
    """Money targets of configured tiers before integer assembly."""

    by_tier: dict[str, Decimal] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, targets: Mapping[str, Decimal]) -> MoneyTargets:
        return cls(by_tier=dict(targets))

    def __getitem__(self, key: str) -> Decimal:
        if key in self.by_tier:
            return self.by_tier[key]
        mapped = TARIFF_TO_SCHEMA.get(key)
        if mapped and mapped in self.by_tier:
            return self.by_tier[mapped]
        raise KeyError(key)

    @property
    def starter(self) -> Decimal:
        if "starter" in self.by_tier:
            return self.by_tier["starter"]
        return next(iter(self.by_tier.values()))

    @property
    def standard(self) -> Decimal:
        if "standard" in self.by_tier:
            return self.by_tier["standard"]
        vals = list(self.by_tier.values())
        return vals[1] if len(vals) > 1 else vals[0]

    @property
    def growth(self) -> Decimal:
        if "growth" in self.by_tier:
            return self.by_tier["growth"]
        vals = list(self.by_tier.values())
        return vals[-2] if len(vals) > 1 else vals[-1]

    @property
    def scale(self) -> Decimal:
        if "scale" in self.by_tier:
            return self.by_tier["scale"]
        return list(self.by_tier.values())[-1]

    @property
    def minimal(self) -> Decimal:
        return self.starter

    @property
    def basic(self) -> Decimal:
        return self.standard

    @property
    def maximal(self) -> Decimal:
        return self.growth

    @property
    def real(self) -> Decimal:
        return self.scale


@dataclass(frozen=True)
class TariffSettings:
    geo: Geo | str
    vertical: Vertical | str
    k: Decimal = DEFAULT_K
    horizon_months: int | None = None
    monotonicity: bool = True
    client_budget: Decimal | None = None
    client_budget_currency: str | None = None
    currency: str | None = None
    g_basis: str = G_BASIS_AUTO
    nature_cap_rate: Decimal = NATURE_CAP_RATE
    competitor_strength: Decimal | None = None
    strong_competitor_policy: StrongCompetitorPolicy | None = None
    shares: Mapping[str, Decimal | int | float | str] | None = None
    excluded_link_types: tuple[str, ...] = ()
    country_code: str | None = None
    region: str | None = None
    language_code: str | None = None
    # Additive fields stay at the end to preserve positional callers.
    client_budget_period: str = "month"
    tariff_targets: Mapping[str, Decimal | int | float | str] | None = None
    tier_profile: TierProfile | None = None


@dataclass(frozen=True)
class TariffResult:
    document: dict[str, Any]
    volume: Volume
    targets: MoneyTargets
    tariff_set: TariffSet
    status: ResultStatus
    diagnostics: tuple[Diagnostic, ...]
    shares: dict[str, Decimal] = field(default_factory=dict)

    @property
    def D(self) -> Decimal:
        return self.volume.D

    @property
    def k(self) -> Decimal:
        return self.volume.k

    @property
    def L(self) -> Decimal:
        return self.volume.L

    def totals(self) -> dict[str, Decimal]:
        out: dict[str, Decimal] = {}
        for name, basket in self.tariff_set.tariffs.items():
            schema_name = TARIFF_TO_SCHEMA.get(name, name)
            out[schema_name] = basket.total
        return out

    def quantities(self, tariff: str) -> dict[str, int]:
        if tariff in self.tariff_set.tariffs:
            return dict(self.tariff_set.tariffs[tariff].quantities)
        name = TARIFF_TO_SCHEMA.get(tariff)
        if name is not None and name in self.tariff_set.tariffs:
            return dict(self.tariff_set.tariffs[name].quantities)
        raise KeyError(tariff)
