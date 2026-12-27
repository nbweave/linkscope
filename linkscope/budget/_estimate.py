# -*- coding: utf-8 -*-
"""Private report and collector unit estimates. Public wrappers live in units.py."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from linkscope.constants import (
    MVP_CLASSIFICATION_SAMPLE_LIMIT,
    MVP_ORGANIC_KEYWORDS_LIMIT,
    MVP_TOP_PAGES_LIMIT,
)
from linkscope.budget._model import (
    BASE_COST,
    DEFAULT_MONTHLY_REPORTS,
    MEASURED_PLAN,
    UNCERTAINTY,
    CallLine,
    Plan,
    ReportBudget,
    RowLimits,
    _as_fraction,
    _per_row_table,
    _require_n,
    apply_row_cap,
    resolve_plan,
    unit_cost,
)


def _check_launch_caps(
    backlink_sample_limit: int,
    top_pages_limit: int,
    organic_keywords_limit: int,
) -> tuple[int, int, int]:
    """Normalize integral depths and reject fractional or over-cap values."""
    caps = (
        ("backlink_sample_limit", backlink_sample_limit, MVP_CLASSIFICATION_SAMPLE_LIMIT),
        ("top_pages_limit", top_pages_limit, MVP_TOP_PAGES_LIMIT),
        ("organic_keywords_limit", organic_keywords_limit, MVP_ORGANIC_KEYWORDS_LIMIT),
    )
    normalized: list[int] = []
    for name, value, cap in caps:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (
                isinstance(value, float)
                and (not math.isfinite(value) or not value.is_integer())
            )
        ):
            raise ValueError(f"{name} must be an integer, got {value!r}")
        parsed = int(value)
        if parsed > cap:
            raise ValueError(f"{name} must be <= {cap}, got {parsed}")
        normalized.append(parsed)
    return normalized[0], normalized[1], normalized[2]


@dataclass(frozen=True)
class _EffectiveRows:
    top_rows: int
    kw_rows: int
    comp_rows: int
    dof_rows: int
    hist_rows: int
    donor_rows: int
    anchor_rows: int
    rows_capped: bool


def _resolve_effective_rows(
    limits: RowLimits,
    cap: int | None,
    *,
    paginate_classification: bool,
    include_anchors: bool,
) -> _EffectiveRows:
    """Apply plan row limits and evaluate the rows_capped indicator."""
    top_rows = apply_row_cap(limits.top_pages, cap)
    kw_rows = apply_row_cap(limits.organic_keywords, cap)
    comp_rows = apply_row_cap(limits.organic_competitors, cap)
    dof_rows = apply_row_cap(limits.dofollow_backlinks, cap)
    hist_rows = apply_row_cap(limits.url_rating_history, cap)
    donor_rows = limits.classification_donors
    if not paginate_classification:
        donor_rows = apply_row_cap(donor_rows, cap)
    anchor_rows = apply_row_cap(limits.anchors, cap)

    rows_capped = (
        top_rows < limits.top_pages
        or kw_rows < limits.organic_keywords
        or comp_rows < limits.organic_competitors
        or dof_rows < limits.dofollow_backlinks
        or (not paginate_classification and donor_rows < limits.classification_donors)
        or (include_anchors and anchor_rows < limits.anchors)
    )
    return _EffectiveRows(
        top_rows=top_rows,
        kw_rows=kw_rows,
        comp_rows=comp_rows,
        dof_rows=dof_rows,
        hist_rows=hist_rows,
        donor_rows=donor_rows,
        anchor_rows=anchor_rows,
        rows_capped=rows_capped,
    )


@dataclass(frozen=True)
class _ClassificationEstimate:
    calls: int
    units: int
    line: CallLine | None


def _estimate_classification(
    donor_rows: int,
    class_cost: int,
    domains: int,
    cap: int | None,
    *,
    paginate_classification: bool,
) -> _ClassificationEstimate:
    """Calculate classification calls, total units and the CallLine descriptor."""
    if donor_rows <= 0 or class_cost <= 0:
        return _ClassificationEstimate(calls=0, units=0, line=None)

    if paginate_classification and cap is not None:
        full, rem = divmod(donor_rows, cap)
        per_domain_units = full * unit_cost(cap, class_cost)
        if rem:
            per_domain_units += unit_cost(rem, class_cost)
        class_pages = full + (1 if rem else 0)
        page_rows = cap if full else rem
    else:
        per_domain_units = unit_cost(donor_rows, class_cost)
        class_pages = 1
        page_rows = donor_rows

    class_calls = class_pages * domains
    class_units = per_domain_units * domains
    line = CallLine(
        endpoint="all-backlinks-classification",
        n_calls=class_calls,
        rows=page_rows,
        per_row_cost=class_cost,
        units_each=unit_cost(page_rows, class_cost),
        units_total=float(class_units),
        per_domain=True,
    )
    return _ClassificationEstimate(
        calls=class_calls,
        units=class_units,
        line=line,
    )


@dataclass(frozen=True)
class _BudgetTotals:
    guaranteed_calls: int
    calls_expected: float
    calls_max: int
    units_floor: int
    units_model: int
    units_uncertain_low: int
    units_uncertain_high: int


def _calculate_budget_totals(
    lines: Sequence[CallLine],
    domains: int,
    homepage_fraction: float,
    extra_calls: float,
    extra_units: float,
) -> _BudgetTotals:
    """Compute deterministic guaranteed/expected/max totals and uncertainty bounds."""
    guaranteed_calls = 0
    guaranteed_units = 0.0
    for line in lines:
        if line.endpoint == "url-rating-history" and homepage_fraction < 1.0:
            continue
        guaranteed_calls += int(round(line.n_calls))
        guaranteed_units += line.units_total

    calls_expected = guaranteed_calls + (
        extra_calls if homepage_fraction < 1.0 else 0.0
    )
    units_expected = guaranteed_units + (
        extra_units if homepage_fraction < 1.0 else 0.0
    )
    calls_max = guaranteed_calls + (0 if homepage_fraction == 1.0 else domains)

    units_model = int(round(units_expected))
    units_floor = int(round(calls_expected * BASE_COST))
    low = max(units_floor, int(round(units_model * (1.0 - UNCERTAINTY))))
    high = int(round(units_model * (1.0 + UNCERTAINTY)))

    return _BudgetTotals(
        guaranteed_calls=guaranteed_calls,
        calls_expected=calls_expected,
        calls_max=calls_max,
        units_floor=units_floor,
        units_model=units_model,
        units_uncertain_low=low,
        units_uncertain_high=high,
    )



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
    """Private implementation of linkscope.budget.units.estimate_report."""
    _require_n(n_competitors)
    if monthly_reports < 0:
        raise ValueError(f"monthly_reports must be >= 0, got {monthly_reports}")
    if classification_fields < 0:
        raise ValueError(
            f"classification_fields must be >= 0, got {classification_fields}"
        )
    resolved = resolve_plan(plan)
    limits = row_limits or RowLimits()
    per_row = _per_row_table(field_cost_mode)
    homepage_fraction = _as_fraction(
        assume_extra_homepage_ur, "assume_extra_homepage_ur"
    )
    domains = n_competitors + 1
    cap = resolved.row_cap

    eff = _resolve_effective_rows(
        limits,
        cap,
        paginate_classification=paginate_classification,
        include_anchors=include_anchors,
    )

    class_cost = (
        classification_per_row_cost
        if classification_per_row_cost is not None
        else classification_fields
    )
    do_classify = eff.donor_rows > 0 and class_cost > 0
    skip_dofollow = (
        merge_dofollow_into_classification and do_classify
    ) or not include_dofollow_sample

    lines: list[CallLine] = []

    def add(
        endpoint: str,
        n_calls: float,
        rows: int,
        *,
        per_domain: bool,
        cost_key: str | None = None,
        per_row_override: int | None = None,
    ) -> None:
        if n_calls == 0 or rows == 0:
            return
        pr = (
            per_row_override
            if per_row_override is not None
            else per_row[cost_key or endpoint]
        )
        each = unit_cost(rows, pr)
        lines.append(
            CallLine(
                endpoint=endpoint,
                n_calls=n_calls,
                rows=rows,
                per_row_cost=pr,
                units_each=each,
                units_total=n_calls * each,
                per_domain=per_domain,
            )
        )

    add("domain-rating", domains, 1, per_domain=True)
    add("backlinks-stats", domains, 1, per_domain=True)  # today
    add("backlinks-stats-year", domains, 1, per_domain=True, cost_key="backlinks-stats")
    add("metrics", domains, 1, per_domain=True)
    add("top-pages", domains, eff.top_rows, per_domain=True)
    if not skip_dofollow:
        add(
            "all-backlinks-dofollow",
            domains,
            eff.dof_rows,
            per_domain=True,
        )
    add("organic-competitors", 1, eff.comp_rows, per_domain=False)
    add("organic-keywords", 1, eff.kw_rows, per_domain=False)
    if include_anchors:
        add("anchors", 1, eff.anchor_rows, per_domain=False)

    class_est = _estimate_classification(
        eff.donor_rows,
        class_cost,
        domains,
        cap,
        paginate_classification=paginate_classification,
    )
    if class_est.line is not None:
        lines.append(class_est.line)

    extra_each = unit_cost(eff.hist_rows, per_row["url-rating-history"])
    extra_calls = homepage_fraction * domains
    extra_units = extra_calls * extra_each
    if extra_calls:
        add(
            "url-rating-history",
            extra_calls,
            eff.hist_rows,
            per_domain=True,
        )

    totals = _calculate_budget_totals(
        lines,
        domains,
        homepage_fraction,
        extra_calls,
        extra_units,
    )

    return ReportBudget(
        n_competitors=n_competitors,
        n_domains=domains,
        plan=resolved.name,
        row_cap=cap,
        field_cost_mode=field_cost_mode,
        calls=totals.guaranteed_calls,
        calls_expected=totals.calls_expected,
        calls_max=totals.calls_max,
        extra_homepage_ur_expected=extra_calls,
        units_floor=totals.units_floor,
        units_model=totals.units_model,
        units_uncertain_low=totals.units_uncertain_low,
        units_uncertain_high=totals.units_uncertain_high,
        monthly_reports=monthly_reports,
        monthly_floor=totals.units_floor * monthly_reports,
        monthly_model=totals.units_model * monthly_reports,
        monthly_uncertain_low=totals.units_uncertain_low * monthly_reports,
        monthly_uncertain_high=totals.units_uncertain_high * monthly_reports,
        classification_calls=class_est.calls,
        classification_units=class_est.units,
        classification_donors=limits.classification_donors,
        classification_fields=classification_fields if do_classify else 0,
        rows_capped=eff.rows_capped,
        breakdown=tuple(lines),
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
    """Private implementation of linkscope.budget.units.estimate_collect_upper_units."""
    if n_competitors < 1:
        raise ValueError(
            f"n_competitors must be >= 1 for collection, got {n_competitors}"
        )
    # collect() maps every non-positive sample depth back to its MVP
    # default before the gate, and always sends the ten classification fields.
    # Mirror both invariants here so direct helper calls cannot understate the
    # executable request graph.
    (
        backlink_sample_limit,
        top_pages_limit,
        organic_keywords_limit,
    ) = _check_launch_caps(
        backlink_sample_limit,
        top_pages_limit,
        organic_keywords_limit,
    )
    if backlink_sample_limit < 1:
        backlink_sample_limit = MVP_CLASSIFICATION_SAMPLE_LIMIT
    classification_fields = max(10, classification_fields)
    for name, value in (
        ("top_pages_limit", top_pages_limit),
        ("organic_keywords_limit", organic_keywords_limit),
        ("organic_competitors_limit", organic_competitors_limit),
        ("anchors_limit", anchors_limit),
        ("classification_fields", classification_fields),
    ):
        if value < 0:
            raise ValueError(f"{name} must be >= 0, got {value}")

    resolved = resolve_plan(plan)
    limits = source_row_limits or RowLimits(
        top_pages=MVP_TOP_PAGES_LIMIT,
        organic_keywords=MVP_ORGANIC_KEYWORDS_LIMIT,
    )
    per_row = _per_row_table(field_cost_mode)
    domains = n_competitors + 1
    cap = resolved.row_cap

    def charged(rows: int, price: int) -> int:
        # These source methods issue a request even when a configured depth is
        # zero. Ahrefs still charges the base request cost on that path.
        return max(BASE_COST, unit_cost(apply_row_cap(rows, cap), price))

    per_domain = (
        charged(1, per_row["domain-rating"])
        + 2 * charged(1, per_row["backlinks-stats"])
        + charged(1, per_row["metrics"])
        + charged(limits.top_pages, per_row["top-pages"])
        + charged(top_pages_limit, per_row["top-pages"])
        + charged(limits.url_rating_history, per_row["url-rating-history"])
        + charged(backlink_sample_limit, per_row["all-backlinks-dofollow"])
    )

    if backlink_sample_limit > 0 and classification_fields > 0:
        remaining = backlink_sample_limit
        if cap is None:
            per_domain += charged(remaining, classification_fields)
        else:
            while remaining > 0:
                rows = min(remaining, cap)
                per_domain += charged(rows, classification_fields)
                remaining -= rows

    client_only = charged(
        organic_keywords_limit, per_row["organic-keywords"]
    ) + charged(anchors_limit, per_row["anchors"])
    if auto_selection:
        client_only += charged(
            organic_competitors_limit, per_row["organic-competitors"]
        )
    return domains * per_domain + client_only
