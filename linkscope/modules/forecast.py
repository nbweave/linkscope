# -*- coding: utf-8 -*-
"""Stable public facade for pipeline module 5: traffic forecast.

Implementation details live in :mod:`linkscope.forecast`. Existing imports,
function signatures, warning order, and serialization stay stable while the
formula, input, diagnostic, and document layers remain independently testable.

Must not clamp scenario inversion, hide scenario-order warnings, or convert proposed
forecast parameters into approved methodology during an internal refactor.
"""

# ruff: noqa: F401 - direct re-exports are the compatibility contract.

from linkscope.forecast.constants import (
    AchievableMode,
    DEFAULT_GAMMA,
    DEFAULT_PESSIMISTIC_SHIFT,
    DEFAULT_POTENTIAL_THRESHOLD,
    DEFAULT_VERY_PESSIMISTIC_SHIFT,
    DELTA_ASSORTMENT,
    HORIZON,
    K_AGE_NUMERATOR,
    K_LN_MULTIPLIER,
    K_REALISTIC,
    LN_OFFSET,
    OVERSHOOT_MULTIPLIER,
    SCENARIO_IDS,
    SCENARIO_WEIGHTS,
    SCHEMA_VERSION,
    TARIFF_ALIASES,
    TARIFF_IDS,
)  # noqa: F401 - direct imports are part of the historical facade contract.
from linkscope.forecast.diagnostics import (
    document_scenario_order_diagnostics as _document_scenario_order_diagnostics,
)  # noqa: F401 - the pipeline runner imports this private compatibility seam.
from linkscope.forecast.engine import run_forecast
from linkscope.forecast.formulas import (
    achievable,
    ceiling,
    compute_age_difference,
    donor_ratio_at_month,
    donors_at_month,
    k_age,
    k_assortment,
    k_links,
    reduced_assortment_ratio,
    scenario_coefficients,
    shift_coefficients,
    traffic_series,
)
from linkscope.forecast.models import (
    AgeDifference,
    Diagnostic,
    ForecastFailed,
    ForecastResult,
    ForecastSettings,
)
from linkscope.pipeline.status import DiagnosticCode, ResultStatus

# Preserve the historical star-import surface exactly. Six additional
# project-defined attributes above remain available through direct imports.
__all__ = [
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
