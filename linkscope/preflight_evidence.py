"""Private preflight resolution and evidence carrier.

The public gate facade stays in :mod:`linkscope.budget.gate`.  Keeping the measured
and operator-ceiling resolution here preserves the budget package size ratchet
without changing its public types or signatures.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from linkscope.budget.units import BASE_COST, PreflightResult, preflight_may_start
from linkscope.constants import MAX_COMPETITORS, MIN_COMPETITORS
from linkscope.sources.base import PreflightRefused
from linkscope.sources._safe_diagnostics import balance_diagnostic, balance_exception, balance_result


@dataclass(frozen=True)
class PreflightEvidence:
    allowed: bool
    reason: str
    needed: int | None
    remaining_after_dept: int | None
    n_estimated: int
    unknown: bool
    skipped: bool
    message: str
    operator_ceiling: int | None = None
    measured: int | None = None
    effective: int | None = None
    refusal: PreflightRefused | None = None
    measurement_diagnostic: dict[str, Any] | None = None


def exact_nonspam_reserve(
    row_budget: Any,
    *,
    domains: int,
    row_cap: int | None,
    per_row_cost: int,
) -> int:
    """Conservative unit ceiling for exact non-spam referring-domain paging.

    Zero or absent budget reserves nothing, so an ordinary launch keeps its
    existing estimate byte for byte.  Otherwise the reserve assumes the worst
    admissible run: every budgeted row is a spam refdomain that must be paged
    and every one of those pages is full.

    Each subject then adds exactly two base-cost requests, because the caller
    is bounded to at most one short non-empty page followed by one empty page
    proving exhaustion.  Both are billed at the 50-unit floor rather than by
    rows.  Without that bound an arbitrary number of one-row pages would each
    cost the floor and blow past any row-derived ceiling.

    This lives beside the evidence carrier rather than in :mod:`linkscope.budget`
    so the budget package keeps its frozen public signatures and size ratchet.
    """
    budget = _as_int_or_none(row_budget) or 0
    if budget <= 0:
        return 0
    page_rows = budget if row_cap is None else min(budget, row_cap)
    pages = -(-budget // page_rows)
    page_cost = max(BASE_COST, per_row_cost * page_rows)
    terminal_requests_per_subject = 2
    return pages * page_cost + (
        max(0, domains) * terminal_requests_per_subject * BASE_COST
    )


def _estimate_n(n_competitors: int) -> int:
    return max(MIN_COMPETITORS, min(MAX_COMPETITORS, n_competitors))


def _as_int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _measure_remaining(source: Any, reset_day: int) -> tuple[int | None, int, dict[str, Any]]:
    if source is None or not hasattr(source, "limits_and_usage"):
        return None, reset_day, balance_result("source_unavailable")
    try:
        usage = source.limits_and_usage()
        measured = _as_int_or_none(getattr(usage, "remaining", None))
        measured_reset = _as_int_or_none(getattr(usage, "reset_day", None))
    # Provider errors and malformed injected sources make measurement unknown.
    except Exception as exc:
        return None, reset_day, balance_exception(exc)
    try:
        diagnostic = balance_diagnostic(getattr(source, "_balance_measurement_diagnostic", None))
    except Exception:
        diagnostic = None
    if diagnostic is None:
        diagnostic = balance_result("balance_known" if measured is not None else "parsed_balance_unknown")
    return measured, reset_day if measured_reset is None else measured_reset, diagnostic


def _minimum_known(*values: int | None) -> int | None:
    known = [value for value in values if value is not None]
    return min(known) if known else None


def evaluate_preflight_evidence(
    source: Any,
    n_competitors: int,
    *,
    today: date | None,
    remaining: int | float | None,
    reset_day: int,
    dept_daily_use: float,
    unknown_policy: str,
    reserve: str,
    report_units: int | None,
) -> PreflightEvidence:
    """Resolve every binding balance and retain evidence for durable logging."""
    observer = getattr(source, "_service_preflight_observer", None)
    while True:
        evidence = _evaluate_preflight_once(
            source, n_competitors, today=today, remaining=remaining,
            reset_day=reset_day, dept_daily_use=dept_daily_use,
            unknown_policy=unknown_policy, reserve=reserve, report_units=report_units,
        )
        if not callable(observer):
            return evidence
        resolved = observer(evidence)
        if resolved is None:
            # Only the explicitly enabled service observer can suspend this
            # invocation. A retry measures free metadata, never a paid phase.
            continue
        if not isinstance(resolved, PreflightEvidence):
            raise TypeError("Invalid private service preflight observation.")
        return resolved


def _evaluate_preflight_once(
    source: Any,
    n_competitors: int,
    *,
    today: date | None,
    remaining: int | float | None,
    reset_day: int,
    dept_daily_use: float,
    unknown_policy: str,
    reserve: str,
    report_units: int | None,
) -> PreflightEvidence:
    if unknown_policy not in {"warn", "refuse", "skip"}:
        raise ValueError(
            f"unknown_policy must be warn/refuse/skip, got {unknown_policy!r}"
        )
    n_est = _estimate_n(max(0, int(n_competitors)))
    on = today or date.today()

    operator_ceiling = _as_int_or_none(remaining)

    if unknown_policy == "skip":
        return PreflightEvidence(
            allowed=True,
            reason="skipped_by_operator",
            needed=None,
            remaining_after_dept=None,
            n_estimated=n_est,
            unknown=True,
            skipped=True,
            message="оператор отключил preflight",
            operator_ceiling=operator_ceiling,
        )

    measured_remaining, resolved_reset, measurement_diagnostic = _measure_remaining(source, reset_day)
    effective = _minimum_known(operator_ceiling, measured_remaining)
    if effective is None:
        message = (
            "остаток юнитов неизвестен (limits-and-usage нет или без remaining); "
            "цикл считается от 14 числа"
        )
        refused = unknown_policy == "refuse"
        return PreflightEvidence(
            allowed=not refused,
            reason="unknown_balance",
            needed=None,
            remaining_after_dept=None,
            n_estimated=n_est,
            unknown=True,
            skipped=False,
            message=message if refused else message + "; старт с предупреждением",
            operator_ceiling=operator_ceiling,
            measured=measured_remaining,
            measurement_diagnostic=measurement_diagnostic,
        )

    result: PreflightResult = preflight_may_start(
        effective,
        on,
        resolved_reset,
        n_est,
        dept_daily_use,
        report_units=report_units,
        reserve=reserve,
    )
    if not result.allowed:
        refusal = PreflightRefused(result)
        return PreflightEvidence(
            allowed=False,
            reason=result.reason,
            needed=result.needed,
            remaining_after_dept=result.remaining_after_dept,
            n_estimated=n_est,
            unknown=False,
            skipped=False,
            message=str(refusal),
            operator_ceiling=operator_ceiling,
            measured=measured_remaining,
            effective=effective,
            refusal=refusal,
            measurement_diagnostic=measurement_diagnostic,
        )
    return PreflightEvidence(
        allowed=True,
        reason=result.reason,
        needed=result.needed,
        remaining_after_dept=result.remaining_after_dept,
        n_estimated=n_est,
        unknown=False,
        skipped=False,
        message="остатка хватает на отчёт",
        operator_ceiling=operator_ceiling,
        measured=measured_remaining,
        effective=effective,
        measurement_diagnostic=measurement_diagnostic,
    )
