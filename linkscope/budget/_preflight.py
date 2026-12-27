# -*- coding: utf-8 -*-
"""Private paid-call admission helpers. Public wrappers live in units.py."""

from __future__ import annotations

import math
from datetime import date
from typing import Iterable

from linkscope.budget._estimate import estimate_report as _default_estimate_report
from linkscope.budget._model import (
    DEFAULT_DEPT_DAILY_UNITS,
    DEFAULT_RESET_DAY,
    MEASURED_PLAN,
    MIN_COMPETITORS,
    Plan,
    PreflightResult,
    RowLimits,
    Sensitivity,
    SensitivityRow,
    days_until_reset,
    _require_n,
)

estimate_report_impl = _default_estimate_report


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
    """Private implementation of linkscope.budget.units.preflight_may_start."""
    _require_n(n_competitors)
    if dept_daily_use < 0:
        raise ValueError(f"dept_daily_use must be >= 0, got {dept_daily_use}")
    if reserve not in {"model", "high", "floor"}:
        raise ValueError(f"reserve must be model/high/floor, got {reserve!r}")

    days_left = days_until_reset(today, reset_day)
    dept_reserved = math.ceil(dept_daily_use * days_left)
    remaining = int(balance) - dept_reserved

    if report_units is None:
        budget = estimate_report_impl(
            n_competitors,
            plan,
            row_limits,
            field_cost_mode=field_cost_mode,
            assume_extra_homepage_ur=assume_extra_homepage_ur,
            classification_fields=classification_fields,
            **estimate_kwargs,
        )
        if reserve == "high":
            needed_raw = budget.units_uncertain_high
        elif reserve == "floor":
            needed_raw = budget.units_floor
        else:
            needed_raw = budget.units_model
    else:
        if report_units <= 0:
            raise ValueError(f"report_units must be > 0, got {report_units}")
        needed_raw = report_units

    needed = math.ceil(needed_raw)
    if remaining < 0:
        reason = "dept_reservation_exceeds_balance"
        allowed = False
    elif remaining < needed:
        reason = "insufficient_after_dept"
        allowed = False
    else:
        reason = "ok"
        allowed = True

    return PreflightResult(
        allowed=allowed,
        reason=reason,
        remaining_after_dept=remaining,
        needed=needed,
        days_left=days_left,
        dept_reserved=dept_reserved,
        balance=int(balance),
        dept_daily_use=float(dept_daily_use),
        n_competitors=n_competitors,
    )


preflight_may_start_impl = preflight_may_start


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
    """Private implementation of linkscope.budget.units.preflight_sensitivity."""
    rows = []
    for factor in factors:
        result = preflight_may_start_impl(
            balance,
            today,
            reset_day,
            n_competitors,
            dept_daily_use * factor,
            report_units,
            **kwargs,
        )
        rows.append(
            SensitivityRow(
                factor=float(factor),
                dept_daily_use=dept_daily_use * factor,
                result=result,
            )
        )
    allowed = {row.result.allowed for row in rows}
    return Sensitivity(rows=tuple(rows), flips=len(allowed) > 1)
