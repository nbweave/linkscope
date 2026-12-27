"""Orchestrate input resolution, formulas, diagnostics, and serialization."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from linkscope.forecast.constants import HORIZON, SCENARIO_IDS
from linkscope.forecast.diagnostics import age_missing_detail, scenario_order_diagnostics
from linkscope.forecast.formulas import (
    achievable,
    ceiling,
    k_age,
    k_assortment,
    k_links,
    scenario_coefficients,
    traffic_series,
)
from linkscope.forecast.inputs import ResolvedInputs, resolve_inputs
from linkscope.forecast.models import Diagnostic, ForecastFailed, ForecastResult, ForecastSettings
from linkscope.forecast.serialization import build_document
from linkscope.pipeline.status import DiagnosticCode, ResultStatus


def run_forecast(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any] | None = None,
    settings: ForecastSettings | None = None,
) -> ForecastResult:
    """Build forecast.json. Deterministic inputs produce identical numbers."""
    cfg = settings or ForecastSettings()
    try:
        return _run(analysis, tariffs or {}, cfg)
    except ForecastFailed as exc:
        return ForecastResult(
            status=ResultStatus.FAILED,
            document=None,
            diagnostics=(),
            error=exc.detail,
        )


def _resolve_coefficients_and_diagnostics(
    resolved: ResolvedInputs,
    cfg: ForecastSettings,
) -> tuple[list[Diagnostic], float, float | None, float]:
    diagnostics: list[Diagnostic] = []
    if resolved.age_missing:
        diagnostics.append(
            Diagnostic(DiagnosticCode.MISSING_DOMAIN_AGE, age_missing_detail(resolved))
        )
    if resolved.pages_missing:
        diagnostics.append(
            Diagnostic(
                DiagnosticCode.MISSING_INDEXED_PAGES,
                "indexed page count unavailable; K_assortment set to 1",
            )
        )

    if resolved.age_diff is None:
        k_age_value = 1.0
        k_age_persisted = None
    else:
        k_age_value = k_age(resolved.age_diff)
        k_age_persisted = k_age_value

    if resolved.pages_missing or resolved.assortment_d is None:
        k_assort_value = 1.0
    else:
        k_assort_value = k_assortment(
            resolved.assortment_d,
            delta=cfg.delta,
            gamma=cfg.gamma,
        )

    return diagnostics, k_age_value, k_age_persisted, k_assort_value


def _build_scenario_blocks(
    resolved: ResolvedInputs,
    cfg: ForecastSettings,
    k_age_value: float,
    k_assort_value: float,
    achievable_m0: float,
    curves: Mapping[str, Sequence[float]],
) -> tuple[dict[str, dict[str, Any]], float]:
    blocks: dict[str, dict[str, Any]] = {}
    max_achievable = achievable_m0
    for name, d_growth in (("baseline", 0.0), *resolved.d_growth.items()):
        monthly_ceiling: list[float] = []
        monthly_achievable: list[float] = []
        for month in range(HORIZON):
            ratio = resolved.ratio_at(month, d_growth, cfg)
            ceiling_value = ceiling(
                resolved.mean_traffic,
                k_age_value,
                k_assort_value,
                k_links(ratio),
            )
            _finite_nonnegative(ceiling_value, f"{name}: month {month} ceiling")
            achievable_value = achievable(
                resolved.current,
                ceiling_value,
                mode=cfg.achievable_mode,
                overshoot=cfg.overshoot_multiplier,
            )
            _finite_nonnegative(achievable_value, f"{name}: month {month} achievable traffic")
            monthly_ceiling.append(ceiling_value)
            monthly_achievable.append(achievable_value)
            if achievable_value > max_achievable:
                max_achievable = achievable_value
        scenarios: dict[str, Any] = {}
        for scenario_id in SCENARIO_IDS:
            series = traffic_series(
                resolved.current,
                monthly_achievable,
                curves[scenario_id],
            )
            if len(series) != HORIZON:
                raise ForecastFailed("computed forecast series has unexpected horizon length")
            for month, value in enumerate(series):
                _finite_nonnegative(value, f"{name}/{scenario_id}: month {month} traffic")
            scenarios[scenario_id] = {
                "monthly_organic_traffic": series,
                "achievable_organic_traffic": monthly_achievable[-1],
            }
        blocks[name] = {
            "scenarios": scenarios,
            "monthly_achievable": monthly_achievable,
        }
    return blocks, max_achievable


def _evaluate_potential(
    current: float,
    achievable_m0: float,
    max_achievable: float,
    threshold: float,
) -> tuple[float | None, bool, Diagnostic | None]:
    """Return the base ratio and a warning; never decide monthly visibility."""
    for name, value in (
        ("current traffic", current),
        ("base potential", achievable_m0),
        ("monthly potential", max_achievable),
    ):
        _finite_nonnegative(value, name)
    _finite_nonnegative(threshold, "warning threshold")
    if threshold == 0:
        raise ForecastFailed("warning threshold must be positive")
    if current == 0:
        return None, False, None

    ratio = achievable_m0 / current
    trigger_ratio = max_achievable / current
    persisted_ratio = ratio if math.isfinite(ratio) else None
    high_potential = trigger_ratio > threshold
    if not high_potential:
        return persisted_ratio, False, None
    detail = (
        "intermediate achievable traffic estimate exceeds the configured multiple "
        "of current organic traffic in at least one forecast month; monthly "
        "scenarios are shown in full and are not a guarantee of results"
    )
    if persisted_ratio is None:
        detail += "; base potential ratio to current traffic is not finite"
    return persisted_ratio, True, Diagnostic(DiagnosticCode.FORECAST_HIGH_POTENTIAL, detail)


def _finite_nonnegative(value: float, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ForecastFailed(f"{name}: finite non-negative number required")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite or value < 0:
        raise ForecastFailed(f"{name}: value is non-finite or negative")


def _validate_model_inputs(resolved: ResolvedInputs, cfg: ForecastSettings) -> None:
    for name in (
        "current",
        "mean_traffic",
        "client_donors",
        "mean_donors",
        "age_diff",
        "assortment_d",
        "k_retention",
    ):
        value = getattr(resolved, name)
        if value is not None:
            _finite_nonnegative(value, name)
    for name, value in resolved.d_growth.items():
        _finite_nonnegative(value, f"{name}: donor growth")
        _finite_nonnegative(
            resolved.client_donors + (HORIZON - 1) * value,
            f"{name}: end-of-horizon donors",
        )
    if cfg.growing_denominator:
        denominator = resolved.mean_donors + (HORIZON - 1) * resolved.t_median
        _finite_nonnegative(denominator, "end-of-horizon donor denominator")
        if denominator == 0:
            raise ForecastFailed("donor ratio denominator is non-positive")
    for name in ("gamma", "delta", "overshoot_multiplier", "potential_threshold"):
        _finite_nonnegative(getattr(cfg, name), name)
    if cfg.overshoot_multiplier == 0 or cfg.potential_threshold == 0:
        raise ForecastFailed("overshoot multiplier and potential threshold must be positive")


def _run(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    cfg: ForecastSettings,
) -> ForecastResult:
    resolved = resolve_inputs(analysis, tariffs, cfg)
    _validate_model_inputs(resolved, cfg)
    diagnostics, k_age_value, k_age_persisted, k_assort_value = (
        _resolve_coefficients_and_diagnostics(resolved, cfg)
    )

    curves = scenario_coefficients(
        pessimistic_shift=cfg.pessimistic_shift,
        very_pessimistic_shift=cfg.very_pessimistic_shift,
    )
    k_links_m0 = k_links(resolved.ratio_at(0, 0.0, cfg))
    ceiling_m0 = ceiling(
        resolved.mean_traffic,
        k_age_value,
        k_assort_value,
        k_links_m0,
    )
    _finite_nonnegative(ceiling_m0, "base ceiling")
    achievable_m0 = achievable(
        resolved.current,
        ceiling_m0,
        mode=cfg.achievable_mode,
        overshoot=cfg.overshoot_multiplier,
    )
    _finite_nonnegative(achievable_m0, "base achievable traffic")

    blocks, max_achievable = _build_scenario_blocks(
        resolved, cfg, k_age_value, k_assort_value, achievable_m0, curves
    )
    diagnostics.extend(scenario_order_diagnostics(blocks, curves))

    # potential_ratio is None is the sole representation of "undefined" on the wire.
    potential_ratio, high_potential, diag = _evaluate_potential(
        resolved.current, achievable_m0, max_achievable, cfg.potential_threshold
    )
    if diag is not None:
        diagnostics.append(diag)

    document = build_document(
        cfg=cfg,
        resolved=resolved,
        potential_ratio=potential_ratio,
        high_potential=high_potential,
        diagnostics=diagnostics,
        k_age_persisted=k_age_persisted,
        k_assort_value=k_assort_value,
        k_links_m0=k_links_m0,
        achievable_m0=achievable_m0,
        blocks=blocks,
        curves=curves,
    )

    if diagnostics:
        status = ResultStatus.SUCCESS_WITH_WARNINGS
    else:
        status = ResultStatus.SUCCESS

    return ForecastResult(
        status=status,
        document=document,
        diagnostics=tuple(diagnostics),
        potential_ratio=potential_ratio,
        forecast_mode="full",
    )
