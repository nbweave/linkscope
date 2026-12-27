"""Forecast diagnostics, including warnings reconstructed during resume."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from linkscope.forecast.inputs import ResolvedInputs
from linkscope.forecast.formulas import scenario_coefficients
from linkscope.forecast.models import Diagnostic
from linkscope.pipeline.status import DiagnosticCode


def scenario_order_diagnostics(
    blocks: Mapping[str, Mapping[str, Any]],
    curves: Mapping[str, Sequence[float]],
) -> list[Diagnostic]:
    """Report the first strict-order break for each block and adjacent pair.

    Comparisons begin when the later-starting curve first becomes active.
    Equal baseline cells before that point describe the configured time shift,
    not an inversion inside a generated scenario.
    """
    output: list[Diagnostic] = []
    pairs = (
        ("very_pessimistic", "pessimistic"),
        ("pessimistic", "realistic"),
    )
    for block_name, block in blocks.items():
        scenarios = block.get("scenarios")
        if not isinstance(scenarios, Mapping):
            continue
        for lower, upper in pairs:
            lower_curve = curves.get(lower, ())
            start = next(
                (
                    month
                    for month, coefficient in enumerate(lower_curve)
                    if coefficient > 0
                ),
                len(lower_curve),
            )
            lower_row = scenarios.get(lower)
            upper_row = scenarios.get(upper)
            if not isinstance(lower_row, Mapping) or not isinstance(upper_row, Mapping):
                continue
            lower_series = lower_row.get("monthly_organic_traffic")
            upper_series = upper_row.get("monthly_organic_traffic")
            if not isinstance(lower_series, Sequence) or not isinstance(
                upper_series,
                Sequence,
            ):
                continue
            limit = min(len(lower_series), len(upper_series))
            first = next(
                (
                    month
                    for month in range(start, limit)
                    if float(lower_series[month]) >= float(upper_series[month])
                ),
                None,
            )
            if first is not None:
                output.append(order_diagnostic(block_name, lower, upper, first))
    return output


def order_diagnostic(
    block_name: str,
    lower: str,
    upper: str,
    month: int,
) -> Diagnostic:
    return Diagnostic(
        DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN,
        f"{block_name}: {lower} >= {upper}, first violation month {month}",
    )


def document_scenario_order_diagnostics(
    document: Mapping[str, Any],
) -> list[Diagnostic]:
    """Recreate run-level order warnings when a valid forecast is resumed."""
    blocks: dict[str, Mapping[str, Any]] = {}
    baseline = document.get("baseline")
    if isinstance(baseline, Mapping):
        blocks["baseline"] = baseline
    by_tariff = document.get("by_tariff")
    if isinstance(by_tariff, Mapping):
        blocks.update(
            (str(name), block)
            for name, block in by_tariff.items()
            if isinstance(block, Mapping)
        )

    array_observed = _array_scenario_order_diagnostics(blocks)
    if document.get("schema_version") == "3.0.0":
        model = document["model"]
        curves = scenario_coefficients(
            realistic=model["s_curve"],
            pessimistic_shift=model["pessimistic_shift"],
            very_pessimistic_shift=model["very_pessimistic_shift"],
        )
        observed = scenario_order_diagnostics(
            {name: {"scenarios": scenarios} for name, scenarios in blocks.items()},
            curves,
        )
        persisted = [
            Diagnostic(DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN, item.get("detail", ""))
            for item in document.get("diagnostics", ())
            if item.get("code") == DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN.value
        ]
        return list(dict.fromkeys((*persisted, *observed, *array_observed)))
    return array_observed


def _array_scenario_order_diagnostics(
    blocks: Mapping[str, Mapping[str, Any]],
) -> list[Diagnostic]:
    """Retain the historical observation directly from the displayed arrays."""
    output: list[Diagnostic] = []
    pairs = (
        ("very_pessimistic", "pessimistic"),
        ("pessimistic", "realistic"),
    )
    for block_name, scenarios in blocks.items():
        for lower, upper in pairs:
            lower_row = scenarios.get(lower)
            upper_row = scenarios.get(upper)
            if not isinstance(lower_row, Mapping) or not isinstance(upper_row, Mapping):
                continue
            lower_series = lower_row.get("monthly_organic_traffic")
            upper_series = upper_row.get("monthly_organic_traffic")
            if not isinstance(lower_series, Sequence) or not isinstance(
                upper_series,
                Sequence,
            ):
                continue
            limit = min(len(lower_series), len(upper_series))
            if not limit:
                continue
            baseline_value = float(lower_series[0])
            start = next(
                (
                    month
                    for month in range(1, limit)
                    if float(lower_series[month]) != baseline_value
                ),
                limit,
            )
            first = next(
                (
                    month
                    for month in range(start, limit)
                    if float(lower_series[month]) >= float(upper_series[month])
                ),
                None,
            )
            if first is not None:
                output.append(order_diagnostic(block_name, lower, upper, first))
    return output


def age_missing_detail(resolved: ResolvedInputs) -> str:
    if resolved.client_age_missing and resolved.age_diff is None:
        return "client domain age unavailable; K_age omitted without substituting zero"
    if resolved.age_diff is None:
        return "no usable competitor average age; K_age omitted without substituting zero"
    dropped = ", ".join(resolved.age_excluded) or "some domains"
    return f"domain age unavailable for {dropped}; excluded from average without substituting zero"
