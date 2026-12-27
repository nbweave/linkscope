"""Arithmetic binding for the versioned, warning-only display policy."""

from __future__ import annotations

import math
from typing import Any, Mapping

from linkscope.forecast.constants import (
    DEFAULT_PESSIMISTIC_SHIFT,
    DEFAULT_VERY_PESSIMISTIC_SHIFT,
    DISPLAY_POLICY_ID,
    HORIZON,
    K_REALISTIC,
    SCENARIO_IDS,
)
from linkscope.forecast.formulas import scenario_coefficients, traffic_series


def document_display_policy_is_intact(document: Mapping[str, Any]) -> bool:
    """Check v3 policy arithmetic without depending on a schema implementation.

    The bounded intermediate trace is the actual warning basis. It is separate
    from both the initial potential ratio and the displayed scenario arrays;
    an IF branch transition makes an endpoint-only reconstruction insufficient.
    Persisted coefficients and every scenario must also agree with the actual
    recurrence. Schema validation still owns the complete document shape.
    """
    if document.get("schema_version") != "3.0.0":
        return True
    try:
        current = document["current_organic_traffic"]
        achievable = document["achievable_organic_traffic"]
        if not _quantity(current) or not _quantity(achievable):
            return False
        ratio = achievable / current if current else None
        expected_ratio = ratio if ratio is not None and math.isfinite(ratio) else None
        if document["potential_ratio"] != expected_ratio:
            return False

        model = document["model"]
        realistic = model["s_curve"]
        shifts = (model["pessimistic_shift"], model["very_pessimistic_shift"])
        if (
            not isinstance(realistic, (list, tuple))
            or tuple(realistic) != K_REALISTIC
            or not all(_quantity(value) for value in realistic)
            or any(not isinstance(value, int) or isinstance(value, bool) or value < 0
                   for value in shifts)
        ):
            return False
        curves = scenario_coefficients(
            realistic=realistic,
            pessimistic_shift=shifts[0],
            very_pessimistic_shift=shifts[1],
        )

        policy = document["display_policy"]
        threshold = policy["potential_threshold"]
        if (
            policy["id"] != DISPLAY_POLICY_ID
            or not _quantity(threshold)
            or threshold == 0
            or not isinstance(policy["high_potential"], bool)
        ):
            return False
        by_tariff = document.get("by_tariff")
        if not isinstance(by_tariff, Mapping) or not by_tariff:
            return False
        trace = policy["intermediate_achievable_traffic"]
        if not isinstance(trace, Mapping) or set(trace) != {"baseline", *by_tariff.keys()}:
            return False
        maximum = _display_policy_trace_maximum(document, trace, achievable, current, curves)
        if maximum is None:
            return False

        expected_high = current > 0 and maximum / current > threshold
        codes = {item["code"] for item in document["diagnostics"]}
        return (
            policy["high_potential"] is expected_high
            and ("FORECAST_HIGH_POTENTIAL" in codes) is expected_high
        )
    except (ArithmeticError, KeyError, TypeError, ValueError, IndexError):
        return False


def _display_policy_trace_maximum(
    document: Mapping[str, Any],
    trace: Mapping[str, Any],
    achievable: int | float,
    current: int | float,
    curves: Mapping[str, Any],
) -> int | float | None:
    """Return the warning basis only when every intermediate and scenario agrees."""
    maximum = achievable
    blocks = {"baseline": document["baseline"], **document["by_tariff"]}
    for name, intermediate in trace.items():
        if (
            not isinstance(intermediate, (list, tuple))
            or len(intermediate) != HORIZON
            or not all(_quantity(value) for value in intermediate)
            or intermediate[0] != achievable
        ):
            return None
        maximum = max(maximum, *intermediate)
        for scenario in SCENARIO_IDS:
            row = blocks[name][scenario]
            monthly = row["monthly_organic_traffic"]
            if (
                not isinstance(monthly, (list, tuple))
                or len(monthly) != HORIZON
                or not all(_quantity(value) for value in monthly)
                or list(monthly) != traffic_series(current, intermediate, curves[scenario])
                or row["achievable_organic_traffic"] != intermediate[-1]
            ):
                return None
    return maximum


def document_uses_pipeline_curve_defaults(document: Mapping[str, Any]) -> bool:
    """Bind v3 delivery to the current pipeline adapter's actual settings.

    PipelineSettings.forecast_settings does not pass custom curves or shifts,
    and its manifest descriptor contains neither. Custom pure-API forecasts
    remain valid and renderable, but cannot inherit this pipeline provenance.
    The host lane must extend both the adapter and manifest before that changes.
    """
    if document.get("schema_version") != "3.0.0":
        return True
    model = document.get("model")
    return (
        isinstance(model, Mapping)
        and model.get("s_curve") == list(K_REALISTIC)
        and model.get("pessimistic_shift") == DEFAULT_PESSIMISTIC_SHIFT
        and model.get("very_pessimistic_shift") == DEFAULT_VERY_PESSIMISTIC_SHIFT
    )


def _quantity(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )
