"""Serialize computed forecast blocks into the published document shape."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from linkscope.forecast.constants import (
    DISPLAY_POLICY_ID,
    SCENARIO_IDS,
    SCENARIO_WEIGHTS,
    SCHEMA_VERSION,
)
from linkscope.forecast.inputs import ResolvedInputs
from linkscope.forecast.models import Diagnostic, ForecastSettings


def build_document(
    *,
    cfg: ForecastSettings,
    resolved: ResolvedInputs,
    potential_ratio: float | None,
    high_potential: bool,
    diagnostics: Sequence[Diagnostic],
    k_age_persisted: float | None,
    k_assort_value: float,
    k_links_m0: float,
    achievable_m0: float,
    blocks: Mapping[str, Any],
    curves: Mapping[str, Sequence[float]],
) -> dict[str, Any]:
    produced_at = cfg.produced_at or datetime.now(timezone.utc).isoformat()
    baseline = _scenario_set(blocks["baseline"])
    by_tariff = {
        tariff_id: _scenario_set(blocks[tariff_id])
        for tariff_id in resolved.d_growth
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": resolved.run_id,
        "produced_at": produced_at,
        # Version 3 preserves order warnings as durable delivery evidence.
        "diagnostics": [item.as_dict() for item in diagnostics],
        "forecast_mode": "full",
        "display_policy": {
            "id": DISPLAY_POLICY_ID,
            "potential_threshold": cfg.potential_threshold,
            "high_potential": high_potential,
            "intermediate_achievable_traffic": {
                name: list(block["monthly_achievable"])
                for name, block in blocks.items()
            },
        },
        "potential_ratio": (
            float(potential_ratio) if potential_ratio is not None else None
        ),
        "withheld_reason": None,
        "current_organic_traffic": resolved.current,
        "achievable_organic_traffic": float(achievable_m0),
        "model": {
            "k_age": k_age_persisted,
            "k_assortment": k_assort_value,
            "k_links_month0": k_links_m0,
            "delta_assortment": cfg.delta,
            "gamma_assortment": cfg.gamma,
            "overshoot_multiplier": cfg.overshoot_multiplier,
            "s_curve": list(curves["realistic"]),
            "pessimistic_shift": cfg.pessimistic_shift,
            "very_pessimistic_shift": cfg.very_pessimistic_shift,
        },
        "scenario_weights": dict(SCENARIO_WEIGHTS),
        "baseline": baseline,
        "by_tariff": by_tariff,
    }


def _scenario_set(block: Mapping[str, Any]) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for scenario_id in SCENARIO_IDS:
        raw = block["scenarios"][scenario_id]
        output[scenario_id] = {
            "monthly_organic_traffic": list(raw["monthly_organic_traffic"]),
            "achievable_organic_traffic": raw["achievable_organic_traffic"],
        }
    return output
