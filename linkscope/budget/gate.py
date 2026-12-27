"""Preflight gate before any billable Ahrefs call (TZ 4.4 / 3.6).

Public: evaluate_preflight(source, n_competitors, ...) -> PreflightGate
  input:  MetricSource (or injected remaining) + N + unknown_policy
  output: PreflightGate(allowed, reason, needed, ...)

limits-and-usage is free and is measured from the source unless operator
policy is skip. An injected remaining acts as an operator ceiling combined
with measured source remaining via min. Public functions return exact PreflightGate.

Must not: hit paid endpoints, treat unknown balance as refusal, or
invent remaining units. refuse / skip are operator overrides.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from linkscope.budget.units import (
    DEFAULT_RESET_DAY,
    DOCUMENT_PER_ROW,
    MAX_COMPETITORS,
    MEASURED_PLAN,
    MIN_COMPETITORS,
    VENDOR_PER_ROW,
    RowLimits,
    estimate_collect_upper_units,
    resolve_plan as _resolve_plan,
)
from linkscope.constants import (
    MVP_CLASSIFICATION_SAMPLE_LIMIT,
    MVP_ORGANIC_KEYWORDS_LIMIT,
    MVP_TOP_PAGES_LIMIT,
)
from linkscope.preflight_evidence import (
    PreflightEvidence as _PreflightEvidence,
    evaluate_preflight_evidence as _evaluate_preflight_evidence,
    exact_nonspam_reserve as _exact_nonspam_reserve,
)
from linkscope.sources.classification_profiles import profile_for_source as _profile_for_source
UnknownPolicy = Literal["warn", "refuse", "skip"]


def _per_row_table(mode: str) -> Any:
    return DOCUMENT_PER_ROW if mode == "document" else VENDOR_PER_ROW


@dataclass(frozen=True)
class PreflightGate:
    """Gate result before the first paid call."""

    allowed: bool
    reason: str
    needed: int | None
    remaining_after_dept: int | None
    n_estimated: int
    unknown: bool
    skipped: bool
    message: str


def n_for_estimate(n_competitors: int) -> int:
    """Unit estimate only for 3..6. Outside the range take the edge: safer to refuse than to understate."""
    if n_competitors < MIN_COMPETITORS:
        return MIN_COMPETITORS
    if n_competitors > MAX_COMPETITORS:
        return MAX_COMPETITORS
    return n_competitors


def evaluate_preflight(
    source: Any,
    n_competitors: int,
    *,
    today: date | None = None,
    remaining: int | float | None = None,
    reset_day: int = DEFAULT_RESET_DAY,
    dept_daily_use: float = 0,
    unknown_policy: UnknownPolicy = "warn",
    reserve: str = "model",
) -> PreflightGate:
    """Decide whether the run may start. Does not hit paid endpoints.

    ``remaining`` acts as an operator ceiling combined with measured limits_and_usage.
    """
    evidence = _evaluate_preflight_evidence(
        source,
        n_competitors,
        today=today,
        remaining=remaining,
        reset_day=reset_day,
        dept_daily_use=dept_daily_use,
        unknown_policy=unknown_policy,
        reserve=reserve,
        report_units=None,
    )
    if evidence.refusal is not None:
        raise evidence.refusal
    return _to_gate(evidence)


def evaluate_collect_preflight(
    source: Any,
    n_competitors: int,
    *,
    today: date | None = None,
    remaining: int | float | None = None,
    reset_day: int = DEFAULT_RESET_DAY,
    dept_daily_use: float = 0,
    unknown_policy: UnknownPolicy = "warn",
    backlink_sample_limit: int = MVP_CLASSIFICATION_SAMPLE_LIMIT,
    auto_selection: bool = True,
    top_pages_limit: int = MVP_TOP_PAGES_LIMIT,
    organic_keywords_limit: int = MVP_ORGANIC_KEYWORDS_LIMIT,
) -> PreflightGate:
    """Gate the collector against its reachable paid-request upper bound."""
    evidence = _evaluate_collect_preflight_evidence(
        source,
        n_competitors,
        today=today,
        remaining=remaining,
        reset_day=reset_day,
        dept_daily_use=dept_daily_use,
        unknown_policy=unknown_policy,
        backlink_sample_limit=backlink_sample_limit,
        auto_selection=auto_selection,
        top_pages_limit=top_pages_limit,
        organic_keywords_limit=organic_keywords_limit,
    )
    if evidence.refusal is not None:
        raise evidence.refusal
    return _to_gate(evidence)


def _evaluate_collect_preflight_evidence(
    source: Any,
    n_competitors: int,
    *,
    today: date | None = None,
    remaining: int | float | None = None,
    reset_day: int = DEFAULT_RESET_DAY,
    dept_daily_use: float = 0,
    unknown_policy: UnknownPolicy = "warn",
    backlink_sample_limit: int = MVP_CLASSIFICATION_SAMPLE_LIMIT,
    auto_selection: bool = True,
    top_pages_limit: int = MVP_TOP_PAGES_LIMIT,
    organic_keywords_limit: int = MVP_ORGANIC_KEYWORDS_LIMIT,
) -> _PreflightEvidence:
    """Evaluate collector preflight returning full private evidence structure."""
    profile = _profile_for_source(source)
    plan = getattr(source, "_plan", MEASURED_PLAN)
    row_limits = getattr(source, "_row_limits", None)
    if not isinstance(row_limits, RowLimits):
        row_limits = RowLimits(
            top_pages=MVP_TOP_PAGES_LIMIT,
            organic_keywords=MVP_ORGANIC_KEYWORDS_LIMIT,
        )
    field_cost_mode = str(getattr(source, "_field_cost_mode", "vendor"))
    if field_cost_mode not in {"vendor", "document"}:
        field_cost_mode = "vendor"
    report_units = estimate_collect_upper_units(
        max(1, int(n_competitors)),
        plan=plan,
        source_row_limits=row_limits,
        field_cost_mode=field_cost_mode,
        backlink_sample_limit=backlink_sample_limit,
        auto_selection=auto_selection,
        top_pages_limit=top_pages_limit,
        organic_keywords_limit=organic_keywords_limit,
        classification_fields=profile.field_count,
    )
    # Reserve opt-in exact-G outside the frozen estimator.
    exact_rows = getattr(source, "exact_nonspam_row_budget", 0)
    exact_subjects = max(1, int(n_competitors)) + 1
    exact_cap = _resolve_plan(plan).row_cap
    exact_price = _per_row_table(field_cost_mode)["refdomains-exact-nonspam"]
    exact_units = _exact_nonspam_reserve(
        exact_rows, domains=exact_subjects, row_cap=exact_cap, per_row_cost=exact_price,
    )
    report_units += exact_units
    prepare = getattr(source, "_prepare_exact_nonspam_preflight", None)
    finish = prepare(
        on=today, rows=exact_rows, subjects=exact_subjects, row_cap=exact_cap,
        price=exact_price, units=exact_units,
    ) if callable(prepare) else None
    # Fallback authority covers every attempt; provider error billing is unknown.
    accepted = False
    try:
        evidence = _evaluate_preflight_evidence(
            source, n_competitors, today=today, remaining=remaining,
            reset_day=reset_day, dept_daily_use=dept_daily_use,
            unknown_policy=unknown_policy, reserve="model", report_units=report_units,
        )
        accepted = evidence.allowed and not evidence.unknown and not evidence.skipped
        return evidence
    finally:
        if callable(finish):
            finish(accepted)


def _to_gate(evidence: _PreflightEvidence) -> PreflightGate:
    return PreflightGate(
        allowed=evidence.allowed,
        reason=evidence.reason,
        needed=evidence.needed,
        remaining_after_dept=evidence.remaining_after_dept,
        n_estimated=evidence.n_estimated,
        unknown=evidence.unknown,
        skipped=evidence.skipped,
        message=evidence.message,
    )
