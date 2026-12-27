# -*- coding: utf-8 -*-
"""API request-budget model for backlink collection. Offline only; no API calls.

Public: estimate_report(n, plan=Standard, ...) -> ReportBudget
        preflight_may_start(balance, today, ...) -> PreflightResult
  input:  N in 3..6, plan tier, RowLimits, remaining units, reset day 14
  output: planned calls/units; allow/refuse for one report

Planned units assume every request returns the plan-capped row count
and is a cache miss. Quote the +/-50% band with every per-report figure.
DEFAULT_DEPT_DAILY_UNITS is a configurable default placeholder for shared
account daily usage, not a live measurement.

Must not: call live APIs, treat default placeholders as measured daily use,
or write projections into a customer document as observed facts.
"""

from __future__ import annotations

from datetime import date
from typing import Iterable

from linkscope.constants import (
    MVP_CLASSIFICATION_SAMPLE_LIMIT,
    MVP_ORGANIC_KEYWORDS_LIMIT,
    MVP_TOP_PAGES_LIMIT,
)
import linkscope.budget._divergences as _divergences_mod
import linkscope.budget._estimate as _estimate_mod
import linkscope.budget._preflight as _preflight_mod
from linkscope.budget._model import (  # noqa: F401 - public facade re-exports
    BASE_COST,
    DEFAULT_DEPT_DAILY_UNITS,
    DEFAULT_MONTHLY_REPORTS,
    DEFAULT_RESET_DAY,
    DOCUMENT_PER_ROW,
    DOC_CLASSIFICATION_PLUS_BASE,
    DOC_DOMAINS,
    DOC_DONORS_FIT,
    DOC_MONTHLY_REPORTS,
    DOC_N3_MONTHLY_ESTIMATE,
    DOC_N3_MONTHLY_FLOOR,
    DOC_N3_MONTHLY_UPPER,
    DOC_N3_UNITS_ESTIMATE,
    DOC_N3_UNITS_FLOOR,
    DOC_N3_UNITS_UPPER,
    DOC_PLAN_UNITS,
    MAX_COMPETITORS,
    MEASURED_MONTHLY_UNITS,
    MEASURED_PLAN,
    MEASURED_RESET_DAY,
    MEASURED_USAGE_ON_2026_08_17,
    MIN_COMPETITORS,
    PLAN_ALIASES,
    PLANS,
    UNCERTAINTY,
    VENDOR_PER_ROW,
    CallLine,
    Divergence,
    Plan,
    PreflightResult,
    ReportBudget,
    RowLimits,
    Sensitivity,
    SensitivityRow,
    appendix_b_narrow_estimate,
    apply_row_cap,
    days_until_reset,
    n_domains,
    pages_for,
    resolve_plan,
    unit_cost,
)

_estimate_collect_upper_units = _estimate_mod.estimate_collect_upper_units
_estimate_report = _estimate_mod.estimate_report
_preflight_may_start = _preflight_mod.preflight_may_start
_preflight_sensitivity = _preflight_mod.preflight_sensitivity
_document_divergences = _divergences_mod.document_divergences

for _symbol in (
    CallLine,
    Divergence,
    Plan,
    PreflightResult,
    ReportBudget,
    RowLimits,
    Sensitivity,
    SensitivityRow,
    appendix_b_narrow_estimate,
    apply_row_cap,
    days_until_reset,
    n_domains,
    pages_for,
    resolve_plan,
    unit_cost,
):
    _symbol.__module__ = "linkscope.budget.units"
del _symbol



def estimate_report(
    n_competitors: int,
    plan: str | Plan = MEASURED_PLAN,
    row_limits: RowLimits | None = None,
    *,
    field_cost_mode: str = "vendor",
    assume_extra_homepage_ur: bool | float = False,
    classification_fields: int = 10,
    classification_per_row_cost: int | None = None,
    paginate_classification: bool = True,
    include_anchors: bool = False,
    include_dofollow_sample: bool = True,
    merge_dofollow_into_classification: bool = False,
    monthly_reports: int = DEFAULT_MONTHLY_REPORTS,
) -> ReportBudget:
    """Planned calls, units and monthly total for one report.

    ``field_cost_mode``:
      * ``vendor`` -- published 5/10-unit exceptions on the script's select.
      * ``document`` -- 1 unit per field, reproduces appendix B's 4 180.

    Classification depth is a parameter. Default ``classification_donors=0``
    is the MVP: base metrics only.
    """
    return _estimate_report(
        n_competitors,
        plan,
        row_limits,
        field_cost_mode=field_cost_mode,
        assume_extra_homepage_ur=assume_extra_homepage_ur,
        classification_fields=classification_fields,
        classification_per_row_cost=classification_per_row_cost,
        paginate_classification=paginate_classification,
        include_anchors=include_anchors,
        include_dofollow_sample=include_dofollow_sample,
        merge_dofollow_into_classification=merge_dofollow_into_classification,
        monthly_reports=monthly_reports,
    )


def estimate_collect_upper_units(
    n_competitors: int,
    plan: str | Plan = MEASURED_PLAN,
    source_row_limits: RowLimits | None = None,
    *,
    field_cost_mode: str = "vendor",
    backlink_sample_limit: int = MVP_CLASSIFICATION_SAMPLE_LIMIT,
    top_pages_limit: int = MVP_TOP_PAGES_LIMIT,
    organic_keywords_limit: int = MVP_ORGANIC_KEYWORDS_LIMIT,
    organic_competitors_limit: int = 20,
    anchors_limit: int = 250,
    classification_fields: int = 10,
    auto_selection: bool = True,
) -> int:
    """Upper-bound the paid requests issued by ``modules.collect``.

    This is deliberately separate from :func:`estimate_report`. The latter
    reconstructs the cost tables in the specification, while the collector
    has a concrete request graph: it reads top pages once for homepage UR and
    once for the report, requests classification rows for every domain, and
    reads client anchors. Classification may return an empty page after the
    request has been charged, in which case the collector also requests the
    dofollow sample. Counting both branches prevents the preflight gate from
    understating that reachable execution.

    Explicit collector limits override source defaults exactly as the source
    methods do. The source's configured plan, homepage top-page depth and UR
    history depth still determine their respective calls.
    """
    return _estimate_collect_upper_units(
        n_competitors,
        plan,
        source_row_limits,
        field_cost_mode=field_cost_mode,
        backlink_sample_limit=backlink_sample_limit,
        top_pages_limit=top_pages_limit,
        organic_keywords_limit=organic_keywords_limit,
        organic_competitors_limit=organic_competitors_limit,
        anchors_limit=anchors_limit,
        classification_fields=classification_fields,
        auto_selection=auto_selection,
    )


def preflight_may_start(
    balance: int | float,
    today: date,
    reset_day: int = DEFAULT_RESET_DAY,
    n_competitors: int = MIN_COMPETITORS,
    dept_daily_use: float = 0,
    report_units: int | float | None = None,
    *,
    plan: str | Plan = MEASURED_PLAN,
    row_limits: RowLimits | None = None,
    field_cost_mode: str = "vendor",
    assume_extra_homepage_ur: bool | float = False,
    classification_fields: int = 10,
    reserve: str = "model",
    **estimate_kwargs,
) -> PreflightResult:
    """May this report start today.

    Reserves ``ceil(dept_daily_use * days_left)`` for the rest of the
    department until the 14th, then checks that the remainder covers
    ``needed``. Default ``dept_daily_use`` is 0. The 5750 figure
    (``DEFAULT_DEPT_DAILY_UNITS``) is one observation over 3.7 days,
    not a measurement: pass it explicitly if you want that reservation.

    ``reserve`` selects which planned figure becomes ``needed`` when
    ``report_units`` is omitted: ``model``, ``high`` (+50%), ``floor``.
    """
    return _preflight_may_start(
        balance,
        today,
        reset_day,
        n_competitors,
        dept_daily_use,
        report_units,
        plan=plan,
        row_limits=row_limits,
        field_cost_mode=field_cost_mode,
        assume_extra_homepage_ur=assume_extra_homepage_ur,
        classification_fields=classification_fields,
        reserve=reserve,
        **estimate_kwargs,
    )


def preflight_sensitivity(
    balance: int | float,
    today: date,
    reset_day: int = DEFAULT_RESET_DAY,
    n_competitors: int = MIN_COMPETITORS,
    dept_daily_use: float = DEFAULT_DEPT_DAILY_UNITS,
    report_units: int | float | None = None,
    factors: Iterable[float] = (0.5, 1.0, 2.0),
    **kwargs,
) -> Sensitivity:
    """Re-run preflight with dept_daily_use scaled by each factor."""
    return _preflight_sensitivity(
        balance,
        today,
        reset_day,
        n_competitors,
        dept_daily_use,
        report_units,
        factors,
        **kwargs,
    )


def document_divergences() -> tuple[Divergence, ...]:
    """Every numeric disagreement with the baseline budget model specification.

    The model is not adjusted to match the static reference table.
    """
    return _document_divergences()


def _facade_estimate_report(*args, **kwargs):
    return estimate_report(*args, **kwargs)


def _facade_preflight_may_start(*args, **kwargs):
    return preflight_may_start(*args, **kwargs)


_preflight_mod.estimate_report_impl = _facade_estimate_report
_preflight_mod.preflight_may_start_impl = _facade_preflight_may_start
_divergences_mod.estimate_report_impl = _facade_estimate_report
