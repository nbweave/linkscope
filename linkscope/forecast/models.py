"""Value objects and result envelopes for the traffic forecast."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from linkscope.forecast.constants import (
    AchievableMode,
    DEFAULT_GAMMA,
    DEFAULT_PESSIMISTIC_SHIFT,
    DEFAULT_POTENTIAL_THRESHOLD,
    DEFAULT_VERY_PESSIMISTIC_SHIFT,
    DELTA_ASSORTMENT,
    OVERSHOOT_MULTIPLIER,
)
from linkscope.pipeline.status import DiagnosticCode, ResultStatus


class ForecastFailed(Exception):
    """Cannot compute: zero competitor mean or no current traffic."""

    def __init__(self, detail: str, *, code: DiagnosticCode | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code


@dataclass(frozen=True)
class ForecastSettings:
    gamma: float = DEFAULT_GAMMA
    delta: float = DELTA_ASSORTMENT
    overshoot_multiplier: float = OVERSHOOT_MULTIPLIER
    achievable_mode: AchievableMode = "if"
    potential_threshold: float = DEFAULT_POTENTIAL_THRESHOLD
    pessimistic_shift: int = DEFAULT_PESSIMISTIC_SHIFT
    very_pessimistic_shift: int = DEFAULT_VERY_PESSIMISTIC_SHIFT
    growing_denominator: bool = False
    k_retention: float | None = None
    run_id: str | None = None
    produced_at: str | None = None


@dataclass(frozen=True)
class Diagnostic:
    code: DiagnosticCode
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code.value, "detail": self.detail}


@dataclass(frozen=True)
class AgeDifference:
    years: float | None
    excluded_domains: tuple[str, ...]
    client_age_missing: bool

    @property
    def usable(self) -> bool:
        return self.years is not None


@dataclass(frozen=True)
class ForecastResult:
    status: ResultStatus
    document: dict[str, Any] | None
    diagnostics: tuple[Diagnostic, ...]
    potential_ratio: float | None = None
    forecast_mode: str | None = None
    error: str | None = None

    def diagnostic_codes(self) -> set[str]:
        return {item.code.value for item in self.diagnostics}
