# -*- coding: utf-8 -*-
"""Shared budget constants, dataclasses and small primitives. Leaf in the budget DAG."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Mapping

from linkscope.constants import MAX_COMPETITORS, MIN_COMPETITORS
BASE_COST = 50
DEFAULT_RESET_DAY = 14
DEFAULT_MONTHLY_REPORTS = 100
UNCERTAINTY = 0.5

# Default assumed daily background consumption when no live telemetry is supplied.
DEFAULT_DEPT_DAILY_UNITS = 5_000

# Generic Standard-tier reference plan values for offline capacity modeling.
MEASURED_PLAN = "Standard"
MEASURED_MONTHLY_UNITS = 400_000
MEASURED_USAGE_ON_2026_08_17 = 20_000
MEASURED_RESET_DAY = 14

PLAN_ALIASES = {
    "lite": "Lite",
    "standard": "Standard",
    "advanced": "Advanced",
    "enterprise": "Enterprise",
}


@dataclass(frozen=True)
class Plan:
    name: str
    monthly_units: int
    row_cap: int | None  # None = unlimited (Enterprise)


PLANS: Mapping[str, Plan] = {
    "Lite": Plan("Lite", 100_000, 100),
    "Standard": Plan("Standard", 400_000, 250),
    "Advanced": Plan("Advanced", 1_000_000, 500),
    "Enterprise": Plan("Enterprise", 2_000_000, None),
}


@dataclass(frozen=True)
class RowLimits:
    """Requested rows before the plan cap is applied."""

    # Historical/full-profile defaults used by estimate_report and explicit
    # sensitivity calls. Runtime source constructors and the collector gate
    # supply the approved 25/25 MVP profile explicitly.
    top_pages: int = 100
    organic_keywords: int = 250
    organic_competitors: int = 20
    dofollow_backlinks: int = 1000  # script asks 1000; Standard caps at 250
    url_rating_history: int = 2  # monthly grouping, ~40-day window
    classification_donors: int = 0  # explicit collector profile is modelled separately
    anchors: int = 250


# Per-row cost of the select lists collect_ahrefs.py actually sends.
# Exceptions (5 / 10) taken from docs.ahrefs.com on 17.08.2026.
# order_by fields already in select are not counted twice.
VENDOR_PER_ROW: Mapping[str, int] = {
    "domain-rating": 2,  # domain_rating + ahrefs_rank; 1 row -> 50
    "backlinks-stats": 12,  # live 1 + live_refdomains 5 + all_time 1 + all_time_refdomains 5
    "metrics": 44,  # all returned fields if select is omitted; 1 row -> 50
    "top-pages": 2,  # url, ur
    "all-backlinks-dofollow": 1,  # is_dofollow
    "url-rating-history": 2,  # date + url_rating
    "organic-competitors": 13,  # 3 cheap + traffic 10
    "organic-keywords": 24,  # 4 cheap + volume 10 + sum_traffic 10
    "anchors": 1,
    "refdomains-exact-nonspam": 2,  # domain 1 + is_spam 1, counted once each
}

# Flat 1 unit per selected field: reconstructs appendix B's 4 180.
DOCUMENT_PER_ROW: Mapping[str, int] = {
    "domain-rating": 1,
    "backlinks-stats": 1,
    "metrics": 1,
    "top-pages": 2,
    "all-backlinks-dofollow": 1,
    "url-rating-history": 1,
    "organic-competitors": 4,
    "organic-keywords": 6,  # script lists six fields, each billed as 1
    "anchors": 1,
    "refdomains-exact-nonspam": 2,
}

# Reference flat-cost comparison numbers for model divergence checks.
DOC_N3_UNITS_FLOOR = 1_300
DOC_N3_UNITS_ESTIMATE = 2_330
DOC_N3_UNITS_UPPER = 4_180
DOC_MONTHLY_REPORTS = 100
DOC_N3_MONTHLY_FLOOR = 130_000
DOC_N3_MONTHLY_ESTIMATE = 233_000
DOC_N3_MONTHLY_UPPER = 418_000
DOC_PLAN_UNITS = 400_000
DOC_DOMAINS = 4
DOC_CLASSIFICATION_PLUS_BASE = {
    (1000, 30): (120_000, 122_330, 3.3),
    (1000, 10): (40_000, 42_330, 9.4),
    (500, 10): (20_000, 22_330, 17.9),
    (250, 10): (10_000, 12_330, 32.4),
    (100, 10): (4_000, 6_330, 63.2),
}
DOC_DONORS_FIT = {
    "Standard": (2_273, 0, 0),
    "Advanced": (5_682, 3_352, 84),
    "Enterprise": (11_364, 9_034, 226),
}


@dataclass(frozen=True)
class CallLine:
    endpoint: str
    n_calls: float
    rows: int
    per_row_cost: int
    units_each: int
    units_total: float
    per_domain: bool


@dataclass(frozen=True)
class ReportBudget:
    n_competitors: int
    n_domains: int
    plan: str
    row_cap: int | None
    field_cost_mode: str
    calls: int
    calls_expected: float
    calls_max: int
    extra_homepage_ur_expected: float
    units_floor: int
    units_model: int
    units_uncertain_low: int
    units_uncertain_high: int
    monthly_reports: int
    monthly_floor: int
    monthly_model: int
    monthly_uncertain_low: int
    monthly_uncertain_high: int
    classification_calls: int
    classification_units: int
    classification_donors: int
    classification_fields: int
    rows_capped: bool
    breakdown: tuple[CallLine, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict:
        return {
            "n_competitors": self.n_competitors,
            "n_domains": self.n_domains,
            "plan": self.plan,
            "calls": self.calls,
            "calls_expected": self.calls_expected,
            "units_floor": self.units_floor,
            "units_model": self.units_model,
            "units_uncertain_low": self.units_uncertain_low,
            "units_uncertain_high": self.units_uncertain_high,
            "monthly_floor": self.monthly_floor,
            "monthly_model": self.monthly_model,
            "monthly_uncertain_low": self.monthly_uncertain_low,
            "monthly_uncertain_high": self.monthly_uncertain_high,
            "classification_calls": self.classification_calls,
            "classification_units": self.classification_units,
        }


@dataclass(frozen=True)
class PreflightResult:
    allowed: bool
    reason: str
    remaining_after_dept: int
    needed: int
    days_left: int
    dept_reserved: int
    balance: int
    dept_daily_use: float
    n_competitors: int

    def as_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "remaining_after_dept": self.remaining_after_dept,
            "needed": self.needed,
        }


@dataclass(frozen=True)
class SensitivityRow:
    factor: float
    dept_daily_use: float
    result: PreflightResult


@dataclass(frozen=True)
class Sensitivity:
    rows: tuple[SensitivityRow, ...]
    flips: bool


@dataclass(frozen=True)
class Divergence:
    document_ref: str
    document_value: int | float | str
    model_value: int | float | str
    why: str


def unit_cost(rows: int, per_row_cost: int, base: int = BASE_COST) -> int:
    """Ahrefs rule: max(base, per_row_cost * rows). Zero rows: no request."""
    if rows < 0:
        raise ValueError(f"rows must be >= 0, got {rows}")
    if per_row_cost < 0:
        raise ValueError(f"per_row_cost must be >= 0, got {per_row_cost}")
    if rows == 0:
        return 0
    return max(base, per_row_cost * rows)


def n_domains(n_competitors: int) -> int:
    _require_n(n_competitors)
    return n_competitors + 1


def resolve_plan(plan: str | Plan) -> Plan:
    if isinstance(plan, Plan):
        return plan
    key = PLAN_ALIASES.get(plan.strip().lower())
    if key is None:
        raise ValueError(
            f"unknown plan {plan!r}; expected one of {', '.join(PLANS)}"
        )
    return PLANS[key]


def apply_row_cap(requested: int, row_cap: int | None) -> int:
    if requested < 0:
        raise ValueError(f"requested rows must be >= 0, got {requested}")
    if row_cap is None:
        return requested
    return min(requested, row_cap)


def pages_for(rows: int, row_cap: int | None) -> int:
    if rows <= 0:
        return 0
    if row_cap is None or row_cap <= 0:
        return 1
    return math.ceil(rows / row_cap)


def days_until_reset(today: date, reset_day: int = DEFAULT_RESET_DAY) -> int:
    """Calendar days from today to the next reset, excluding that date.

    The counter resets at the start of ``reset_day``. If today is the
    reset day, the new cycle has just started and the result is the
    length of that cycle (today through the day before the next 14th).
    """
    if not 1 <= reset_day <= 31:
        raise ValueError(f"reset_day must be 1..31, got {reset_day}")
    this_month = _as_reset(today, reset_day)
    if today < this_month:
        nxt = this_month
    else:
        nxt = _add_months(this_month, 1)
    return (nxt - today).days


def _as_reset(d: date, reset_day: int) -> date:
    return date(d.year, d.month, min(reset_day, _month_last_day(d.year, d.month)))


def _month_last_day(year: int, month: int) -> int:
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    return (nxt - date(year, month, 1)).days


def _add_months(d: date, months: int) -> date:
    month0 = d.month - 1 + months
    year = d.year + month0 // 12
    month = month0 % 12 + 1
    day = min(d.day, _month_last_day(year, month))
    return date(year, month, day)


def appendix_b_narrow_estimate(n_competitors: int) -> int:
    """Narrow 19-call baseline construction scaled by N+1 domains.

    Four summary calls per domain at 50, plus 250*5 keywords, 20*4
    competitor rows and 100*2 top-pages of the client only.
    """
    domains = n_domains(n_competitors)
    return domains * 4 * BASE_COST + 250 * 5 + 20 * 4 + 100 * 2


def _require_n(n_competitors: int) -> None:
    if not isinstance(n_competitors, int) or isinstance(n_competitors, bool):
        raise ValueError(
            f"n_competitors must be an int in "
            f"{MIN_COMPETITORS}..{MAX_COMPETITORS}, got {n_competitors!r}"
        )
    if not MIN_COMPETITORS <= n_competitors <= MAX_COMPETITORS:
        raise ValueError(
            f"n_competitors must be {MIN_COMPETITORS}..{MAX_COMPETITORS}, "
            f"got {n_competitors}"
        )


def _as_fraction(value: bool | float, name: str) -> float:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    fraction = float(value)
    if not 0.0 <= fraction <= 1.0:
        raise ValueError(f"{name} must be bool or a fraction in [0, 1], got {value!r}")
    return fraction


def _per_row_table(mode: str) -> Mapping[str, int]:
    key = mode.strip().lower()
    if key == "vendor":
        return VENDOR_PER_ROW
    if key == "document":
        return DOCUMENT_PER_ROW
    raise ValueError(f"field_cost_mode must be 'vendor' or 'document', got {mode!r}")
